"""Wave 8.0 Hot-Pluggable Module Bus for `agent-eda-flow`."""

from __future__ import annotations

from .builtin_adapters import get_builtin_plugins
from .registry import (
    DEFAULT_PROJECT_CONFIG_NAME,
    ENTRYPOINT_GROUP,
    ENV_PLUGIN_CONFIG,
    ENV_PLUGIN_DIRS,
    PluginRegistry,
    get_registry,
)
from .spec import (
    PLUGIN_NAME_RE,
    VALID_CATEGORIES,
    VALID_SOURCES,
    VALID_STAGES,
    VALID_VERDICTS,
    VERDICT_EXIT_CODES,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_UNMEASURED,
    PluginContext,
    PluginHandler,
    PluginResult,
    PluginSpec,
    PluginVerdict,
    aggregate_verdicts,
    normalize_result,
    validate_plugin_name,
)

__all__ = [
    "DEFAULT_PROJECT_CONFIG_NAME",
    "ENTRYPOINT_GROUP",
    "ENV_PLUGIN_CONFIG",
    "ENV_PLUGIN_DIRS",
    "PLUGIN_NAME_RE",
    "PluginContext",
    "PluginHandler",
    "PluginRegistry",
    "PluginResult",
    "PluginSpec",
    "PluginVerdict",
    "VALID_CATEGORIES",
    "VALID_SOURCES",
    "VALID_STAGES",
    "VALID_VERDICTS",
    "VERDICT_EXIT_CODES",
    "VERDICT_FAIL",
    "VERDICT_PASS",
    "VERDICT_UNMEASURED",
    "aggregate_verdicts",
    "get_builtin_plugins",
    "get_registry",
    "normalize_result",
    "validate_plugin_name",
]
