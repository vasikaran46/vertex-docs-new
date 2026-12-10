#!/usr/bin/env bash
# One-time setup of the local IndicTrans2 translation service (Linux / WSL).
# Creates ~/vertex-ai/indic-env and downloads the en->Indic checkpoint to
# ~/vertex-ai/models/indictrans2-en-indic. Skips anything that already exists,
# so an existing install is never re-downloaded or overwritten.
set -euo pipefail

ROOT="${VERTEX_AI_HOME:-$HOME/vertex-ai}"
ENV_DIR="$ROOT/indic-env"
MODEL_DIR="${INDICTRANS2_EN_INDIC_DIR:-$ROOT/models/indictrans2-en-indic}"
REPO_ID="${INDICTRANS2_EN_INDIC_REPO:-ai4bharat/indictrans2-en-indic-dist-200M}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

mkdir -p "$ROOT/models"

if [ ! -x "$ENV_DIR/bin/python" ]; then
  echo "==> Creating Python environment at $ENV_DIR"
  if ! python3 -m venv "$ENV_DIR" 2>/dev/null; then
    echo "python3-venv is missing. Install it with:  sudo apt update && sudo apt install -y python3-venv python3-pip"
    exit 1
  fi
fi

echo "==> Installing IndicTrans2 service packages (CPU build of torch)"
"$ENV_DIR/bin/pip" install --upgrade pip >/dev/null
"$ENV_DIR/bin/pip" install --index-url https://download.pytorch.org/whl/cpu torch
"$ENV_DIR/bin/pip" install -r "$HERE/requirements-indictrans2.txt"

if [ -f "$MODEL_DIR/config.json" ]; then
  echo "==> Model already present at $MODEL_DIR (not downloading again)"
else
  echo "==> Downloading $REPO_ID to $MODEL_DIR (about 1 GB, one time only)"
  "$ENV_DIR/bin/python" - "$REPO_ID" "$MODEL_DIR" <<'PY'
import sys
from huggingface_hub import snapshot_download
snapshot_download(repo_id=sys.argv[1], local_dir=sys.argv[2])
PY
fi

echo "==> Done. Start the service with start-indictrans.bat (Windows) or:"
echo "    $ENV_DIR/bin/python $HERE/indictrans2_server.py"
