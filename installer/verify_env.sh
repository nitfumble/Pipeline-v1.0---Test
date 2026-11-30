#!/usr/bin/env bash
# Post-install check, run INSIDE WSL as the same user that will launch STACKS
# (start_stacks.bat). Verifies each venv with its own interpreter -- the web
# venv only carries fastapi/uvicorn/pydantic/numpy, the pipeline venv carries
# the heavy ML stack, so `check_env.py --all` under one interpreter can never
# pass. Prints to stdout/stderr; non-zero exit = something is missing.
set -e
cd "$(dirname "$0")/.."

VENV_DIR="$(bash installer/bootstrap_env.sh)"
PIPELINE_VENV="$HOME/.local/share/stacks-venvs/pipeline"

"$VENV_DIR/bin/python" check_env.py --web
"$PIPELINE_VENV/bin/python" check_env.py --pipeline
