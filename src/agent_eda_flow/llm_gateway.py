"""Zero-dependency multi-vendor LLM gateway with dual-tier routing, probe & 4D token billing.

Author: Jeason Liu · GitHub: @linxi27667
Supports OpenAI-compatible (incl. SSE streaming & custom relay base URLs), Anthropic Messages,
and Google Gemini GenerateContent protocols using Python stdlib only.

Security invariant:
  - API keys are ONLY read from environment variables or `~/.agent-eda/secrets.json`.
  - Raw keys are never logged, never stored in project directories, and never returned over HTTP
    (only masked previews like `sk-****abcd`).
"""

from __future__ import annotations

import json
import os
import stat
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TransportFn = Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]]
StreamCallback = Callable[[str], None]

VENDOR_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "name": "DeepSeek",
        "vendor": "DeepSeek",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "api_key_env": "DEEPSEEK_API_KEY",
        "pricing_cny_per_1m": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.0, "output": 8.0},
    },
    "qwen": {
        "name": "阿里云通义千问 (Qwen)",
        "vendor": "Alibaba-Qwen",
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-max",
        "api_key_env": "DASHSCOPE_API_KEY",
        "pricing_cny_per_1m": {"input": 2.4, "cache_read": 0.48, "cache_write": 2.4, "output": 9.6},
    },
    "glm": {
        "name": "智谱 GLM",
        "vendor": "Zhipu-GLM",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-plus",
        "api_key_env": "ZHIPUAI_API_KEY",
        "pricing_cny_per_1m": {"input": 5.0, "cache_read": 1.0, "cache_write": 5.0, "output": 5.0},
    },
    "kimi": {
        "name": "Moonshot Kimi",
        "vendor": "Moonshot-Kimi",
        "protocol": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-auto",
        "api_key_env": "MOONSHOT_API_KEY",
        "pricing_cny_per_1m": {"input": 4.0, "cache_read": 0.8, "cache_write": 4.0, "output": 16.0},
    },
    "minimax": {
        "name": "MiniMax",
        "vendor": "MiniMax",
        "protocol": "openai",
        "base_url": "https://api.minimax.chat/v1",
        "default_model": "MiniMax-Text-01",
        "api_key_env": "MINIMAX_API_KEY",
        "pricing_cny_per_1m": {"input": 1.0, "cache_read": 0.2, "cache_write": 1.0, "output": 8.0},
    },
    "openai": {
        "name": "OpenAI / 兼容中转站",
        "vendor": "OpenAI",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4.1",
        "api_key_env": "OPENAI_API_KEY",
        "pricing_cny_per_1m": {"input": 14.5, "cache_read": 3.6, "cache_write": 14.5, "output": 58.0},
    },
    "anthropic": {
        "name": "Anthropic Claude",
        "vendor": "Anthropic",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com",
        "default_model": "claude-sonnet-4-20250514",
        "api_key_env": "ANTHROPIC_API_KEY",
        "pricing_cny_per_1m": {"input": 21.8, "cache_read": 2.2, "cache_write": 27.2, "output": 109.0},
    },
    "gemini": {
        "name": "Google Gemini",
        "vendor": "Google-Gemini",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com",
        "default_model": "gemini-2.5-pro",
        "api_key_env": "GEMINI_API_KEY",
        "pricing_cny_per_1m": {"input": 9.0, "cache_read": 2.2, "cache_write": 9.0, "output": 72.0},
    },
    "ollama": {
        "name": "Ollama 本地模型",
        "vendor": "Ollama-Local",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5-coder:14b",
        "api_key_env": "OLLAMA_API_KEY",
        "pricing_cny_per_1m": {"input": 0.0, "cache_read": 0.0, "cache_write": 0.0, "output": 0.0},
    },
}

DEFAULT_CONFIG_DIR = Path.home() / ".agent-eda"


def mask_secret(secret: str) -> str:
    """Mask an API key or secret token so only prefix/suffix hints remain visible."""
    cleaned = (secret or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "*" * len(cleaned)
    prefix = cleaned[:3] if cleaned[:3].isascii() else cleaned[:2]
    return f"{prefix}****{cleaned[-4:]}"


def _atomic_write_json(path: Path, data: Any, *, restricted: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_bytes(raw)
    if restricted:
        try:
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        except OSError:
            pass
    os.replace(tmp, path)


def _normalize_pricing(raw: dict[str, Any] | None) -> dict[str, float] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, float] = {}
    for key in ("input", "cache_read", "cache_write", "output"):
        val = raw.get(key)
        if val is None or val == "":
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if fval < 0:
            continue
        out[key] = fval
    if not out:
        return None
    out.setdefault("cache_read", out.get("input", 0.0))
    out.setdefault("cache_write", out.get("input", 0.0))
    return out


def _normalize_profile(raw: dict[str, Any], index: int = 0) -> dict[str, Any]:
    preset_key = str(raw.get("preset") or "").strip().lower()
    preset = VENDOR_PRESETS.get(preset_key, {})
    protocol = str(raw.get("protocol") or preset.get("protocol") or "openai").strip().lower()
    if protocol not in {"openai", "anthropic", "gemini"}:
        raise ValueError(f"Unsupported LLM protocol: {protocol}")
    role = str(raw.get("role") or "both").strip().lower()
    if role not in {"architect", "worker", "both"}:
        role = "both"
    pid = str(raw.get("id") or f"profile-{index + 1}").strip()
    if not pid:
        raise ValueError("Profile id must be non-empty")
    pricing = _normalize_pricing(raw.get("pricing_cny_per_1m") or preset.get("pricing_cny_per_1m"))
    return {
        "id": pid,
        "name": str(raw.get("name") or preset.get("name") or pid).strip(),
        "vendor": str(raw.get("vendor") or preset.get("vendor") or "Custom").strip(),
        "preset": preset_key or "custom",
        "protocol": protocol,
        "base_url": str(raw.get("base_url") or preset.get("base_url") or "").strip().rstrip("/"),
        "model": str(raw.get("model") or preset.get("default_model") or "").strip(),
        "role": role,
        "api_key_env": str(raw.get("api_key_env") or preset.get("api_key_env") or "").strip(),
        "secret_ref": str(raw.get("secret_ref") or pid).strip(),
        "enabled": bool(raw.get("enabled", True)),
        "pricing_cny_per_1m": pricing,
    }


def _default_profiles_payload() -> dict[str, Any]:
    return {
        "schema": "agent-eda-flow/llm-profiles/v1",
        "architect_profile_id": "deepseek-architect",
        "worker_profile_id": "deepseek-worker",
        "budget_limit_cny": 20.0,
        "profiles": [
            _normalize_profile(
                {
                    "id": "deepseek-architect",
                    "name": "DeepSeek 主架构档（强推理）",
                    "preset": "deepseek",
                    "model": "deepseek-reasoner",
                    "role": "architect",
                    "pricing_cny_per_1m": {"input": 4.0, "cache_read": 1.0, "cache_write": 4.0, "output": 16.0},
                },
                0,
            ),
            _normalize_profile(
                {
                    "id": "deepseek-worker",
                    "name": "DeepSeek 轻量执行档（压缩/补水）",
                    "preset": "deepseek",
                    "model": "deepseek-chat",
                    "role": "worker",
                    "pricing_cny_per_1m": {"input": 2.0, "cache_read": 0.5, "cache_write": 2.0, "output": 8.0},
                },
                1,
            ),
        ],
    }


class ProfileStore:
    """Manages non-secret LLM profiles and separate local-only secrets file."""

    def __init__(self, config_dir: Path | None = None) -> None:
        self.config_dir = Path(config_dir) if config_dir else DEFAULT_CONFIG_DIR
        self.profiles_path = self.config_dir / "profiles.json"
        self.secrets_path = self.config_dir / "secrets.json"

    def _load_raw_secrets(self) -> dict[str, str]:
        if not self.secrets_path.is_file():
            return {}
        try:
            data = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}

    def _save_raw_secrets(self, secrets_map: dict[str, str]) -> None:
        _atomic_write_json(self.secrets_path, secrets_map, restricted=True)

    def load_config(self) -> dict[str, Any]:
        if not self.profiles_path.is_file():
            return _default_profiles_payload()
        try:
            data = json.loads(self.profiles_path.read_text(encoding="utf-8"))
        except Exception:
            return _default_profiles_payload()
        if not isinstance(data, dict):
            return _default_profiles_payload()
        raw_profiles = data.get("profiles") or []
        profiles = [_normalize_profile(p, i) for i, p in enumerate(raw_profiles) if isinstance(p, dict)]
        if not profiles:
            return _default_profiles_payload()
        budget_raw = data.get("budget_limit_cny", 20.0)
        try:
            budget_limit = max(0.0, float(budget_raw))
        except (TypeError, ValueError):
            budget_limit = 20.0
        return {
            "schema": "agent-eda-flow/llm-profiles/v1",
            "architect_profile_id": str(data.get("architect_profile_id") or profiles[0]["id"]),
            "worker_profile_id": str(data.get("worker_profile_id") or profiles[-1]["id"]),
            "budget_limit_cny": budget_limit,
            "profiles": profiles,
        }

    def resolve_api_key(self, profile: dict[str, Any]) -> str:
        secrets_map = self._load_raw_secrets()
        ref = str(profile.get("secret_ref") or profile.get("id") or "")
        if ref and secrets_map.get(ref):
            return secrets_map[ref].strip()
        env_name = str(profile.get("api_key_env") or "").strip()
        if env_name and os.environ.get(env_name):
            return os.environ[env_name].strip()
        return ""

    def list_public_config(self) -> dict[str, Any]:
        """Return profile configuration safe for HTTP API responses (keys strictly masked)."""
        cfg = self.load_config()
        secrets_map = self._load_raw_secrets()
        public_profiles: list[dict[str, Any]] = []
        for p in cfg["profiles"]:
            ref = str(p.get("secret_ref") or p["id"])
            stored = secrets_map.get(ref, "")
            env_name = str(p.get("api_key_env") or "")
            env_val = os.environ.get(env_name, "") if env_name else ""
            active_key = stored or env_val
            key_source = "local_store" if stored else ("env" if env_val else "none")
            public_profiles.append(
                {
                    **p,
                    "has_api_key": bool(active_key),
                    "api_key_masked": mask_secret(active_key),
                    "key_source": key_source,
                }
            )
        return {
            **cfg,
            "profiles": public_profiles,
            "presets": {
                k: {
                    "name": v["name"],
                    "vendor": v["vendor"],
                    "protocol": v["protocol"],
                    "base_url": v["base_url"],
                    "default_model": v["default_model"],
                    "api_key_env": v["api_key_env"],
                    "pricing_cny_per_1m": v["pricing_cny_per_1m"],
                }
                for k, v in VENDOR_PRESETS.items()
            },
        }

    def save_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        raw_profiles = payload.get("profiles") or []
        if not isinstance(raw_profiles, list) or not raw_profiles:
            raise ValueError("profiles must be a non-empty list")
        secrets_map = self._load_raw_secrets()
        cleaned_profiles: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for i, item in enumerate(raw_profiles):
            if not isinstance(item, dict):
                continue
            prof = _normalize_profile(item, i)
            if prof["id"] in seen_ids:
                raise ValueError(f"Duplicate profile id: {prof['id']}")
            seen_ids.add(prof["id"])
            new_key = item.get("api_key")
            if isinstance(new_key, str) and new_key.strip() and "****" not in new_key:
                secrets_map[prof["secret_ref"]] = new_key.strip()
            elif item.get("clear_api_key") is True:
                secrets_map.pop(prof["secret_ref"], None)
            cleaned_profiles.append(prof)
        if not cleaned_profiles:
            raise ValueError("No valid profiles supplied")
        budget_limit = max(0.0, float(payload.get("budget_limit_cny", 20.0)))
        arch_id = str(payload.get("architect_profile_id") or cleaned_profiles[0]["id"])
        work_id = str(payload.get("worker_profile_id") or cleaned_profiles[-1]["id"])
        if arch_id not in seen_ids:
            arch_id = cleaned_profiles[0]["id"]
        if work_id not in seen_ids:
            work_id = cleaned_profiles[-1]["id"]
        stored_cfg = {
            "schema": "agent-eda-flow/llm-profiles/v1",
            "architect_profile_id": arch_id,
            "worker_profile_id": work_id,
            "budget_limit_cny": budget_limit,
            "profiles": cleaned_profiles,
        }
        _atomic_write_json(self.profiles_path, stored_cfg, restricted=False)
        self._save_raw_secrets(secrets_map)
        return self.list_public_config()

    def get_profile(self, profile_id: str) -> dict[str, Any]:
        cfg = self.load_config()
        for p in cfg["profiles"]:
            if p["id"] == profile_id:
                return p
        raise KeyError(f"Unknown profile id: {profile_id}")

    def select_profile_for_role(self, role: str) -> dict[str, Any]:
        """Select architect (strong) or worker (fast/cheap) profile with safe fallback."""
        cfg = self.load_config()
        target_id = (
            cfg["architect_profile_id"] if role == "architect" else cfg["worker_profile_id"]
        )
        by_id = {p["id"]: p for p in cfg["profiles"] if p.get("enabled", True)}
        if target_id in by_id:
            return by_id[target_id]
        for p in cfg["profiles"]:
            if p.get("enabled", True) and p.get("role") in {role, "both"}:
                return p
        return cfg["profiles"][0]


@dataclass
class UsageLedger:
    """4-dimensional token usage and local reference-price cost estimator with soft budget brake."""

    budget_limit_cny: float = 20.0
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_cny: float = 0.0
    unpriced_tokens: int = 0
    calls_count: int = 0
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)

    def record(
        self,
        *,
        model: str,
        role: str,
        usage: dict[str, int] | None,
        pricing_cny_per_1m: dict[str, float] | None = None,
    ) -> float:
        u = usage or {}
        in_tok = max(0, int(u.get("input_tokens") or 0))
        cr_tok = max(0, int(u.get("cache_read_tokens") or 0))
        cw_tok = max(0, int(u.get("cache_write_tokens") or 0))
        out_tok = max(0, int(u.get("output_tokens") or 0))

        self.input_tokens += in_tok
        self.cache_read_tokens += cr_tok
        self.cache_write_tokens += cw_tok
        self.output_tokens += out_tok
        self.calls_count += 1

        call_cost = 0.0
        if pricing_cny_per_1m:
            call_cost = (
                in_tok * float(pricing_cny_per_1m.get("input", 0.0))
                + cr_tok * float(pricing_cny_per_1m.get("cache_read", pricing_cny_per_1m.get("input", 0.0)))
                + cw_tok * float(pricing_cny_per_1m.get("cache_write", pricing_cny_per_1m.get("input", 0.0)))
                + out_tok * float(pricing_cny_per_1m.get("output", 0.0))
            ) / 1_000_000.0
            self.estimated_cost_cny += call_cost
        else:
            self.unpriced_tokens += in_tok + cr_tok + cw_tok + out_tok

        key = f"{model} ({role})"
        slot = self.by_model.setdefault(
            key,
            {
                "model": model,
                "role": role,
                "calls": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "estimated_cost_cny": 0.0,
            },
        )
        slot["calls"] += 1
        slot["input_tokens"] += in_tok
        slot["cache_read_tokens"] += cr_tok
        slot["cache_write_tokens"] += cw_tok
        slot["output_tokens"] += out_tok
        slot["estimated_cost_cny"] = round(slot["estimated_cost_cny"] + call_cost, 6)
        return round(call_cost, 6)

    def check_budget(self) -> str:
        """Return 'ok', 'warning' (>=80%), or 'exceeded' (>=100%) when budget_limit_cny > 0."""
        if self.budget_limit_cny <= 0:
            return "ok"
        ratio = self.estimated_cost_cny / self.budget_limit_cny
        if ratio >= 1.0:
            return "exceeded"
        if ratio >= 0.8:
            return "warning"
        return "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "budget_limit_cny": round(self.budget_limit_cny, 4),
            "budget_status": self.check_budget(),
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.input_tokens + self.cache_read_tokens + self.cache_write_tokens + self.output_tokens,
            "estimated_cost_cny": round(self.estimated_cost_cny, 6),
            "unpriced_tokens": self.unpriced_tokens,
            "calls_count": self.calls_count,
            "estimate_note": "本地参考单价估算，非厂商正式账单",
            "by_model": list(self.by_model.values()),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> UsageLedger:
        if not isinstance(data, dict):
            return cls()
        ledger = cls(
            budget_limit_cny=float(data.get("budget_limit_cny", 20.0)),
            input_tokens=int(data.get("input_tokens", 0)),
            cache_read_tokens=int(data.get("cache_read_tokens", 0)),
            cache_write_tokens=int(data.get("cache_write_tokens", 0)),
            output_tokens=int(data.get("output_tokens", 0)),
            estimated_cost_cny=float(data.get("estimated_cost_cny", 0.0)),
            unpriced_tokens=int(data.get("unpriced_tokens", 0)),
            calls_count=int(data.get("calls_count", 0)),
        )
        for row in data.get("by_model") or []:
            if isinstance(row, dict) and row.get("model"):
                key = f"{row['model']} ({row.get('role', 'both')})"
                ledger.by_model[key] = dict(row)
        return ledger


def _openai_tools_schema(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["inputSchema"],
            },
        }
        for t in tools
    ]


def _anthropic_tools_schema(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "input_schema": t["inputSchema"],
        }
        for t in tools
    ]


def _gemini_tools_schema(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
    for t in tools:
        decl: dict[str, Any] = {"name": t["name"], "description": t["description"]}
        cleaned = _clean(t["inputSchema"])
        if cleaned.get("properties"):
            decl["parameters"] = cleaned
        decls.append(decl)
    return [{"functionDeclarations": decls}] if decls else []


_TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})
_RETRY_BACKOFF_S: tuple[float, ...] = (2.0, 5.0)


def _default_http_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout_s: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    for attempt in range(len(_RETRY_BACKOFF_S) + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in _TRANSIENT_HTTP_CODES and attempt < len(_RETRY_BACKOFF_S):
                time.sleep(_RETRY_BACKOFF_S[attempt])
                continue
            raise RuntimeError(f"HTTP {exc.code} from {url}: {body[:400]}") from exc
    raise RuntimeError(f"HTTP retry exhausted for {url}")


def _http_post_openai_stream(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    *,
    timeout_s: float,
    stream_callback: StreamCallback | None = None,
    reasoning_callback: StreamCallback | None = None,
) -> dict[str, Any]:
    stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    data = json.dumps(stream_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    read_timeout = min(65.0, float(timeout_s))
    total_deadline = max(float(timeout_s), 360.0)
    t0 = time.monotonic()
    for attempt in range(len(_RETRY_BACKOFF_S) + 1):
        streamed_any = False
        try:
            with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    raw_obj = json.loads(resp.read().decode("utf-8", errors="replace"))
                    if reasoning_callback:
                        try:
                            m0 = ((raw_obj.get("choices") or [{}])[0]).get("message") or {}
                            r0 = m0.get("reasoning_content") or m0.get("reasoning") or ""
                            if r0:
                                reasoning_callback(str(r0))
                        except Exception:
                            pass
                    return raw_obj
                content_parts: list[str] = []
                reasoning_parts: list[str] = []
                finish_reason: str | None = None
                tc_by_idx: dict[int, dict[str, Any]] = {}
                usage_raw: dict[str, Any] = {}
                in_think_tag = False
                tag_buf = ""

                def _emit_content_piece(piece: str, _buf: list[str] = content_parts) -> None:
                    _buf.append(piece)
                    if stream_callback:
                        stream_callback(piece)

                def _emit_reasoning_piece(piece: str, _buf: list[str] = reasoning_parts) -> None:
                    _buf.append(piece)
                    if reasoning_callback:
                        reasoning_callback(piece)

                def _feed_content_with_think_split(text_chunk: str, *, flush: bool = False) -> None:
                    nonlocal in_think_tag, tag_buf
                    tag_buf += text_chunk
                    open_tag = "<think>"
                    close_tag = "</think>"
                    while tag_buf:
                        if not in_think_tag:
                            idx = tag_buf.find(open_tag)
                            if idx >= 0:
                                if idx > 0:
                                    _emit_content_piece(tag_buf[:idx])
                                tag_buf = tag_buf[idx + len(open_tag):]
                                in_think_tag = True
                                continue
                            if not flush and "<" in tag_buf:
                                hold = tag_buf.rfind("<")
                                if hold >= 0 and open_tag.startswith(tag_buf[hold:]):
                                    if hold > 0:
                                        _emit_content_piece(tag_buf[:hold])
                                    tag_buf = tag_buf[hold:]
                                    return
                            _emit_content_piece(tag_buf)
                            tag_buf = ""
                        else:
                            idx = tag_buf.find(close_tag)
                            if idx >= 0:
                                if idx > 0:
                                    _emit_reasoning_piece(tag_buf[:idx])
                                tag_buf = tag_buf[idx + len(close_tag):]
                                in_think_tag = False
                                continue
                            if not flush and "<" in tag_buf:
                                hold = tag_buf.rfind("<")
                                if hold >= 0 and close_tag.startswith(tag_buf[hold:]):
                                    if hold > 0:
                                        _emit_reasoning_piece(tag_buf[:hold])
                                    tag_buf = tag_buf[hold:]
                                    return
                            _emit_reasoning_piece(tag_buf)
                            tag_buf = ""

                for raw_line in resp:
                    if time.monotonic() - t0 > total_deadline:
                        raise TimeoutError(f"LLM stream exceeded total deadline ({total_deadline:.0f}s)")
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
                    if isinstance(chunk.get("usage"), dict):
                        usage_raw = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    c0 = choices[0]
                    if c0.get("finish_reason") is not None:
                        finish_reason = c0.get("finish_reason")
                    delta = c0.get("delta") or {}
                    r_chunk = delta.get("reasoning_content") or delta.get("reasoning")
                    if r_chunk:
                        streamed_any = True
                        _emit_reasoning_piece(str(r_chunk))
                    if delta.get("content"):
                        streamed_any = True
                        _feed_content_with_think_split(str(delta["content"]))
                    for tc in delta.get("tool_calls") or []:
                        streamed_any = True
                        idx = int(tc.get("index", 0))
                        slot = tc_by_idx.setdefault(
                            idx,
                            {"id": "", "type": "function", "function": {"name": "", "arguments": ""}},
                        )
                        if tc.get("id"):
                            slot["id"] = str(tc["id"])
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += str(fn["arguments"])
                if tag_buf:
                    _feed_content_with_think_split("", flush=True)
                msg: dict[str, Any] = {"role": "assistant", "content": "".join(content_parts)}
                if reasoning_parts:
                    msg["reasoning_content"] = "".join(reasoning_parts)
                if tc_by_idx:
                    msg["tool_calls"] = [tc_by_idx[k] for k in sorted(tc_by_idx)]
                return {
                    "choices": [{"finish_reason": finish_reason, "message": msg}],
                    "usage": usage_raw,
                }
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            # Some OpenAI-compatible relays reject stream_options; fall back to non-streaming JSON.
            if exc.code == 400 and "stream_options" in body:
                raw_fb = _default_http_json(url, headers, {**payload, "stream": False}, timeout_s)
                if reasoning_callback:
                    m0 = ((raw_fb.get("choices") or [{}])[0]).get("message") or {}
                    r0 = m0.get("reasoning_content") or m0.get("reasoning") or ""
                    if r0:
                        reasoning_callback(str(r0))
                return raw_fb
            if (
                exc.code in _TRANSIENT_HTTP_CODES
                and not streamed_any
                and attempt < len(_RETRY_BACKOFF_S)
                and (time.monotonic() - t0 + _RETRY_BACKOFF_S[attempt]) < total_deadline
            ):
                time.sleep(_RETRY_BACKOFF_S[attempt])
                continue
            raise RuntimeError(f"HTTP {exc.code} from {url}: {body[:400]}") from exc
    raise RuntimeError(f"HTTP stream retry exhausted for {url}")


def _extract_usage_4d(protocol: str, raw_usage: dict[str, Any] | None) -> dict[str, int]:
    u = raw_usage or {}
    if protocol == "openai":
        prompt_total = int(u.get("prompt_tokens") or 0)
        details = u.get("prompt_tokens_details") or {}
        cache_read = int(details.get("cached_tokens") or u.get("prompt_cache_hit_tokens") or 0)
        cache_write = int(details.get("cache_write_tokens") or 0)
        input_uncached = max(0, prompt_total - cache_read - cache_write)
        return {
            "input_tokens": input_uncached,
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "output_tokens": int(u.get("completion_tokens") or 0),
        }
    if protocol == "anthropic":
        return {
            "input_tokens": int(u.get("input_tokens") or 0),
            "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0),
            "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
        }
    if protocol == "gemini":
        prompt_total = int(u.get("promptTokenCount") or 0)
        cache_read = int(u.get("cachedContentTokenCount") or 0)
        return {
            "input_tokens": max(0, prompt_total - cache_read),
            "cache_read_tokens": cache_read,
            "cache_write_tokens": 0,
            "output_tokens": int(u.get("candidatesTokenCount") or 0),
        }
    return {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0}


def _safe_parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"_raw": raw}
    return {}


def chat_completion(
    profile: dict[str, Any],
    *,
    api_key: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    stream_callback: StreamCallback | None = None,
    reasoning_callback: StreamCallback | None = None,
    timeout_s: float = 180.0,
    max_tokens: int = 8192,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Execute one unified LLM turn across OpenAI / Anthropic / Gemini protocols.

    Normalized return:
      {
        "content": str,
        "reasoning": str,
        "tool_calls": [{"id": str, "name": str, "arguments": dict}],
        "finish_reason": str,
        "usage": {"input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens"},
        "model": str,
        "protocol": str,
      }
    """
    protocol = str(profile.get("protocol") or "openai").lower()
    base_url = str(profile.get("base_url") or "").rstrip("/")
    model = str(profile.get("model") or "")
    if not base_url or not model:
        raise ValueError(f"Profile {profile.get('id')} is missing base_url or model")

    tool_list = tools or []

    if protocol == "openai":
        url = f"{base_url}/chat/completions"
        headers: dict[str, str] = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if tool_list:
            payload["tools"] = _openai_tools_schema(tool_list)
            payload["tool_choice"] = "auto"
        if transport is not None:
            raw = transport(url, headers, payload, timeout_s)
        elif stream_callback is not None or reasoning_callback is not None:
            raw = _http_post_openai_stream(
                url,
                headers,
                payload,
                timeout_s=timeout_s,
                stream_callback=stream_callback,
                reasoning_callback=reasoning_callback,
            )
        else:
            raw = _default_http_json(url, headers, payload, timeout_s)
        c0 = (raw.get("choices") or [{}])[0]
        msg = c0.get("message") or {}
        r_text = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        if transport is not None and r_text and reasoning_callback is not None:
            reasoning_callback(r_text)
        tcs = [
            {
                "id": str(tc.get("id") or f"call_{idx}"),
                "name": str((tc.get("function") or {}).get("name") or ""),
                "arguments": _safe_parse_args((tc.get("function") or {}).get("arguments")),
            }
            for idx, tc in enumerate(msg.get("tool_calls") or [])
        ]
        return {
            "content": str(msg.get("content") or ""),
            "reasoning": r_text,
            "tool_calls": tcs,
            "finish_reason": str(c0.get("finish_reason") or "stop"),
            "usage": _extract_usage_4d("openai", raw.get("usage")),
            "model": model,
            "protocol": protocol,
        }

    if protocol == "anthropic":
        url = f"{base_url}/v1/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        }
        sys_parts: list[str] = []
        ant_msgs: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                sys_parts.append(str(m.get("content") or ""))
            elif role == "tool":
                ant_msgs.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": str(m.get("tool_call_id") or "call_0"),
                                "content": str(m.get("content") or ""),
                            }
                        ],
                    }
                )
            elif role == "assistant" and m.get("tool_calls"):
                blocks: list[dict[str, Any]] = []
                if m.get("content"):
                    blocks.append({"type": "text", "text": str(m["content"])})
                for tc in m["tool_calls"]:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(tc.get("id") or "call_0"),
                            "name": str(tc.get("name") or (tc.get("function") or {}).get("name") or ""),
                            "input": _safe_parse_args(
                                tc.get("arguments")
                                if "arguments" in tc
                                else (tc.get("function") or {}).get("arguments")
                            ),
                        }
                    )
                ant_msgs.append({"role": "assistant", "content": blocks})
            else:
                ant_msgs.append({"role": "assistant" if role == "assistant" else "user", "content": str(m.get("content") or "")})
        payload = {"model": model, "max_tokens": max_tokens, "messages": ant_msgs}
        if sys_parts:
            payload["system"] = "\n\n".join(sys_parts)
        if tool_list:
            payload["tools"] = _anthropic_tools_schema(tool_list)
        fn = transport or _default_http_json
        raw = fn(url, headers, payload, timeout_s)
        texts: list[str] = []
        think_texts: list[str] = []
        tcs = []
        for idx, blk in enumerate(raw.get("content") or []):
            if blk.get("type") == "text":
                texts.append(str(blk.get("text") or ""))
            elif blk.get("type") == "thinking":
                think_texts.append(str(blk.get("thinking") or ""))
            elif blk.get("type") == "tool_use":
                tcs.append(
                    {
                        "id": str(blk.get("id") or f"call_{idx}"),
                        "name": str(blk.get("name") or ""),
                        "arguments": _safe_parse_args(blk.get("input")),
                    }
                )
        content_txt = "".join(texts)
        think_txt = "".join(think_texts)
        if think_txt and reasoning_callback:
            reasoning_callback(think_txt)
        if content_txt and stream_callback:
            stream_callback(content_txt)
        return {
            "content": content_txt,
            "reasoning": think_txt,
            "tool_calls": tcs,
            "finish_reason": str(raw.get("stop_reason") or "stop"),
            "usage": _extract_usage_4d("anthropic", raw.get("usage")),
            "model": model,
            "protocol": protocol,
        }

    if protocol == "gemini":
        url = f"{base_url}/v1beta/models/{model}:generateContent?key={api_key}"
        headers = {}
        sys_parts = []
        contents: list[dict[str, Any]] = []
        for m in messages:
            role = m.get("role")
            if role == "system":
                sys_parts.append(str(m.get("content") or ""))
            elif role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    "name": str(m.get("name") or "tool"),
                                    "response": {"result": str(m.get("content") or "")},
                                }
                            }
                        ],
                    }
                )
            else:
                contents.append(
                    {
                        "role": "model" if role == "assistant" else "user",
                        "parts": [{"text": str(m.get("content") or "")}],
                    }
                )
        payload = {"contents": contents}
        if sys_parts:
            payload["systemInstruction"] = {"parts": [{"text": "\n\n".join(sys_parts)}]}
        if tool_list:
            payload["tools"] = _gemini_tools_schema(tool_list)
        fn = transport or _default_http_json
        raw = fn(url, headers, payload, timeout_s)
        cand0 = (raw.get("candidates") or [{}])[0]
        parts = (cand0.get("content") or {}).get("parts") or []
        texts = []
        tcs = []
        for idx, part in enumerate(parts):
            if "text" in part:
                texts.append(str(part["text"]))
            elif "functionCall" in part:
                fc = part["functionCall"] or {}
                tcs.append(
                    {
                        "id": f"call_{idx}",
                        "name": str(fc.get("name") or ""),
                        "arguments": _safe_parse_args(fc.get("args")),
                    }
                )
        content_txt = "".join(texts)
        if content_txt and stream_callback:
            stream_callback(content_txt)
        return {
            "content": content_txt,
            "reasoning": "",
            "tool_calls": tcs,
            "finish_reason": str(cand0.get("finishReason") or "STOP"),
            "usage": _extract_usage_4d("gemini", raw.get("usageMetadata")),
            "model": model,
            "protocol": protocol,
        }

    raise ValueError(f"Unsupported protocol: {protocol}")


def probe_profile(
    profile: dict[str, Any],
    *,
    api_key: str,
    timeout_s: float = 15.0,
    transport: TransportFn | None = None,
) -> dict[str, Any]:
    """Run a tiny connectivity & auth probe against a configured LLM profile without exposing secrets."""
    t0 = time.monotonic()
    try:
        resp = chat_completion(
            profile,
            api_key=api_key,
            messages=[{"role": "user", "content": "ping"}],
            tools=[],
            max_tokens=8,
            timeout_s=timeout_s,
            transport=transport,
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        return {
            "ok": True,
            "profile_id": profile.get("id"),
            "protocol": profile.get("protocol"),
            "model": profile.get("model"),
            "latency_ms": latency_ms,
            "status": "PASS",
            "usage": resp.get("usage") or {},
            "error": None,
        }
    except Exception as exc:
        latency_ms = int((time.monotonic() - t0) * 1000)
        err_msg = str(exc)
        if api_key:
            err_msg = err_msg.replace(api_key, mask_secret(api_key))
        return {
            "ok": False,
            "profile_id": profile.get("id"),
            "protocol": profile.get("protocol"),
            "model": profile.get("model"),
            "latency_ms": latency_ms,
            "status": "FAIL",
            "error": err_msg[:300],
        }
