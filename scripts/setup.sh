#!/usr/bin/env bash
# AgentEDA-Flow v4.0.0 one-line environment setup, diagnostics & 47-tool MCP auto-installer (macOS / Linux)
# Supports both local execution (`bash scripts/setup.sh`) and remote bootstrap (`curl -fsSL ... | bash`).
set -euo pipefail

REPO_URL="https://github.com/linxi27667/agent-eda-flow.git"
RELEASE_EEXT_URL="https://github.com/linxi27667/agent-eda-flow/releases/download/v4.0.0/agent-eda-flow-companion-4.0.0.eext"

CLIENT="all"
INSTALL_DIR=""
START_STUDIO=0
SKIP_INSTALL=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client)
      CLIENT="${2:-all}"
      shift 2
      ;;
    --dir)
      INSTALL_DIR="${2:-}"
      shift 2
      ;;
    --start-studio)
      START_STUDIO=1
      shift
      ;;
    --skip-install)
      SKIP_INSTALL=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
Usage: bash scripts/setup.sh [--client all|antigravity|cursor|claude|codex|workbuddy|none] [--dir PATH] [--skip-install] [--dry-run] [--start-studio]
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

resolve_repo_root() {
  local script_src="${BASH_SOURCE[0]:-}"
  if [[ -n "${script_src}" && -f "${script_src}" ]]; then
    local candidate
    candidate="$(cd "$(dirname "${script_src}")/.." && pwd)"
    if [[ -f "${candidate}/pyproject.toml" ]]; then
      echo "${candidate}"
      return 0
    fi
  fi
  if [[ -f "./pyproject.toml" ]] && grep -q 'name = "agent-eda-flow"' "./pyproject.toml"; then
    pwd
    return 0
  fi
  local target="${INSTALL_DIR:-$(pwd)/agent-eda-flow}"
  if [[ -f "${target}/pyproject.toml" ]]; then
    (cd "${target}" && pwd)
    return 0
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[DRY-RUN] Would clone ${REPO_URL} into ${target}" >&2
    echo "${target}"
    return 0
  fi
  if ! command -v git >/dev/null 2>&1; then
    echo "[ERROR] git is required to clone ${REPO_URL}." >&2
    exit 1
  fi
  echo "[BOOTSTRAP] Cloning ${REPO_URL} -> ${target} ..." >&2
  git clone --depth 1 "${REPO_URL}" "${target}" >&2
  (cd "${target}" && pwd)
}

REPO_ROOT="$(resolve_repo_root)"
EEXT_PATH="${REPO_ROOT}/extension/dist/agent-eda-flow-companion-4.0.0.eext"

echo "=== AgentEDA-Flow v4.0.0 One-Click Setup (47 MCP Tools) ==="
echo "RepoRoot : ${REPO_ROOT}"
echo "Client   : ${CLIENT}"
echo "DryRun   : ${DRY_RUN}"

USE_UV=0
PYTHON_BIN=""
if command -v uv >/dev/null 2>&1; then
  USE_UV=1
  echo "[OK] uv     : $(command -v uv)"
else
  for py in python3 python; do
    if command -v "${py}" >/dev/null 2>&1; then
      if "${py}" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        PYTHON_BIN="$(command -v "${py}")"
        break
      fi
    fi
  done
  if [[ -z "${PYTHON_BIN}" ]]; then
    echo "[MISSING] Neither 'uv' nor Python >= 3.11 was found in PATH." >&2
    echo "Recommended: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
    exit 1
  fi
  echo "[OK] python : ${PYTHON_BIN} [pip fallback mode]"
fi

if command -v node >/dev/null 2>&1; then
  echo "[OK] node   : $(command -v node) ($(node -v))"
else
  echo "[WARN] node not found (optional; needed for vendored easyeda-eprj3 gates & extension checks)."
fi

run_agent_eda() {
  if [[ "${USE_UV}" -eq 1 ]]; then
    uv run agent-eda "$@"
  elif [[ -x "${REPO_ROOT}/.venv/bin/agent-eda" ]]; then
    "${REPO_ROOT}/.venv/bin/agent-eda" "$@"
  else
    PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}" "${PYTHON_BIN}" -m agent_eda_flow.cli "$@"
  fi
}

cd "${REPO_ROOT}"

if [[ "${SKIP_INSTALL}" -eq 0 && "${DRY_RUN}" -eq 0 ]]; then
  echo
  if [[ "${USE_UV}" -eq 1 ]]; then
    echo "[1/3] Installing Python environment (uv sync --extra dev)..."
    uv sync --extra dev
  else
    echo "[1/3] Installing Python environment via pip fallback (.venv + pip install -e '.[dev]')..."
    if [[ ! -d "${REPO_ROOT}/.venv" ]]; then
      "${PYTHON_BIN}" -m venv "${REPO_ROOT}/.venv"
    fi
    "${REPO_ROOT}/.venv/bin/python" -m pip install --upgrade pip
    "${REPO_ROOT}/.venv/bin/python" -m pip install -e ".[dev]"
  fi
else
  echo
  echo "[1/3] Skipping dependency install (--skip-install or --dry-run)."
fi

echo
echo "[2/3] Detecting local EDA toolchain (agent-eda detect)..."
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[DRY-RUN] Would run: agent-eda detect"
else
  run_agent_eda detect || echo "[WARN] agent-eda detect returned non-zero status."
fi

if [[ "${CLIENT}" != "none" ]]; then
  echo
  echo "[3/3] Configuring 47-tool MCP client (${CLIENT})..."
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "[DRY-RUN] Running: agent-eda mcp-install --client ${CLIENT} --dry-run"
    run_agent_eda mcp-install --client "${CLIENT}" --dry-run
  else
    run_agent_eda mcp-install --client "${CLIENT}"
  fi
else
  echo
  echo "[3/3] Skipping MCP client setup (--client none)."
fi

echo
echo "=== EasyEDA Pro Companion Extension (.eext v4.0.0) ==="
echo "Direct Release URL : ${RELEASE_EEXT_URL}"
if [[ -f "${EEXT_PATH}" ]]; then
  echo "[OK] Local build   : ${EEXT_PATH}"
else
  echo "[INFO] Build local : uv run python scripts/build_extension.py"
fi
echo "Import in EasyEDA Pro: 高级(A) -> 扩展管理器(E) -> 导入 -> select .eext"
echo "Add AI Skill (optional): npx skills add linxi27667/agent-eda-flow"

if [[ "${START_STUDIO}" -eq 1 ]]; then
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo
    echo "[DRY-RUN] Would start local Studio: agent-eda studio"
  else
    echo
    echo "Starting AgentEDA-Flow Studio..."
    run_agent_eda studio
  fi
fi
