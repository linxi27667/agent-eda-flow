"""Hot-pluggable plugin registry, config persistence, live drop-in loader & scaffolding (`Wave 8.0`)."""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .builtin_adapters import get_builtin_plugins
from .spec import (
    VALID_CATEGORIES,
    VERDICT_EXIT_CODES,
    VERDICT_PASS,
    VERDICT_UNMEASURED,
    PluginContext,
    PluginHandler,
    PluginResult,
    PluginSpec,
    aggregate_verdicts,
    normalize_result,
    validate_plugin_name,
)

DEFAULT_PROJECT_CONFIG_NAME = ".agent-eda-plugins.json"
ENV_PLUGIN_CONFIG = "AGENT_EDA_PLUGIN_CONFIG"
ENV_PLUGIN_DIRS = "AGENT_EDA_PLUGIN_DIRS"
ENTRYPOINT_GROUP = "agent_eda_flow.plugins"

_PROJECT_FILE_SUFFIXES = frozenset(
    {".eprj3", ".epro2", ".epcb2", ".esch2", ".epru", ".enet", ".json", ".zip", ".csv", ".tsv"}
)


def _empty_config() -> dict[str, Any]:
    return {"enabled": [], "disabled": [], "plugin_dirs": [], "config": {}}


def _resolve_project_dir(project_dir: str | Path | None) -> Path | None:
    if project_dir is None:
        return None
    p = Path(project_dir).expanduser()
    if p.exists():
        return p.parent.resolve() if p.is_file() else p.resolve()
    if p.suffix.lower() in _PROJECT_FILE_SUFFIXES:
        return p.parent.resolve()
    return p.resolve()


def _user_config_path() -> Path:
    override = os.environ.get(ENV_PLUGIN_CONFIG, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agent-eda" / "plugins.json"


def _user_dropin_dir() -> Path:
    override = os.environ.get(ENV_PLUGIN_CONFIG, "").strip()
    if override:
        return Path(override).expanduser().parent / "plugins"
    return Path.home() / ".agent-eda" / "plugins"


def _project_config_path(project_dir: Path | None) -> Path | None:
    if project_dir is None:
        return None
    return project_dir / DEFAULT_PROJECT_CONFIG_NAME


def _project_dropin_dir(project_dir: Path | None) -> Path | None:
    if project_dir is None:
        return None
    return project_dir / ".agent-eda" / "plugins"


def _read_config_file(path: Path | None, load_errors: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return _empty_config()
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        if load_errors is not None:
            load_errors.append(
                {
                    "path": str(path),
                    "source": "config",
                    "error_type": type(exc).__name__,
                    "error": f"Failed to parse plugin config JSON: {exc}",
                }
            )
        return _empty_config()
    if not isinstance(raw, Mapping):
        if load_errors is not None:
            load_errors.append(
                {
                    "path": str(path),
                    "source": "config",
                    "error_type": "TypeError",
                    "error": "Plugin config root must be a JSON object.",
                }
            )
        return _empty_config()
    return {
        "enabled": [str(x).strip() for x in (raw.get("enabled") or []) if str(x).strip()],
        "disabled": [str(x).strip() for x in (raw.get("disabled") or []) if str(x).strip()],
        "plugin_dirs": [str(x).strip() for x in (raw.get("plugin_dirs") or []) if str(x).strip()],
        "config": dict(raw.get("config")) if isinstance(raw.get("config"), Mapping) else {},
    }


def _write_config_file(path: Path, data: dict[str, Any]) -> None:
    payload = {
        "enabled": sorted({str(x).strip() for x in (data.get("enabled") or []) if str(x).strip()}),
        "disabled": sorted({str(x).strip() for x in (data.get("disabled") or []) if str(x).strip()}),
        "plugin_dirs": [str(x).strip() for x in (data.get("plugin_dirs") or []) if str(x).strip()],
        "config": dict(data.get("config")) if isinstance(data.get("config"), Mapping) else {},
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _extract_handlers_from_obj(obj: Any, origin_label: str) -> list[PluginHandler]:
    """Extract one or more `PluginHandler` instances from a module, callable, or handler object."""
    if isinstance(obj, PluginHandler):
        return [obj]

    if isinstance(obj, (list, tuple)):
        out: list[PluginHandler] = []
        for item in obj:
            if not isinstance(item, PluginHandler):
                raise TypeError(
                    f"'{origin_label}' returned non-PluginHandler element: {type(item).__name__}"
                )
            out.append(item)
        return out

    # Drop-in module protocol: register() > PLUGIN / PLUGINS > (PLUGIN_SPEC, run[, doctor])
    reg_fn = getattr(obj, "register", None)
    if callable(reg_fn):
        res = reg_fn()
        return _extract_handlers_from_obj(res, f"{origin_label}.register()")

    single = getattr(obj, "PLUGIN", None)
    if single is not None:
        return _extract_handlers_from_obj(single, f"{origin_label}.PLUGIN")

    many = getattr(obj, "PLUGINS", None)
    if many is not None:
        return _extract_handlers_from_obj(many, f"{origin_label}.PLUGINS")

    spec_obj = getattr(obj, "PLUGIN_SPEC", None)
    run_fn = getattr(obj, "run", None)
    if isinstance(spec_obj, PluginSpec) and callable(run_fn):
        doctor_fn = getattr(obj, "doctor", None)
        if doctor_fn is not None and not callable(doctor_fn):
            raise TypeError(f"'{origin_label}.doctor' must be callable or None.")
        return [PluginHandler(spec=spec_obj, run=run_fn, doctor=doctor_fn)]

    if callable(obj):
        return _extract_handlers_from_obj(obj(), f"{origin_label}()")

    raise ValueError(
        f"'{origin_label}' does not export register(), PLUGIN, or (PLUGIN_SPEC, run)."
    )


def _check_optional_dep(dep: str) -> bool:
    return bool(shutil.which(dep) or importlib.util.find_spec(dep))


def _sanitize_mod_token(name: str) -> str:
    return re.sub(r"[^0-9A-Za-z_]", "_", name) or "plugin"


class PluginRegistry:
    """Hot-pluggable capability bus supporting layered discovery, config persistence, and live reload."""

    def __init__(
        self,
        project_dir: str | Path | None = None,
        extra_dirs: Sequence[str | Path] | None = None,
    ) -> None:
        self.project_dir: Path | None = _resolve_project_dir(project_dir)
        self.extra_dirs: list[Path] = [Path(d).expanduser().resolve() for d in (extra_dirs or ())]
        self._handlers: dict[str, PluginHandler] = {}
        self.load_errors: list[dict[str, Any]] = []
        self.scan_dirs: list[dict[str, Any]] = []
        self._load_seq: int = 0
        self.reload(project_dir=self.project_dir, extra_dirs=self.extra_dirs)

    def _register_handler(self, handler: PluginHandler, *, source: str, module_path: str) -> None:
        stamped = handler.with_source(source=source, module_path=module_path)
        self._handlers[stamped.spec.name] = stamped

    def _load_dropin_file(self, py_file: Path, *, source: str) -> None:
        resolved = py_file.resolve()
        try:
            st = resolved.stat()
            safe_stem = _sanitize_mod_token(resolved.stem)
            mod_name = f"_agent_eda_dropin_{safe_stem}_{st.st_mtime_ns}"
            if mod_name in sys.modules:
                self._load_seq += 1
                mod_name = f"{mod_name}_{self._load_seq}"
            importlib.invalidate_caches()
            mod_spec = importlib.util.spec_from_file_location(mod_name, str(resolved))
            if mod_spec is None or mod_spec.loader is None:
                raise ImportError(f"Could not construct module spec for {resolved}")
            module = importlib.util.module_from_spec(mod_spec)
            sys.modules[mod_name] = module
            try:
                mod_spec.loader.exec_module(module)
            except Exception:
                sys.modules.pop(mod_name, None)
                raise
            handlers = _extract_handlers_from_obj(module, resolved.name)
            for h in handlers:
                self._register_handler(h, source=source, module_path=str(resolved))
        except Exception as exc:
            self.load_errors.append(
                {
                    "path": str(resolved),
                    "source": source,
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )

    def _scan_dropin_dir(self, directory: Path, *, source: str) -> None:
        resolved_dir = directory.expanduser().resolve()
        exists = resolved_dir.is_dir()
        self.scan_dirs.append({"path": str(resolved_dir), "source": source, "exists": exists})
        if not exists:
            return
        for py_file in sorted(resolved_dir.glob("*.py")):
            if py_file.name.startswith("_") or py_file.name.startswith("test_") or py_file.name.endswith("_test.py"):
                continue
            self._load_dropin_file(py_file, source=source)

    def _load_entrypoints(self) -> None:
        try:
            eps = importlib.metadata.entry_points(group=ENTRYPOINT_GROUP)
        except Exception as exc:
            self.load_errors.append(
                {
                    "path": f"entry_points:{ENTRYPOINT_GROUP}",
                    "source": "entrypoint",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            )
            return

        for ep in sorted(eps, key=lambda item: item.name):
            try:
                loaded = ep.load()
                handlers = _extract_handlers_from_obj(loaded, f"entrypoint:{ep.name}")
                for h in handlers:
                    self._register_handler(h, source="entrypoint", module_path=str(ep.value))
            except Exception as exc:
                self.load_errors.append(
                    {
                        "path": f"entrypoint:{ep.name} ({ep.value})",
                        "source": "entrypoint",
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                    }
                )

    def reload(
        self,
        project_dir: str | Path | None = None,
        extra_dirs: Sequence[str | Path] | None = None,
    ) -> PluginRegistry:
        """Clear cached handlers and re-discover all built-in, entrypoint, and drop-in plugins."""
        if project_dir is not None:
            self.project_dir = _resolve_project_dir(project_dir)
        if extra_dirs is not None:
            self.extra_dirs = [Path(d).expanduser().resolve() for d in extra_dirs]

        self._handlers = {}
        self.load_errors = []
        self.scan_dirs = []

        user_cfg_path = _user_config_path()
        user_cfg = _read_config_file(user_cfg_path, self.load_errors)
        proj_cfg_path = _project_config_path(self.project_dir)
        proj_cfg = _read_config_file(proj_cfg_path, self.load_errors)

        # 1. Built-in plugins
        for handler in get_builtin_plugins():
            self._register_handler(
                handler,
                source="builtin",
                module_path="agent_eda_flow.plugins.builtin_adapters",
            )

        # 2. Installed Python entry points (`agent_eda_flow.plugins`)
        self._load_entrypoints()

        # 3. User drop-in directory (`~/.agent-eda/plugins/*.py` + user config `plugin_dirs`)
        self._scan_dropin_dir(_user_dropin_dir(), source="user-dropin")
        for raw_dir in user_cfg.get("plugin_dirs") or []:
            p = Path(raw_dir).expanduser()
            if not p.is_absolute():
                p = user_cfg_path.parent / p
            self._scan_dropin_dir(p, source="user-dropin")

        # 4. Env `AGENT_EDA_PLUGIN_DIRS` (`os.pathsep`-separated directories)
        raw_env_dirs = os.environ.get(ENV_PLUGIN_DIRS, "")
        for tok in raw_env_dirs.split(os.pathsep):
            cleaned = tok.strip()
            if cleaned:
                self._scan_dropin_dir(Path(cleaned), source="env-dropin")

        # 5. Project drop-in directory (`<project_dir>/.agent-eda/plugins/*.py` + config + extra_dirs)
        proj_dropin = _project_dropin_dir(self.project_dir)
        if proj_dropin is not None:
            self._scan_dropin_dir(proj_dropin, source="project-dropin")
        if self.project_dir is not None:
            for raw_dir in proj_cfg.get("plugin_dirs") or []:
                p = Path(raw_dir).expanduser()
                if not p.is_absolute():
                    p = self.project_dir / p
                self._scan_dropin_dir(p, source="project-dropin")
        for extra_dir in self.extra_dirs:
            self._scan_dropin_dir(extra_dir, source="project-dropin")

        return self

    def _ensure_project_dir(self, project_dir: str | Path | None) -> Path | None:
        eff_dir = _resolve_project_dir(project_dir) if project_dir is not None else self.project_dir
        if project_dir is not None and eff_dir != self.project_dir:
            self.reload(project_dir=eff_dir)
        return eff_dir

    def get(self, name: str) -> PluginHandler | None:
        return self._handlers.get(name)

    def names(self) -> list[str]:
        return sorted(self._handlers)

    def _resolve_states(
        self,
        *,
        project_dir: Path | None,
        with_plugins: Iterable[str] | None = None,
        without_plugins: Iterable[str] | None = None,
    ) -> dict[str, tuple[bool, str]]:
        """Compute `(enabled, reason)` per plugin with strict precedence:
        without_plugins > with_plugins > project config > user config > default_enabled.
        """
        user_cfg = _read_config_file(_user_config_path())
        proj_cfg = _read_config_file(_project_config_path(project_dir))

        user_enabled = set(user_cfg["enabled"])
        user_disabled = set(user_cfg["disabled"])
        proj_enabled = set(proj_cfg["enabled"])
        proj_disabled = set(proj_cfg["disabled"])
        with_set = {str(x).strip() for x in (with_plugins or ()) if str(x).strip()}
        without_set = {str(x).strip() for x in (without_plugins or ()) if str(x).strip()}

        states: dict[str, tuple[bool, str]] = {}
        for name, handler in self._handlers.items():
            enabled = bool(handler.spec.default_enabled)
            reason = "default"

            if name in user_enabled:
                enabled = True
                reason = "user-config"
            if name in user_disabled:
                enabled = False
                reason = "user-config"

            if name in proj_enabled:
                enabled = True
                reason = "project-config"
            if name in proj_disabled:
                enabled = False
                reason = "project-config"

            if name in with_set or "all" in with_set or "*" in with_set:
                enabled = True
                reason = "per-call-with"
            if name in without_set or "all" in without_set or "*" in without_set:
                enabled = False
                reason = "per-call-without"

            states[name] = (enabled, reason)
        return states

    def resolve_enabled(
        self,
        project_dir: str | Path | None = None,
        with_plugins: Iterable[str] | None = None,
        without_plugins: Iterable[str] | None = None,
        stage: str | None = None,
    ) -> list[str]:
        """Return deterministically ordered enabled plugin names (optionally filtered by pipeline stage)."""
        eff_dir = self._ensure_project_dir(project_dir)
        states = self._resolve_states(
            project_dir=eff_dir,
            with_plugins=with_plugins,
            without_plugins=without_plugins,
        )
        enabled_names: list[str] = []
        for name in sorted(self._handlers):
            is_enabled, _reason = states[name]
            if not is_enabled:
                continue
            if stage is not None and stage not in self._handlers[name].spec.stages:
                continue
            enabled_names.append(name)
        return enabled_names

    def list_plugins(
        self,
        project_dir: str | Path | None = None,
        with_plugins: Iterable[str] | None = None,
        without_plugins: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """List all registered plugins with effective enablement, source, deps, and stages."""
        eff_dir = self._ensure_project_dir(project_dir)
        states = self._resolve_states(
            project_dir=eff_dir,
            with_plugins=with_plugins,
            without_plugins=without_plugins,
        )
        rows: list[dict[str, Any]] = []
        for name in sorted(self._handlers):
            spec = self._handlers[name].spec
            is_enabled, reason = states[name]
            rows.append(
                {
                    "name": spec.name,
                    "version": spec.version,
                    "title": spec.title,
                    "description": spec.description,
                    "category": spec.category,
                    "enabled": is_enabled,
                    "enabled_reason": reason,
                    "default_enabled": spec.default_enabled,
                    "effective_source": spec.source,
                    "module_path": spec.module_path,
                    "author": spec.author,
                    "optional_deps": list(spec.optional_deps),
                    "stages": list(spec.stages),
                }
            )
        return rows

    def set_enabled(
        self,
        name: str,
        enabled: bool,
        *,
        project_dir: str | Path | None = None,
        scope: str = "project",
    ) -> dict[str, Any]:
        """Persist enable/disable state for a plugin to project or user config JSON."""
        eff_dir = self._ensure_project_dir(project_dir)
        if name not in self._handlers:
            raise ValueError(
                f"Unknown plugin '{name}'. Available plugins: {sorted(self._handlers)}"
            )
        if scope not in {"project", "user"}:
            raise ValueError(f"Unsupported scope '{scope}': expected 'project' or 'user'.")

        if scope == "user":
            cfg_path = _user_config_path()
        else:
            target_dir = eff_dir if eff_dir is not None else Path.cwd().resolve()
            cfg_path = target_dir / DEFAULT_PROJECT_CONFIG_NAME

        cfg = _read_config_file(cfg_path)
        en_list = [x for x in cfg["enabled"] if x != name]
        dis_list = [x for x in cfg["disabled"] if x != name]
        if enabled:
            en_list.append(name)
        else:
            dis_list.append(name)
        cfg["enabled"] = en_list
        cfg["disabled"] = dis_list
        _write_config_file(cfg_path, cfg)

        effective_enabled = name in self.resolve_enabled(
            project_dir=eff_dir if scope == "project" else self.project_dir
        )
        return {
            "ok": True,
            "plugin": name,
            "enabled": bool(enabled),
            "scope": scope,
            "config_path": str(cfg_path.resolve()),
            "effective_enabled": effective_enabled,
        }

    def doctor(self, project_dir: str | Path | None = None) -> dict[str, Any]:
        """Run health checks across all registered plugins, drop-in loaders, and config files."""
        eff_dir = _resolve_project_dir(project_dir) if project_dir is not None else self.project_dir
        self.reload(project_dir=eff_dir)

        user_cfg_path = _user_config_path()
        proj_cfg_path = _project_config_path(eff_dir)
        enabled_names = self.resolve_enabled(project_dir=eff_dir)
        enabled_set = set(enabled_names)

        plugin_reports: list[dict[str, Any]] = []
        for name in sorted(self._handlers):
            handler = self._handlers[name]
            spec = handler.spec
            dep_status = {dep: _check_optional_dep(dep) for dep in spec.optional_deps}
            if handler.doctor is not None:
                try:
                    raw_doc = handler.doctor()
                    doc_info = dict(raw_doc) if isinstance(raw_doc, Mapping) else {"ok": bool(raw_doc), "detail": str(raw_doc)}
                except Exception as exc:
                    doc_info = {
                        "ok": False,
                        "available": False,
                        "detail": f"doctor() raised {type(exc).__name__}: {exc}",
                    }
            else:
                all_deps_ok = all(dep_status.values())
                doc_info = {
                    "ok": all_deps_ok,
                    "available": all_deps_ok,
                    "detail": "Ready" if all_deps_ok else f"Missing optional deps: {[k for k, v in dep_status.items() if not v]}",
                }
            plugin_reports.append(
                {
                    "name": spec.name,
                    "version": spec.version,
                    "category": spec.category,
                    "effective_source": spec.source,
                    "module_path": spec.module_path,
                    "enabled": spec.name in enabled_set,
                    "optional_deps": dep_status,
                    "status": doc_info,
                }
            )

        return {
            "ok": len(self.load_errors) == 0,
            "plugin_count": len(self._handlers),
            "enabled_count": len(enabled_names),
            "enabled_plugins": enabled_names,
            "config_paths": {
                "user": str(user_cfg_path),
                "user_exists": user_cfg_path.is_file(),
                "project": str(proj_cfg_path) if proj_cfg_path is not None else None,
                "project_exists": bool(proj_cfg_path is not None and proj_cfg_path.is_file()),
            },
            "scan_dirs": list(self.scan_dirs),
            "load_errors": list(self.load_errors),
            "plugins": plugin_reports,
        }

    def _merged_plugin_config(self, name: str, project_dir: Path | None) -> dict[str, Any]:
        user_cfg = _read_config_file(_user_config_path())
        proj_cfg = _read_config_file(_project_config_path(project_dir))
        merged: dict[str, Any] = {}
        u_sub = (user_cfg.get("config") or {}).get(name)
        if isinstance(u_sub, Mapping):
            merged.update(u_sub)
        p_sub = (proj_cfg.get("config") or {}).get(name)
        if isinstance(p_sub, Mapping):
            merged.update(p_sub)
        return merged

    def run_plugin(
        self,
        name: str,
        project_path: str | Path,
        *,
        params: dict[str, Any] | None = None,
        stage: str = "audit",
        out_dir: str | Path | None = None,
        force_enable: bool = True,
        project_dir: str | Path | None = None,
    ) -> PluginResult:
        """Execute a single plugin safely, normalizing any output into strict 3-state `PluginResult`."""
        p_path = Path(project_path)
        eff_dir = (
            _resolve_project_dir(project_dir)
            if project_dir is not None
            else (self.project_dir or _resolve_project_dir(p_path))
        )
        if (project_dir is not None and eff_dir != self.project_dir) or (
            self.project_dir is None and eff_dir is not None
        ):
            self.reload(project_dir=eff_dir)

        handler = self._handlers.get(name)
        if handler is None:
            return PluginResult(
                plugin=name,
                version="0.0.0",
                verdict=VERDICT_UNMEASURED,
                exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
                summary=f"Plugin '{name}' is not registered.",
                error=f"Unknown plugin: {name}",
            )

        if not force_enable and name not in self.resolve_enabled(project_dir=eff_dir):
            return PluginResult(
                plugin=handler.spec.name,
                version=handler.spec.version,
                verdict=VERDICT_UNMEASURED,
                exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
                summary=f"Plugin '{name}' is disabled (enable it or pass force_enable=True).",
            )

        ctx = PluginContext(
            project_path=p_path,
            stage=stage,
            params=dict(params or {}),
            out_dir=Path(out_dir) if out_dir is not None else None,
            config=self._merged_plugin_config(handler.spec.name, eff_dir),
        )
        t0 = time.perf_counter()
        try:
            raw = handler.run(ctx)
        except Exception as exc:
            dur_ms = (time.perf_counter() - t0) * 1000.0
            return PluginResult(
                plugin=handler.spec.name,
                version=handler.spec.version,
                verdict=VERDICT_UNMEASURED,
                exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
                summary=f"Plugin '{handler.spec.name}' raised {type(exc).__name__}: {exc}",
                duration_ms=dur_ms,
                error=f"{type(exc).__name__}: {exc}",
            )
        dur_ms = (time.perf_counter() - t0) * 1000.0
        return normalize_result(handler.spec.name, handler.spec.version, raw, dur_ms)

    def run_pipeline(
        self,
        project_path: str | Path,
        *,
        stage: str = "audit",
        with_plugins: Iterable[str] | None = None,
        without_plugins: Iterable[str] | None = None,
        params: dict[str, Any] | None = None,
        out_dir: str | Path | None = None,
        project_dir: str | Path | None = None,
    ) -> dict[str, Any]:
        """Run all effectively enabled plugins matching `stage` and aggregate their 3-state verdict."""
        p_path = Path(project_path)
        eff_dir = (
            _resolve_project_dir(project_dir)
            if project_dir is not None
            else (self.project_dir or _resolve_project_dir(p_path))
        )
        if (project_dir is not None and eff_dir != self.project_dir) or (
            self.project_dir is None and eff_dir is not None
        ):
            self.reload(project_dir=eff_dir)

        with_list = [str(x).strip() for x in (with_plugins or ()) if str(x).strip()]
        without_list = [str(x).strip() for x in (without_plugins or ()) if str(x).strip()]

        active_names = self.resolve_enabled(
            project_dir=eff_dir,
            with_plugins=with_list,
            without_plugins=without_list,
            stage=stage,
        )

        # Surface explicitly requested unknown plugins as UNMEASURED rather than silently ignoring them
        unknown_requested = [
            tok
            for tok in with_list
            if tok not in {"all", "*"} and tok not in self._handlers and tok not in without_list
        ]

        base_params = dict(params or {})
        shared_params = {
            k: v
            for k, v in base_params.items()
            if not (k in self._handlers and isinstance(v, Mapping))
        }

        t_pipe0 = time.perf_counter()
        results: list[PluginResult] = []
        for name in active_names:
            plug_params = dict(shared_params)
            scoped = base_params.get(name)
            if isinstance(scoped, Mapping):
                plug_params.update(scoped)
            plug_out = (Path(out_dir) / name) if out_dir is not None else None
            res = self.run_plugin(
                name,
                p_path,
                params=plug_params,
                stage=stage,
                out_dir=plug_out,
                force_enable=True,
                project_dir=eff_dir,
            )
            results.append(res)

        for unk in unknown_requested:
            results.append(
                PluginResult(
                    plugin=unk,
                    version="0.0.0",
                    verdict=VERDICT_UNMEASURED,
                    exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],
                    summary=f"Requested plugin '{unk}' is not registered.",
                    error=f"Unknown plugin: {unk}",
                )
            )

        total_ms = round((time.perf_counter() - t_pipe0) * 1000.0, 3)
        overall_verdict, overall_exit = aggregate_verdicts(r.verdict for r in results)

        return {
            "schema": "agent-eda-flow/plugin-pipeline/v1",
            "project_path": str(p_path),
            "stage": stage,
            "verdict": overall_verdict,
            "passed": overall_verdict == VERDICT_PASS,
            "exit_code": overall_exit,
            "plugins_executed": [r.plugin for r in results],
            "counts": {
                "total": len(results),
                "pass": sum(1 for r in results if r.verdict == VERDICT_PASS),
                "fail": sum(1 for r in results if r.verdict == "FAIL"),
                "unmeasured": sum(1 for r in results if r.verdict == VERDICT_UNMEASURED),
            },
            "total_duration_ms": total_ms,
            "results": [r.to_dict() for r in results],
        }

    def scaffold_plugin(
        self,
        name: str,
        target_dir: str | Path,
        *,
        title: str | None = None,
        category: str = "custom",
        with_test: bool = True,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        """Generate a ruff-clean, immediately hot-discoverable drop-in plugin module and optional test."""
        slug = validate_plugin_name(name)
        if category not in VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category '{category}'. Expected one of: {sorted(VALID_CATEGORIES)}."
            )

        out_dir = Path(target_dir).expanduser().resolve()
        out_dir.mkdir(parents=True, exist_ok=True)

        plugin_title = title or " ".join(tok.capitalize() for tok in re.split(r"[-_]+", slug) if tok)
        plugin_file = out_dir / f"{slug}.py"
        if plugin_file.exists() and not overwrite:
            raise FileExistsError(f"Plugin file already exists: {plugin_file}")

        plugin_code = (
            f'"""Custom drop-in plugin `{slug}` for agent-eda-flow Wave 8.0 plugin bus."""\n'
            "\n"
            "from __future__ import annotations\n"
            "\n"
            "from typing import Any\n"
            "\n"
            "from agent_eda_flow.plugins.spec import (\n"
            "    VERDICT_EXIT_CODES,\n"
            "    VERDICT_PASS,\n"
            "    VERDICT_UNMEASURED,\n"
            "    PluginContext,\n"
            "    PluginHandler,\n"
            "    PluginResult,\n"
            "    PluginSpec,\n"
            ")\n"
            "\n"
            "PLUGIN_SPEC = PluginSpec(\n"
            f'    name="{slug}",\n'
            '    version="0.1.0",\n'
            f'    title="{plugin_title}",\n'
            f'    description="Custom drop-in EDA check `{slug}`.",\n'
            f'    category="{category}",\n'
            "    default_enabled=True,\n"
            '    stages=("audit",),\n'
            '    author="custom",\n'
            ")\n"
            "\n"
            "\n"
            "def run(ctx: PluginContext) -> PluginResult:\n"
            '    """Execute custom plugin check against `ctx.project_path`."""\n'
            "    if not ctx.project_path.exists():\n"
            "        return PluginResult(\n"
            "            plugin=PLUGIN_SPEC.name,\n"
            "            version=PLUGIN_SPEC.version,\n"
            "            verdict=VERDICT_UNMEASURED,\n"
            "            exit_code=VERDICT_EXIT_CODES[VERDICT_UNMEASURED],\n"
            '            summary=f"Target path not found: {ctx.project_path}",\n'
            '            error=f"Missing path: {ctx.project_path}",\n'
            "        )\n"
            "\n"
            "    return PluginResult(\n"
            "        plugin=PLUGIN_SPEC.name,\n"
            "        version=PLUGIN_SPEC.version,\n"
            "        verdict=VERDICT_PASS,\n"
            "        exit_code=VERDICT_EXIT_CODES[VERDICT_PASS],\n"
            '        summary=f"{PLUGIN_SPEC.title}: verified {ctx.project_path.name} (stage={ctx.stage}).",\n'
            "        metrics={\n"
            '            "project_name": ctx.project_path.name,\n'
            '            "stage": ctx.stage,\n'
            "        },\n"
            "    )\n"
            "\n"
            "\n"
            "def doctor() -> dict[str, Any]:\n"
            '    """Report plugin readiness."""\n'
            "    return {\n"
            '        "ok": True,\n'
            '        "available": True,\n'
            f'        "detail": "Custom plugin \'{slug}\' is ready.",\n'
            "    }\n"
            "\n"
            "\n"
            "def register() -> PluginHandler:\n"
            '    """Register plugin with the Wave 8.0 hot-pluggable module bus."""\n'
            "    return PluginHandler(spec=PLUGIN_SPEC, run=run, doctor=doctor)\n"
        )
        plugin_file.write_text(plugin_code, encoding="utf-8")

        test_file: Path | None = None
        if with_test:
            safe_slug = _sanitize_mod_token(slug)
            test_file = out_dir / f"test_plugin_{safe_slug}.py"
            if test_file.exists() and not overwrite:
                raise FileExistsError(f"Plugin test file already exists: {test_file}")
            test_code = (
                f'"""Smoke test for scaffolded drop-in plugin `{slug}`."""\n'
                "\n"
                "from __future__ import annotations\n"
                "\n"
                "from pathlib import Path\n"
                "\n"
                "from agent_eda_flow.plugins.registry import PluginRegistry\n"
                "\n"
                "\n"
                f"def test_{safe_slug}_hot_discovery_and_run(tmp_path: Path) -> None:\n"
                "    plugin_dir = Path(__file__).resolve().parent\n"
                "    registry = PluginRegistry(extra_dirs=[plugin_dir])\n"
                f'    assert registry.get("{slug}") is not None\n'
                f'    result = registry.run_plugin("{slug}", tmp_path)\n'
                '    assert result.verdict == "PASS"\n'
                "    assert result.exit_code == 0\n"
            )
            test_file.write_text(test_code, encoding="utf-8")

        return {
            "ok": True,
            "plugin": slug,
            "title": plugin_title,
            "category": category,
            "plugin_file": str(plugin_file),
            "test_file": str(test_file) if test_file is not None else None,
            "target_dir": str(out_dir),
        }


def get_registry(
    project_dir: str | Path | None = None,
    extra_dirs: Sequence[str | Path] | None = None,
) -> PluginRegistry:
    """Create and return a freshly loaded `PluginRegistry` instance."""
    return PluginRegistry(project_dir=project_dir, extra_dirs=extra_dirs)
