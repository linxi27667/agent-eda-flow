"""Zero-dependency Multi-Model MCP Compatibility Benchmark Harness for `agent-eda-flow`.

Runs the exact same 5 competition benchmark tasks (`evals/tasks.json`) against the real
50-tool `agent-eda-flow` MCP server across multiple model vendors (OpenAI-compatible,
Anthropic, Google Gemini, or offline deterministic MCP contract verification), recording
reproducible traces into `evals/results/<vendor>_<model>.json`.

Security: API keys are ALWAYS read from environment variables (`--api-key-env`), NEVER stored in files.

Examples:
  # 1. Offline deterministic MCP JSON-RPC contract test (0 network, runs in CI)
  uv run python evals/multi_model_bench.py --mode deterministic-mcp

  # 2. Run against any OpenAI-compatible vendor (DeepSeek / Qwen / GLM / Kimi / Doubao / OpenAI / MiniMax)
  $env:DEEPSEEK_API_KEY="sk-..."
  uv run python evals/multi_model_bench.py --vendor DeepSeek --model deepseek-chat \
      --protocol openai --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY

  # 3. Run against Anthropic Claude
  uv run python evals/multi_model_bench.py --vendor Anthropic --model claude-sonnet-4-20250514 \
      --protocol anthropic --api-key-env ANTHROPIC_API_KEY

  # 4. Run against Google Gemini
  uv run python evals/multi_model_bench.py --vendor Google --model gemini-2.5-pro \
      --protocol gemini --api-key-env GEMINI_API_KEY
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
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
                out[k] = {pk: _clean(pv) for pk, pv in v.items() if isinstance(pv, dict)}
            elif k == "items" and isinstance(v, dict):
                out[k] = _clean(v)
            else:
                out[k] = v
        return out

    return [
        {
            "functionDeclarations": [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": _clean(t["inputSchema"]),
                }
                for t in TOOLS
            ]
        }
    ]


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
    max_turns: int = 10,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}"}
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": "你是硬件工程 AI 助手，请务必通过提供的 agent-eda MCP 工具获取真实数据并给出精确数值结论。",
        },
        {"role": "user", "content": task["prompt"]},
    ]
    tools = _openai_tools_schema()
    called: list[dict[str, Any]] = []
    final_text = ""

    for _ in range(max_turns):
        resp = _http_post_json(url, headers, {"model": model, "messages": messages, "tools": tools, "temperature": 0})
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
    max_turns: int = 10,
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
                "max_tokens": 2048,
                "system": "你是硬件工程 AI 助手，请务必通过提供的 agent-eda MCP 工具获取真实数据并给出精确数值结论。",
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
    max_turns: int = 10,
) -> dict[str, Any]:
    root = (base_url or "https://generativelanguage.googleapis.com").rstrip("/")
    url = f"{root}/v1beta/models/{model}:generateContent?key={api_key}"
    contents: list[dict[str, Any]] = [{"role": "user", "parts": [{"text": task["prompt"]}]}]
    tools = _gemini_tools_schema()
    called: list[dict[str, Any]] = []
    final_text = ""

    for _ in range(max_turns):
        resp = _http_post_json(url, {}, {"contents": contents, "tools": tools})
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


def _score_task(task: dict[str, Any], called: list[dict[str, Any]], final_text: str) -> dict[str, Any]:
    called_ok = {c["tool"] for c in called if c.get("ok")}
    req_tools = set(task.get("required_tools") or [])
    missing_tools = sorted(req_tools - called_ok)
    missing_facts = [tok for tok in (task.get("answer_checks") or []) if tok not in final_text]
    passed = (not missing_tools) and (not missing_facts)
    return {
        "task_id": task["id"],
        "title": task["title"],
        "passed": passed,
        "tools_called": [c["tool"] for c in called],
        "missing_required_tools": missing_tools,
        "missing_answer_tokens": missing_facts,
        "final_answer_excerpt": final_text[:600],
    }


def run_deterministic_mcp_contract(tasks_doc: dict[str, Any]) -> dict[str, Any]:
    """Verify all 5 benchmark tasks through the real JSON-RPC stdio MCP server (offline, zero API key)."""
    orig_cwd = Path.cwd()
    os.chdir(REPO_ROOT)
    try:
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
                    "name": "eda_auto_layout",
                    "arguments": {
                        "project_path": "examples/case1-555-typec-breath-led/board_eprj3",
                        "out_path": "out/eval_t1_routed",
                        "stackup_code": "JLC04161H-7628",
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
        t1_al = _tool_json(11)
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

        t1_ok = (
            12.5 <= t1_imp["solved_width_mil"] <= 14.0
            and t1_al["ok"] is True
            and t1_al["routing"]["connections_routed"] == 18
            and t1_al["signoff"]["eprj3_gates"]["drc"]["score"] == 100
        )
        t2_ok = (
            t2_faulty["passed"] is False
            and t2_faulty["executive_summary"]["physics_errors"] >= 1
            and t2_faulty["executive_summary"]["bom_potential_savings_cny"] >= 60.0
            and t2_fixed["passed"] is True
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
            "passed": t1_ok and t2_ok and t3_ok and t4_ok and t5_ok,
            "tasks": [
                {"task_id": "T1_stackup_and_autolayout", "passed": t1_ok, "cpwg_mil": t1_imp["solved_width_mil"], "drc_score": t1_al["signoff"]["eprj3_gates"]["drc"]["score"]},
                {"task_id": "T2_faulty_vs_fixed_emc_audit", "passed": t2_ok, "faulty_bom_savings_cny": t2_faulty["executive_summary"]["bom_potential_savings_cny"], "fixed_passed": t2_fixed["passed"]},
                {"task_id": "T3_spice_diff_and_handoff", "passed": t3_ok, "spice_elements": t3_spice["elements_exported"], "handoff_mcu": t3_handoff["mcu"]},
                {"task_id": "T4_agent_sch_build_pinmux_self_heal", "passed": t4_ok, "h750_pins": t4_pins.get("pin_count"), "preserved_pcb_parts": t4_patch["preserved_pcb_placements"]},
                {"task_id": "T5_clean_board_zero_false_positive", "passed": t5_ok, "error_count": t5_clean["summary"]["error_count"]},
            ],
        }
    finally:
        os.chdir(orig_cwd)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Multi-model MCP compatibility benchmark harness.")
    parser.add_argument("--mode", choices=["live", "deterministic-mcp"], default="live")
    parser.add_argument("--vendor", default="", help="Model vendor name (e.g. Anthropic, Google, OpenAI, DeepSeek)")
    parser.add_argument("--model", default="", help="Exact model ID & version (e.g. deepseek-chat, claude-sonnet-4-20250514)")
    parser.add_argument("--protocol", choices=["openai", "anthropic", "gemini"], default="openai")
    parser.add_argument("--base-url", default="https://api.openai.com/v1")
    parser.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding the API key (never pass plaintext)")
    parser.add_argument("--save", action="store_true", help="Write result trace JSON under evals/results/")
    args = parser.parse_args()

    tasks_doc = json.loads(TASKS_FILE.read_text(encoding="utf-8"))

    if args.mode == "deterministic-mcp":
        report = run_deterministic_mcp_contract(tasks_doc)
    else:
        if not args.vendor or not args.model:
            raise SystemExit("Live mode requires --vendor and --model")
        api_key = os.environ.get(args.api_key_env, "").strip()
        if not api_key:
            raise SystemExit(f"Environment variable '{args.api_key_env}' is empty or unset.")
        t0 = time.monotonic()
        task_results: list[dict[str, Any]] = []
        for task in tasks_doc["tasks"]:
            if args.protocol == "openai":
                tr = _run_task_openai(task, base_url=args.base_url, api_key=api_key, model=args.model)
            elif args.protocol == "anthropic":
                tr = _run_task_anthropic(task, base_url=args.base_url, api_key=api_key, model=args.model)
            else:
                tr = _run_task_gemini(task, base_url=args.base_url, api_key=api_key, model=args.model)
            task_results.append(tr)
        report = {
            "vendor": args.vendor,
            "model": args.model,
            "protocol": args.protocol,
            "repo_version": PKG_VERSION,
            "git_commit": _git_short_sha(),
            "benchmark_version": tasks_doc["benchmark_version"],
            "timestamp_utc": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
            "duration_s": round(time.monotonic() - t0, 2),
            "run_command": (
                f"uv run python evals/multi_model_bench.py --vendor {args.vendor} --model {args.model} "
                f"--protocol {args.protocol} --base-url {args.base_url} --api-key-env {args.api_key_env} --save"
            ),
            "passed": all(r["passed"] for r in task_results),
            "tasks": task_results,
        }

    if args.save:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        fname = f"{_sanitize_slug(report['vendor'])}__{_sanitize_slug(report['model'])}.json"
        out_file = RESULTS_DIR / fname
        out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        report["saved_to"] = str(out_file.relative_to(REPO_ROOT))

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
