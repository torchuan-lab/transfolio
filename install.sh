#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
VENV_DIR="${SCRIPT_DIR}/.venv"
VENV_PY="${VENV_DIR}/bin/python"

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
  echo "Error: python3 (>= 3.11) is required." >&2
  exit 1
fi

IS_UNINSTALL=0
for arg in "$@"; do
  if [ "${arg}" = "--uninstall" ]; then
    IS_UNINSTALL=1
    break
  fi
done

# Bootstrap an isolated project-local .venv with managed Python dependencies (pypdf, trafilatura, yt-dlp)
# so TransFolio never relies on pre-installed host tools (Homebrew/Node/Poppler).
if [ "${IS_UNINSTALL}" -eq 0 ] && [ "${KW_NO_VENV:-0}" != "1" ]; then
  if [ ! -x "${VENV_PY}" ]; then
    echo "Creating isolated project virtual environment at ${VENV_DIR} ..." >&2
    "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  fi
  if ! "${VENV_PY}" -c "import pypdf, trafilatura, yt_dlp" >/dev/null 2>&1; then
    echo "Installing managed capture dependencies (pypdf, trafilatura, yt-dlp) into ${VENV_DIR} ..." >&2
    "${VENV_PY}" -m pip install --disable-pip-version-check -q -e "${SCRIPT_DIR}"
  fi
  export PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"
  exec "${VENV_PY}" -m knowledge_wiki setup "$@"
fi

export PYTHONPATH="${SCRIPT_DIR}/src${PYTHONPATH:+:${PYTHONPATH}}"
if [ -x "${VENV_PY}" ]; then
  exec "${VENV_PY}" -m knowledge_wiki setup "$@"
fi
exec "${PYTHON_BIN}" -m knowledge_wiki setup "$@"
