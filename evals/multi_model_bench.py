"""Zero-dependency Multi-Model MCP Compatibility Benchmark Harness for `agent-eda-flow` (`v1.6.0`).

Runs the exact same 6 competition benchmark tasks (`evals/tasks.json`) against the real
50-tool `agent-eda-flow` MCP server across multiple model vendors (OpenAI-compatible,
Anthropic, Google Gemini, local Ollama, or offline deterministic MCP contract verification),
recording reproducible traces into `evals/results/<vendor>__<model>.json`.

Security: API keys are ALWAYS read from environment variables (`--api-key-env`), NEVER stored in files.

Examples:
  # 1. Offline deterministic MCP JSON-RPC contract test + multi-vendor tool-schema validator (0 network)
  uv run python evals/multi_model_bench.py --mode deterministic-mcp --save
  uv run python evals/multi_model_bench.py --mode validate-schemas

  # 2. One-flag vendor presets (deepseek / qwen / glm / kimi / minimax / openai / anthropic / gemini / ollama)
  $env:DEEPSEEK_API_KEY="sk-..."
  uv run python evals/multi_model_bench.py --vendor-preset deepseek --model deepseek-v4-pro --save --markdown-row
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import patch

from agent_eda_flow import __version__ as PKG_VERSION
from agent_eda_flow.mcp_server import TOOLS, dispatch_tool, run_mcp_stdio

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_FILE = REPO_ROOT / "evals" / "tasks.json"
RESULTS_DIR = REPO_ROOT / "evals" / "results"

SYSTEM_PROMPT = (
    "你是硬件工程 AI 助手。请严格遵循规范工作流："
    "1）面对已有工程时，先调用 `eda_get_roadmap` / `eda_signal` / `eda_workflow_check` 查看工程进度与真实连接；"
    "2）严禁调用或虚构任何自动布局/自动布线求解器，全部绘改均通过 `eda_draw_sch` / `eda_draw_pcb` 显式落笔并重开回读；"
    "3）所有数字结论（线宽、引脚号、压降、BOM 费用、DRC/LVS 状态）必须 100% 源自 MCP 工具真实返回，严禁编造。"
)

VENDOR_PRESETS: dict[str, dict[str, str]] = {
    "deepseek": {"vendor": "DeepSeek", "protocol": "openai", "base_url": "https://api.deepseek.com/v1", "api_key_env": "DEEPSEEK_API_KEY"},
    "qwen": {"vendor": "Alibaba-Qwen", "protocol": "openai", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "api_key_env": "DASHSCOPE_API_KEY"},
    "glm": {"vendor": "Zhipu-GLM", "protocol": "openai", "base_url": "https://open.bigmodel.cn/api/paas/v4", "api_key_env": "ZHIPUAI_API_KEY"},
    "kimi": {"vendor": "Moonshot-Kimi", "protocol": "openai", "base_url": "https://api.moonshot.cn/v1", "api_key_env": "MOONSHOT_API_KEY"},
    "minimax": {"vendor": "MiniMax", "protocol": "openai", "base_url": "https://api.minimax.chat/v1", "api_key_env": "MINIMAX_API_KEY"},
    "openai": {"vendor": "OpenAI", "protocol": "openai", "base_url": "https://api.openai.com/v1", "api_key_env": "OPENAI_API_KEY"},
    "anthropic": {"vendor": "Anthropic", "protocol": "anthropic", "base_url": "https://api.anthropic.com", "api_key_env": "ANTHROPIC_API_KEY"},
    "gemini": {"vendor": "Google-Gemini", "protocol": "gemini", "base_url": "https://generativelanguage.googleapis.com", "api_key_env": "GEMINI_API_KEY"},
    "ollama": {"vendor": "Ollama-Local", "protocol": "openai", "base_url": "http://127.0.0.1:11434/v1", "api_key_env": "OLLAMA_API_KEY"},
}


def _git_short_sha() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=REPO_ROOT, text=True)
        return out.strip()
    except Exception:
        return "unknown"


def _sanitize_slug(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", text).strip("_").lower()


def _http_post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float = 120.0) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} from {url}: {body[:500]}") from exc


def _http_post_openai_stream(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_s: float = 180.0,
) -> dict[str, Any]:
    """Post OpenAI chat completion with SSE streaming and reassemble delta tool_calls cleanly."""
    stream_payload = {**payload, "stream": True}
    data = json.dumps(stream_payload, ensure_ascii=False).encode("utf-8")
    last_result: dict[str, Any] = {"choices": [{"finish_reason": None, "message": {"role": "assistant", "content": ""}}]}
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    return json.loads(resp.read().decode("utf-8", errors="replace"))
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                finish_reason: str | None = None
                tc_by_idx: dict[int, dict[str, Any]] = {}
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    try:
                        chunk = json.loads(body)
                    except json.JSONDecodeError:
                        continue
                    c0 = (chunk.get("choices") or [{}])[0]
                    if c0.get("finish_reason") is not None:
                        finish_reason = c0.get("finish_reason")
                    delta = c0.get("delta") or {}
                    if delta.get("content"):
                        content_parts.append(str(delta["content"]))
                    if delta.get("reasoning_content"):
                        reasoning_parts.append(str(delta["reasoning_content"]))
                    for tc in delta.get("tool_calls") or []:
                        idx = int(tc.get("index", 0))
                        slot = tc_by_idx.setdefault(
                            idx,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        if tc.get("type"):
                            slot["type"] = str(tc["type"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += str(fn["arguments"])
                msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
                if reasoning_parts:
                    msg["reasoning_content"] = "".join(reasoning_parts)
                if tc_by_idx:
                    msg["tool_calls"] = [tc_by_idx[k] for k in sorted(tc_by_idx)]
                last_result = {"choices": [{"finish_reason": finish_reason, "message": msg}]}
                if finish_reason is not None or content_parts or tc_by_idx:
                    return last_result
                if attempt < 2:
                    time.sleep(2)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} from {url}: {body[:500]}") from exc
    return last_result


def _openai_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["inputSchema"],
            },
        }
        for t in TOOLS
    ]


def _anthropic_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "input_schema": t["inputSchema"],
        }
        for t in TOOLS
    ]


def _gemini_tools_schema() -> list[dict[str, Any]]:
    def _clean(schema: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in schema.items():
            if k in {"additionalProperties", "$schema", "default"}:
                continue
            if k == "properties" and isinstance(v, dict):
                cleaned_props = {pk: _clean(pv) for pk, pv in v.items() if isinstance(pv, dict)}
                if cleaned_props:
                    out[k] = cleaned_props
            elif k == "items" and isinstance(v, dict):
                out[k] = _clean(v)
            else:
                out[k] = v
        return out

    decls: list[dict[str, Any]] = []
    for t in TOOLS:
        decl: dict[str, Any] = {"name": t["name"], "description": t["description"]}
        cleaned = _clean(t["inputSchema"])
        if cleaned.get("properties"):
            decl["parameters"] = cleaned
        decls.append(decl)
    return [{"functionDeclarations": decls}]


def validate_tool_schemas() -> dict[str, Any]:
    """Validate that all MCP tools serialize cleanly to OpenAI, Anthropic, and Gemini schemas."""
    oai = _openai_tools_schema()
    ant = _anthropic_tools_schema()
    gem = _gemini_tools_schema()[0]["functionDeclarations"]
    empty_param_bad = [
        d["name"]
        for d in gem
        if "parameters" in d and not (d["parameters"].get("properties") or {})
    ]
    return {
        "ok": len(oai) == len(TOOLS) and len(ant) == len(TOOLS) and len(gem) == len(TOOLS) and not empty_param_bad,
        "tools_count": len(TOOLS),
        "openai_count": len(oai),
        "anthropic_count": len(ant),
        "gemini_count": len(gem),
        "gemini_empty_parameter_violations": empty_param_bad,
    }


def _exec_mcp_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute tool in-process via the exact MCP dispatcher, resolving paths relative to REPO_ROOT."""
    orig_cwd = Path.cwd()
    os.chdir(REPO_ROOT)
    try:
        res = dispatch_tool(name, arguments or {})
        return {"ok": True, "result": res}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    finally:
        os.chdir(orig_cwd)


def _run_task_openai(
    task: dict[str, Any],
    *,
    base_url: str,
    api_key: str,
    model: str,
    max_turns: int = 16,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": task["prompt"]},
    ]
    tools = _openai_tools_schema()
    called: list[dict[str, Any]] = []
    final_text = ""

    for _ in range(max_turns):
        resp = _http_post_openai_stream(url, headers, {"model": model, "messages": messages, "tools": tools, "temperature": 0})
        choice = (resp.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        messages.append(msg)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_text = str(msg.get("content") or "")
            break
        for tc in tool_calls:
            fn = tc.get("function") or {}
            tname = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                targs = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except json.JSONDecodeError:
                targs = {}
            out = _exec_mcp_tool(tname, targs)
            called.append({"tool": tname, "arguments": targs, "ok": out["ok"]})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "content": json.dumps(out, ensure_ascii=False)[:12000],
                }
            )
    return _score_task(task, called, final_text)


def _run_task_anthropic(
    task: dict[str, Any],
    *,
    base_url: str,
    api_key: str,
    model: str,
    max_turns: int = 16,
) -> dict[str, Any]:
    url = (base_url or "https://api.anthropic.com").rstrip("/") + "/v1/messages"
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    messages: list[dict[str, Any]] = [{"role": "user", "content": task["prompt"]}]
    tools = _anthropic_tools_schema()
    called: list[dict[str, Any]] = []
    final_text = ""

    for _ in range(max_turns):
        resp = _http_post_json(
            url,
            headers,
            {
                "model": model,
                "max_tokens": 4096,
                "system": SYSTEM_PROMPT,
                "tools": tools,
                "messages": messages,
            },
        )
        blocks = resp.get("content") or []
        messages.append({"role": "assistant", "content": blocks})
        tool_uses = [b for b in blocks if b.get("type") == "tool_use"]
        if not tool_uses:
            final_text = "\n".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text")
            break
        tool_results: list[dict[str, Any]] = []
        for tu in tool_uses:
            tname = str(tu.get("name") or "")
            targs = tu.get("input") or {}
            out = _exec_mcp_tool(tname, targs)
            called.append({"tool": tname, "arguments": targs, "ok": out["ok"]})
            tool_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tu.get("id", ""),
                    "content": json.dumps(out, ensure_ascii=False)[:12000],
                }
            )
        messages.append({"role": "user", "content": tool_results})
    return _score_task(task, called, final_text)


def _run_task_gemini(
    task: dict[str, Any],
    *,
    base_url: str,
    api_key: str,
    model: str,
    max_turns: int = 16,
) -> dict[str, Any]:
    root = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")
    url = f"{root}/v1beta/models/{model}:generateContent?key={api_key}"
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": task["prompt"]}]}]
    tools = _gemini_tools_schema()
    called: list[dict[str, Any]] = []
    final_text = ""

    for _ in range(max_turns):
        resp = _http_post_json(
            url,
            {},
            {
                "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
                "contents": contents,
                "tools": tools,
            },
        )
        cand = (resp.get("candidates") or [{}])[0]
        content = cand.get("content") or {}
        parts = content.get("parts") or []
        contents.append({"role": "model", "parts": parts})
        fcalls = [p["functionCall"] for p in parts if "functionCall" in p]
        if not fcalls:
            final_text = "\n".join(str(p.get("text") or "") for p in parts if "text" in p)
            break
        resp_parts: list[dict[str, Any]] = []
        for fc in fcalls:
            tname = str(fc.get("name") or "")
            targs = fc.get("args") or {}
            out = _exec_mcp_tool(tname, targs)
            called.append({"tool": tname, "arguments": targs, "ok": out["ok"]})
            resp_parts.append({"functionResponse": {"name": tname, "response": {"output": json.dumps(out, ensure_ascii=False)[:12000]}}})
        contents.append({"role": "user", "parts": resp_parts})
    return _score_task(task, called, final_text)


def _expected_case2_review(r: dict) -> bool:
    summary = r["executive_summary"]
    return (r["verdict"] == "FAIL" and not r["passed"] and summary["pcb_errors"] == 0
            and summary["physics_errors"] == 0 and summary["signoff_errors"] == 5
            and [c["rule_id"] for c in r["checks"] if c["verdict"] != "PASS"] == ["fourth_order_signoff"])


def _engineering_result(task: dict[str, Any]) -> dict[str, Any]:
    """Reopen only the task's prescribed outputs. Ignore model-supplied results and paths."""
    from agent_eda_flow.eprj3_parser import extract_enet_from_project
    from agent_eda_flow.evidence import digest, project_files
    from agent_eda_flow.tapeout_signoff import run_tapeout_signoff_file
    from agent_eda_flow.verdict import check, decide

    key = task["id"].split("_")[0]
    out = REPO_ROOT / "out"
    examples = REPO_ROOT / "examples"
    case2 = examples / "case2-4layer-mcu-emc-audit"
    case3 = examples / "case3-industrial-io-spice-handoff"
    output = {"T1": "eval_t1_authored", "T3": "eval_t3_handoff",
              "T4": "eval_t4_h750", "T6": "eval_t6_pcb"}.get(key)
    hashes = {}
    result = None
    reason = "no independent verifier"
    try:
        if output:
            board = out / output
            if not board.is_dir() or not board.resolve().is_relative_to(out.resolve()):
                raise FileNotFoundError(output)
            if key != "T3" and not any(board.glob("*.eprj3")):
                raise FileNotFoundError("project index")
            if key != "T3":
                hashes["board"] = digest(project_files(board))
        if key == "T1":
            source = examples / "case1-555-typec-breath-led" / "board_eprj3"
            def endpoints(path):
                enet = extract_enet_from_project(path)
                return sorted((c["props"]["Designator"], pin, item.get("net")) for c in enet["components"].values()
                              for pin, item in c["pinInfoMap"].items())
            same = endpoints(source) == endpoints(board)
            result = same
            reason = f"agent-authored copy preserves endpoints={same}"
        elif key == "T6":
            report = run_tapeout_signoff_file(board)
            result = report["verdict"] != "UNMEASURED" and report.get("summary", {}).get("netcheck_ok", True)
            reason = f"disk signoff={report['verdict']}"
        elif key == "T2":
            bad, good = [dispatch_tool("eda_review_snapshot", {"project_path": str(case2 / rev)})
                         for rev in ("faulty_board", "fixed_board")]
            result = bad["verdict"] == "FAIL" and bad["executive_summary"]["physics_errors"] > 0 and _expected_case2_review(good)
            hashes.update(faulty=bad["input_hashes"]["board"], fixed=good["input_hashes"]["board"])
            reason = "faulty and repaired reviews"
        elif key == "T3":
            handoff = json.loads((board / "hardware_spec.json").read_text(encoding="utf-8"))
            hashes["handoff"] = digest(handoff)
            spice = dispatch_tool("eda_export_spice", {"project_path": str(case3 / "rev_a"),
                                  "focus_net": "MCU_ADC0", "stim_net": "VDD24V"})
            diff = dispatch_tool("eda_diff_revisions", {"old_path": str(case3 / "rev_a"),
                                 "new_path": str(case3 / "rev_b")})
            result = (spice["passed"] and spice["elements_exported"] == 3 and
                      "R3" in diff["netlist_diff"]["added_components"] and
                      handoff.get("mcu") == "STM32F407ZET6" and handoff.get("project") == "open_io_node"
                      and all((board / p).stat().st_size for p in ("board_pins.h", "pcb_constraints.json")))
            reason = "deck, revision delta and handoff files"
        elif key == "T4":
            mux = dispatch_tool("eda_pinmux_check", {"project_path": str(board)})
            components = extract_enet_from_project(board)["components"]
            [pins] = [c["pinInfoMap"] for c in components.values() if c["props"].get("Designator") == "U1"]
            result = mux["passed"] and pins.get("71", {}).get("net") == "USB_DP"
            reason = "final PinMux and U1.71"
        elif key == "T5":
            fixed = case2 / "fixed_board"
            hashes["board"] = digest(project_files(fixed))
            audit = dispatch_tool("eda_pcb_audit", {"project_path": str(fixed)})
            result = audit["passed"] and audit["summary"]["error_count"] == 0
            reason = "PCB audit"
        if output and task.get("_started_ns") and result and not any(
            p.stat().st_mtime_ns >= task["_started_ns"] for p in board.rglob("*")
            if p.is_file() and p.suffix in {".epru", ".epcb2", ".esch2", ".eprj3", ".json" if key == "T3" else ".ecfg"}
        ):
            result, reason = None, "output predates this attempt"
    except (OSError, ValueError, KeyError, RuntimeError, TypeError, subprocess.SubprocessError) as exc:
        reason = f"cannot verify output ({type(exc).__name__})"
    return decide("bench", "disk", {key}, [check(key, result, reason=reason)], hashes)


def _score_task(task: dict[str, Any], called: list[dict[str, Any]], final_text: str) -> dict[str, Any]:
    called_ok = {c["tool"] for c in called if c.get("ok")}
    req_tools = set(task.get("required_tools") or [])
    missing_tools = sorted(req_tools - called_ok)
    missing_facts = [tok for tok in (task.get("answer_checks") or []) if tok not in final_text]
    tool_passed = (not missing_tools) and (not missing_facts)
    engineering = _engineering_result(task)
    return {
        "task_id": task["id"],
        "title": task["title"],
        "passed": tool_passed and engineering["passed"],
        "tool_passed": tool_passed, "engineering_passed": engineering["passed"],
        "engineering": engineering,
        "tools_called": [c["tool"] for c in called],
        "missing_required_tools": missing_tools,
        "missing_answer_tokens": missing_facts,
        "final_answer_excerpt": final_text[:600],
    }


def run_deterministic_mcp_contract(tasks_doc: dict[str, Any]) -> dict[str, Any]:
    """Verify all 6 benchmark tasks through the real JSON-RPC stdio MCP server (offline, zero API key)."""
    orig_cwd = Path.cwd()
    os.chdir(REPO_ROOT)
    try:
        shutil.rmtree(REPO_ROOT / "out" / "eval_t1_authored", ignore_errors=True)
        shutil.rmtree(REPO_ROOT / "out" / "eval_t6_sch", ignore_errors=True)
        shutil.rmtree(REPO_ROOT / "out" / "eval_t6_pcb", ignore_errors=True)
        shutil.rmtree(REPO_ROOT / "out" / "eval_t4_h750", ignore_errors=True)
        t4_spec_with_injected_pinmux_bug = {
            "schema": "agent-eda-flow/sch-spec/v1",
            "board_name": "Eval_T4_H750_USB",
            "board": {"width_mil": 2400, "height_mil": 1800, "layers": 4, "stackup": "JLC04161H-7628"},
            "sheets": ["01_STM32H750最小系统与USB"],
            "parts": [
                {
                    "id": "U1",
                    "mpn": "STM32H750VBT6",
                    "lcsc": "C404010",
                    "value": "STM32H750VBT6",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {
                        "6": "VDD3V3",
                        "11": "VDD3V3",
                        "22": "VDD3V3",
                        "28": "VDD3V3",
                        "50": "VDD3V3",
                        "75": "VDD3V3",
                        "100": "VDD3V3",
                        "10": "GND",
                        "19": "GND",
                        "27": "GND",
                        "49": "GND",
                        "74": "GND",
                        "99": "GND",
                        "48": "_H7_VCAP",
                        "73": "_H7_VCAP",
                        "14": "MCU_NRST",
                        "70": "USB_DM",
                        "9": "USB_DP",
                    },
                },
                {
                    "id": "C1",
                    "mpn": "CL10A225KO8NNNC",
                    "lcsc": "C15850",
                    "value": "2.2uF",
                    "footprint": "C0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "_H7_VCAP", "2": "GND"},
                },
                {
                    "id": "C2",
                    "mpn": "CL10B104KB8NNNC",
                    "lcsc": "C14663",
                    "value": "100nF",
                    "footprint": "C0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "VDD3V3", "2": "GND"},
                },
                {
                    "id": "R1",
                    "mpn": "0603WAF1002T5E",
                    "lcsc": "C25804",
                    "value": "10k",
                    "footprint": "R0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "VDD3V3", "2": "MCU_NRST"},
                },
                {
                    "id": "CN1",
                    "mpn": "TYPE-C-31-M-12",
                    "lcsc": "C165948",
                    "value": "TYPE-C-16P",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {
                        "1": "GND",
                        "2": "GND",
                        "3": "GND",
                        "4": "GND",
                        "A1B12": "GND",
                        "B1A12": "GND",
                        "A4B9": "VDD5V",
                        "B4A9": "VDD5V",
                        "A6": "USB_DP",
                        "B6": "USB_DP",
                        "A7": "USB_DM",
                        "B7": "USB_DM",
                        "A5": "_CC1",
                        "B5": "_CC2",
                    },
                },
                {
                    "id": "R2",
                    "mpn": "0603WAF5101T5E",
                    "lcsc": "C23186",
                    "value": "5.1k",
                    "footprint": "R0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "_CC1", "2": "GND"},
                },
                {
                    "id": "R3",
                    "mpn": "0603WAF5101T5E",
                    "lcsc": "C23186",
                    "value": "5.1k",
                    "footprint": "R0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "_CC2", "2": "GND"},
                },
                {
                    "id": "C3",
                    "mpn": "CL10B104KB8NNNC",
                    "lcsc": "C14663",
                    "value": "100nF",
                    "footprint": "C0603",
                    "sheet": 1,
                    "block": "MCU核心与USB接口",
                    "pins": {"1": "VDD5V", "2": "GND"},
                },
            ],
        }

        rpc_calls = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "eda_calc_impedance",
                    "arguments": {"stackup_code": "JLC04161H-7628", "mode": "cpwg", "target_ohm": 50.0, "gap_mil": 12.0},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "eda_signal",
                    "arguments": {
                        "path": "examples/case1-555-typec-breath-led/board_eprj3",
                        "pin": "U1.3",
                        "hops": 2,
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "eda_draw_pcb",
                    "arguments": {
                        "project_path": "examples/case1-555-typec-breath-led/board_eprj3",
                        "out_dir": "out/eval_t1_authored",
                        "actions": {
                            "colors": {"PWM_OUT": "#2f9e44", "VBUS5V": "#d9480f"},
                            "pours": [
                                {
                                    "net": "GND",
                                    "layer_id": 2,
                                    "name": "POUR_EVAL_L2_GND",
                                    "polygon": [[40, 40], [1860, 40], [1860, 1260], [40, 1260]],
                                }
                            ],
                        },
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 20,
                "method": "tools/call",
                "params": {
                    "name": "eda_review_snapshot",
                    "arguments": {"project_path": "examples/case2-4layer-mcu-emc-audit/faulty_board"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 21,
                "method": "tools/call",
                "params": {
                    "name": "eda_review_snapshot",
                    "arguments": {"project_path": "examples/case2-4layer-mcu-emc-audit/fixed_board"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 30,
                "method": "tools/call",
                "params": {
                    "name": "eda_export_spice",
                    "arguments": {
                        "project_path": "examples/case3-industrial-io-spice-handoff/rev_a",
                        "focus_net": "MCU_ADC0",
                        "stim_net": "VDD24V",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 31,
                "method": "tools/call",
                "params": {
                    "name": "eda_diff_revisions",
                    "arguments": {
                        "old_path": "examples/case3-industrial-io-spice-handoff/rev_a",
                        "new_path": "examples/case3-industrial-io-spice-handoff/rev_b",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 32,
                "method": "tools/call",
                "params": {
                    "name": "eda_export_handoff",
                    "arguments": {
                        "enet_path": "examples/case3-industrial-io-spice-handoff/rev_b",
                        "out_dir": "out/eval_t3_handoff",
                        "project": "open_io_node",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {
                    "name": "eda_lcsc_pins",
                    "arguments": {"identifier": "C404010", "live": False},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 41,
                "method": "tools/call",
                "params": {
                    "name": "eda_sch_build",
                    "arguments": {"spec": t4_spec_with_injected_pinmux_bug, "out_dir": "out/eval_t4_h750"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 42,
                "method": "tools/call",
                "params": {
                    "name": "eda_pinmux_check",
                    "arguments": {"project_path": "out/eval_t4_h750"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 43,
                "method": "tools/call",
                "params": {
                    "name": "eda_sch_patch",
                    "arguments": {
                        "project_path": "out/eval_t4_h750",
                        "patch": {"rewire_pins": {"U1": {"9": "NC", "71": "USB_DP"}}},
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 50,
                "method": "tools/call",
                "params": {
                    "name": "eda_pcb_audit",
                    "arguments": {"project_path": "examples/case2-4layer-mcu-emc-audit/fixed_board"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 60,
                "method": "tools/call",
                "params": {
                    "name": "eda_get_roadmap",
                    "arguments": {"project_path": "examples/case1-555-typec-breath-led/board_eprj3"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 61,
                "method": "tools/call",
                "params": {
                    "name": "eda_plan_init",
                    "arguments": {
                        "project_path": "examples/case1-555-typec-breath-led/board_eprj3",
                        "stackup_code": "JLC04161H-7628",
                        "out_plan_path": "out/eval_t6_board_plan.json",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 62,
                "method": "tools/call",
                "params": {
                    "name": "eda_draw_sch",
                    "arguments": {
                        "design_path": "examples/manual-link/design.json",
                        "out_dir": "out/eval_t6_sch",
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 63,
                "method": "tools/call",
                "params": {
                    "name": "eda_draw_pcb",
                    "arguments": {
                        "project_path": "examples/case4-4layer-industrial-signoff/after_signoff",
                        "out_dir": "out/eval_t6_pcb",
                        "actions": {
                            "colors": {"ANT_MAIN": "#e8590c", "MCU_ETH_CLK": "#1971c2"},
                        },
                    },
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 64,
                "method": "tools/call",
                "params": {
                    "name": "eda_workflow_check",
                    "arguments": {"project_path": "out/eval_t6_pcb"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 65,
                "method": "tools/call",
                "params": {
                    "name": "eda_pcb_audit",
                    "arguments": {"project_path": "out/eval_t6_pcb"},
                },
            },
        ]
        stdin_payload = "\n".join(json.dumps(c, ensure_ascii=False) for c in rpc_calls) + "\n"
        out_buf = io.StringIO()
        with patch("sys.stdin", io.StringIO(stdin_payload)), patch("sys.stdout", out_buf):
            rc = run_mcp_stdio()
        assert rc == 0
        raw_objs = [json.loads(ln) for ln in out_buf.getvalue().strip().splitlines()]
        for obj in raw_objs:
            if "error" in obj:
                raise RuntimeError(f"JSON-RPC call id={obj.get('id')} failed: {obj['error']}")
        responses = {obj["id"]: obj["result"] for obj in raw_objs}

        def _tool_json(rid: int) -> dict[str, Any]:
            return json.loads(responses[rid]["content"][0]["text"])

        t1_imp = _tool_json(10)
        t1_sig = _tool_json(11)
        t1_draw = _tool_json(12)
        t2_faulty = _tool_json(20)
        t2_fixed = _tool_json(21)
        t3_spice = _tool_json(30)
        t3_diff = _tool_json(31)
        t3_handoff = _tool_json(32)
        t4_pins = _tool_json(40)
        t4_build = _tool_json(41)
        t4_pm_bad = _tool_json(42)
        t4_patch = _tool_json(43)
        t5_clean = _tool_json(50)
        t6_rm = _tool_json(60)
        t6_plan = _tool_json(61)
        t6_sch = _tool_json(62)
        t6_pcb = _tool_json(63)
        t6_wf = _tool_json(64)
        t6_aud = _tool_json(65)

        t1_ok = (
            12.5 <= t1_imp["solved_width_mil"] <= 14.0
            and t1_sig.get("start_net") == "PWM_OUT"
            and len(t1_draw.get("added_pours") or []) == 1
            and "PWM_OUT" in (t1_draw.get("colors") or [])
        )
        t2_ok = (
            t2_faulty["passed"] is False
            and t2_faulty["executive_summary"]["physics_errors"] >= 1
            and t2_faulty["executive_summary"]["bom_potential_savings_cny"] >= 60.0
            and _expected_case2_review(t2_fixed)
        )
        t3_ok = (
            t3_spice["ok"] is True
            and t3_spice["elements_exported"] == 3
            and "R3" in t3_diff["netlist_diff"]["added_components"]
            and t3_handoff["mcu"] == "STM32F407ZET6"
        )
        pin71_name = next((p["name"] for p in (t4_pins.get("pins") or []) if str(p["num"]) == "71"), "")
        t4_ok = (
            t4_pins.get("ok") is True
            and t4_pins.get("pin_count") == 100
            and "PA12" in pin71_name
            and t4_build["ok"] is False
            and t4_pm_bad["passed"] is False
            and any(e["gate"] == "G7_ILLEGAL_PINMUX_AF" for e in t4_pm_bad["errors"])
            and t4_patch["ok"] is True
            and t4_patch["preserved_pcb_placements"] >= 7
        )
        t5_ok = (
            t5_clean["passed"] is True
            and t5_clean["summary"]["error_count"] == 0
        )
        t6_ok = (
            t6_rm.get("entry_mode") in {"from_existing_schematic", "resume_pcb_layout"}
            and bool(t6_plan.get("starter_board_plan"))
            and bool((t6_sch.get("canvas") or {}).get("delivery_ready"))
            and set(t6_pcb.get("colors") or []) == {"ANT_MAIN", "MCU_ETH_CLK"}
            and isinstance(t6_wf.get("stages"), list)
            and isinstance(t6_aud.get("summary"), dict)
        )

        return {
            "vendor": "MCP-Stdio-Contract",
            "model": f"deterministic-stdio-v{PKG_VERSION}",
            "protocol": "mcp-jsonrpc-stdio",
            "repo_version": PKG_VERSION,
            "git_commit": _git_short_sha(),
            "benchmark_version": tasks_doc["benchmark_version"],
            "timestamp_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "run_command": "uv run python evals/multi_model_bench.py --mode deterministic-mcp",
            "tools_exposed": len(responses[2]["tools"]),
            "passed": t1_ok and t2_ok and t3_ok and t4_ok and t5_ok and t6_ok,
            "tasks": [
                {"task_id": "T1_stackup_and_agent_draw", "passed": t1_ok, "cpwg_mil": t1_imp["solved_width_mil"], "added_pours": len(t1_draw.get("added_pours") or [])},
                {"task_id": "T2_faulty_vs_fixed_emc_audit", "passed": t2_ok, "faulty_bom_savings_cny": t2_faulty["executive_summary"]["bom_potential_savings_cny"], "fixed_passed": t2_fixed["passed"], "fixed_signoff_errors": t2_fixed["executive_summary"]["signoff_errors"]},
                {"task_id": "T3_spice_diff_and_handoff", "passed": t3_ok, "spice_elements": t3_spice["elements_exported"], "handoff_mcu": t3_handoff["mcu"]},
                {"task_id": "T4_agent_sch_build_pinmux_self_heal", "passed": t4_ok, "h750_pins": t4_pins.get("pin_count"), "preserved_pcb_parts": t4_patch["preserved_pcb_placements"]},
                {"task_id": "T5_clean_board_zero_false_positive", "passed": t5_ok, "error_count": t5_clean["summary"]["error_count"]},
                {"task_id": "T6_agent_authored_sch_and_pcb_closure", "passed": t6_ok, "entry_mode": t6_rm.get("entry_mode"), "sch_delivery_ready": bool((t6_sch.get("canvas") or {}).get("delivery_ready"))},
            ],
        }
    finally:
        os.chdir(orig_cwd)


def _format_markdown_row(report: dict[str, Any]) -> str:
    by_prefix = {t["task_id"].split("_", 1)[0]: ("PASS" if t["passed"] else "FAIL") for t in report.get("tasks", [])}
    cells = [by_prefix.get(k, "—") for k in ("T1", "T2", "T3", "T4", "T5", "T6")]
    verdict = "**已验证**" if report.get("passed") else "待排查"
    saved = report.get("saved_to", "")
    trace = f"[`{saved}`]({saved.replace('evals/', '').replace(chr(92), '/')})" if saved else "—"
    return (
        f"| **{report['vendor']}** | `{report['model']}` | `{report['protocol']}` | `v{report['repo_version']}` | "
        + " | ".join(cells)
        + f" | {verdict} | {trace} |"
    )


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Multi-model MCP compatibility benchmark harness.")
    parser.add_argument("--mode", choices=["live", "deterministic-mcp", "validate-schemas"], default="live")
    parser.add_argument("--vendor-preset", choices=sorted(VENDOR_PRESETS), default=None, help="Auto-fill vendor, protocol, base-url & api-key-env")
    parser.add_argument("--vendor", default="", help="Model vendor name (e.g. Anthropic, Google, OpenAI, DeepSeek)")
    parser.add_argument("--model", default="", help="Exact model ID & version (e.g. deepseek-v4-pro, claude-sonnet-4.6)")
    parser.add_argument("--protocol", choices=["openai", "anthropic", "gemini"], default=None)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key-env", default=None, help="Env var holding the API key (never pass plaintext)")
    parser.add_argument("--tasks", default="", help="Optional comma-separated task prefixes (e.g. T1,T4,T6)")
    parser.add_argument("--max-turns", type=int, default=16, help="Max multi-turn tool calls per task (default: 16)")
    parser.add_argument("--save", action="store_true", help="Write result trace JSON under evals/results/")
    parser.add_argument("--markdown-row", action="store_true", help="Print a ready-to-paste evals/RESULTS.md table row")
    args = parser.parse_args()

    if args.mode == "validate-schemas":
        schema_report = validate_tool_schemas()
        print(json.dumps(schema_report, indent=2, ensure_ascii=False))
        return 0 if schema_report["ok"] else 1

    preset = VENDOR_PRESETS.get(args.vendor_preset or "", {})
    vendor = args.vendor or preset.get("vendor", "")
    protocol = args.protocol or preset.get("protocol", "openai")
    base_url = args.base_url or preset.get("base_url", "https://api.openai.com/v1")
    api_key_env = args.api_key_env or preset.get("api_key_env", "OPENAI_API_KEY")

    tasks_doc = json.loads(TASKS_FILE.read_text(encoding="utf-8"))
    selected_prefixes = {p.strip().upper() for p in args.tasks.split(",") if p.strip()}
    selected_tasks = (
        [t for t in tasks_doc["tasks"] if t["id"].split("_", 1)[0].upper() in selected_prefixes or t["id"].upper() in selected_prefixes]
        if selected_prefixes
        else tasks_doc["tasks"]
    )

    if args.mode == "deterministic-mcp":
        report = run_deterministic_mcp_contract(tasks_doc)
    else:
        if not vendor or not args.model:
            raise SystemExit("Live mode requires --vendor (or --vendor-preset) and --model")
        api_key = os.environ.get(api_key_env, "").strip()
        if not api_key and args.vendor_preset != "ollama":
            raise SystemExit(f"Environment variable '{api_key_env}' is empty or unset.")
        t0 = time.monotonic()
        task_results: list[dict[str, Any]] = []
        for task in selected_tasks:
            task = {**task, "_started_ns": time.time_ns()}
            if protocol == "openai":
                tr = _run_task_openai(task, base_url=base_url, api_key=api_key, model=args.model, max_turns=args.max_turns)
            elif protocol == "anthropic":
                tr = _run_task_anthropic(task, base_url=base_url, api_key=api_key, model=args.model, max_turns=args.max_turns)
            else:
                tr = _run_task_gemini(task, base_url=base_url, api_key=api_key, model=args.model, max_turns=args.max_turns)
            task_results.append(tr)
        report = {
            "vendor": vendor,
            "model": args.model,
            "protocol": protocol,
            "repo_version": PKG_VERSION,
            "git_commit": _git_short_sha(),
            "benchmark_version": tasks_doc["benchmark_version"],
            "timestamp_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "duration_s": round(time.monotonic() - t0, 2),
            "run_command": (
                f"uv run python evals/multi_model_bench.py --vendor {vendor} --model {args.model} "
                f"--protocol {protocol} --base-url {base_url} --api-key-env {api_key_env} --save"
            ),
            "tool_score": sum(t["tool_passed"] for t in task_results),
            "engineering_score": sum(t["engineering_passed"] for t in task_results),
            "passed": bool(task_results) and all(r["passed"] for r in task_results),
            "tasks": task_results,
        }

    if args.save:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"{_sanitize_slug(report['vendor'])}__{_sanitize_slug(report['model'])}.json"
        out_file = RESULTS_DIR / fname
        out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report["saved_to"] = str(out_file.relative_to(REPO_ROOT))

    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.markdown_row:
        print("\nRESULTS_MD_ROW:")
        print(_format_markdown_row(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
