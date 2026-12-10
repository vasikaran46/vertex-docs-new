#!/usr/bin/env bash
# Starts the local IndicTrans2 service (used by scripts/start.ps1 and start-indictrans.bat).
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${VERTEX_AI_HOME:-$HOME/vertex-ai}/indic-env/bin/python"
if [ ! -x "$PY" ]; then
  echo "IndicTrans2 is not installed in this WSL distribution."
  echo "Run from Windows:  powershell -ExecutionPolicy Bypass -File scripts\\setup.ps1 -WithIndicTrans2"
  read -r -p "Press Enter to close" _
  exit 1
fi
"$PY" "$HERE/indictrans2_server.py"
echo
read -r -p "IndicTrans2 stopped. Press Enter to close" _
