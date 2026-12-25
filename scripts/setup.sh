#!/usr/bin/env bash
# AgentEDA-Flow one-click environment setup, diagnostics & MCP auto-installer (macOS / Linux)
set -euo pipefail

CLIENT="all"
START_STUDIO=0
SKIP_INSTALL=0
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --client)
      CLIENT="${2:-all}"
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
Usage: bash scripts/setup.sh [--client all|antigravity|cursor|claude|codex|workbuddy|none] [--skip-install] [--dry-run] [--start-studio]
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
EEXT_PATH="${REPO_ROOT}/extension/dist/agent-eda-flow-companion-4.0.0.eext"

echo "=== AgentEDA-Flow One-Click Setup ==="
echo "RepoRoot : ${REPO_ROOT}"
echo "Client   : ${CLIENT}"
echo "DryRun   : ${DRY_RUN}"

if ! command -v uv >/dev/null 2>&1; then
  echo "[MISSING] 'uv' not found in PATH." >&2
  echo "Install uv with: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi
echo "[OK] uv   : $(command -v uv)"

if command -v node >/dev/null 2>&1; then
  echo "[OK] node : $(command -v node) ($(node -v))"
else
  echo "[WARN] node not found (optional, needed for easyeda-eprj3 gates & extension checks)."
fi

cd "${REPO_ROOT}"

if [[ "${SKIP_INSTALL}" -eq 0 && "${DRY_RUN}" -eq 0 ]]; then
  echo
  echo "[1/3] Installing Python environment (uv sync --extra dev)..."
  uv sync --extra dev
else
  echo
  echo "[1/3] Skipping uv sync (--skip-install or --dry-run)."
fi

echo
echo "[2/3] Detecting local EDA toolchain (uv run agent-eda detect)..."
if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "[DRY-RUN] Would run: uv run agent-eda detect"
else
  uv run agent-eda detect || echo "[WARN] agent-eda detect returned non-zero status."
fi

if [[ "${CLIENT}" != "none" ]]; then
  echo
  echo "[3/3] Configuring MCP client (${CLIENT})..."
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    uv run agent-eda mcp-install --client "${CLIENT}" --dry-run
  else
    uv run agent-eda mcp-install --client "${CLIENT}"
  fi
else
  echo
  echo "[3/3] Skipping MCP client setup (--client none)."
fi

echo
echo "=== EasyEDA Pro Companion Extension (.eext) ==="
if [[ -f "${EEXT_PATH}" ]]; then
  echo "[OK] Ready to import: ${EEXT_PATH}"
else
  echo "[INFO] Build anytime with: uv run python scripts/build_extension.py"
fi

if [[ "${START_STUDIO}" -eq 1 ]]; then
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo
    echo "[DRY-RUN] Would start local Studio: uv run agent-eda studio"
  else
    echo
    echo "Starting AgentEDA-Flow Studio..."
    uv run agent-eda studio
  fi
fi
