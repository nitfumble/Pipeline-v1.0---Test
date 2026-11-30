#!/usr/bin/env bash
# Shared venv + dependency bootstrap. Runs INSIDE WSL. Used by both start.sh
# (daily dev launch) and the Windows installer (first-time provisioning) so
# there's one copy of this logic instead of two that can drift apart.
#
# Idempotent: safe to re-run; only does work on first run / when something's
# missing / when a STACKS update changed which packages are needed. Progress
# goes to stderr so it's visible live even when the caller captures stdout
# (pip's own output is redirected there too); the ONLY thing written to stdout is
# the final web venv path, so callers can do
# `VENV_DIR="$(bash installer/bootstrap_env.sh)"`.
set -e
cd "$(dirname "$0")/.."

# Windows drives mounted into WSL (/mnt/e, /mnt/c, ...) use a filesystem
# (DrvFs) that can't create symlinks -- and `python3 -m venv` needs to create
# one (lib64 -> lib), so a venv living on E:\ etc. fails with "Operation not
# permitted" even though the venv module itself is fine. Fix: keep the venv
# in WSL's native filesystem (under $HOME, real ext4, no such restriction)
# instead of next to the project. Keyed by this project's own path so
# multiple installs (e.g. a "- Test" copy) each get their own venv.
PROJECT_DIR="$(pwd)"
VENV_KEY=$(echo -n "$PROJECT_DIR" | md5sum | cut -c1-10)
VENV_DIR="$HOME/.local/share/stacks-venvs/$VENV_KEY"
PIPELINE_VENV="$HOME/.local/share/stacks-venvs/pipeline"

# constraints.txt pins the package versions STACKS was tested with, so a fresh install
# a year from now doesn't resolve to whatever is newest that day (numpy 2 vs an
# essentia built for numpy 1, ...). Only constrains; never adds packages.
PIP_CONSTRAINTS=()
if [ -f constraints.txt ]; then PIP_CONSTRAINTS=(-c constraints.txt); fi

# `pip install` with its output on stderr (stdout is reserved for the venv path) and
# no progress bars (they'd turn the installer's live status line into noise).
pip_install() { "$1/bin/pip" install --progress-bar off "${@:2}" 1>&2; }

# Each venv remembers a hash of the requirements it was built from. After a STACKS
# update that changes requirements*.txt or constraints.txt the hash no longer
# matches and the packages are brought up to date -- a plain "does it import?" check
# would never notice.
dep_hash() { cat "$1" constraints.txt 2>/dev/null | sha256sum | cut -c1-16; }
WEB_HASH="$(dep_hash requirements.txt)"
PIPE_HASH="$(dep_hash requirements-pipeline.txt)"
STAMP_NAME=".stacks-deps"

# ── Web server environment ─────────────────────────────────────────────────
if [ ! -d "$VENV_DIR" ]; then
    echo "First run: creating server Python environment ..." >&2
    mkdir -p "$(dirname "$VENV_DIR")"
    if ! python3.11 -m venv "$VENV_DIR"; then
        echo >&2
        echo "Couldn't create the venv. On Ubuntu/WSL this usually means the" >&2
        echo "venv module isn't installed -- fix with:" >&2
        echo "    sudo apt update && sudo apt install -y python3.11 python3.11-venv" >&2
        exit 1
    fi
fi

if ! "$VENV_DIR/bin/python" -c "import fastapi, uvicorn, pydantic, numpy" 2>/dev/null \
   || [ "$(cat "$VENV_DIR/$STAMP_NAME" 2>/dev/null)" != "$WEB_HASH" ]; then
    if "$VENV_DIR/bin/python" -c "import fastapi, uvicorn, pydantic, numpy" 2>/dev/null \
       && [ ! -f "$VENV_DIR/$STAMP_NAME" ]; then
        :   # built before stamps existed and complete: just adopt it (below)
    else
        echo "Installing server dependencies ..." >&2
        pip_install "$VENV_DIR" --upgrade pip
        pip_install "$VENV_DIR" -r requirements.txt "${PIP_CONSTRAINTS[@]}"
    fi
    echo "$WEB_HASH" > "$VENV_DIR/$STAMP_NAME"
fi

# ── Pipeline environment ───────────────────────────────────────────────────
if [ ! -d "$PIPELINE_VENV" ]; then
    echo "" >&2
    echo "Creating pipeline Python environment (numpy, essentia, umap - takes a few minutes) ..." >&2
    mkdir -p "$(dirname "$PIPELINE_VENV")"
    if ! python3.11 -m venv "$PIPELINE_VENV"; then
        echo "  Warning: couldn't create pipeline venv - pipelines will fall back to system Python." >&2
        rm -rf "$PIPELINE_VENV"
    fi
fi

# A failed install is remembered ("failed:<hash>") so an offline launch of STACKS
# doesn't spend minutes retrying pip every time; the installer sets
# STACKS_FORCE_DEPS=1 to retry anyway.
PIPE_STAMP="$(cat "$PIPELINE_VENV/$STAMP_NAME" 2>/dev/null || true)"
if [ -x "$PIPELINE_VENV/bin/pip" ] && [ "$PIPE_STAMP" != "$PIPE_HASH" ] \
   && { [ "$PIPE_STAMP" != "failed:$PIPE_HASH" ] || [ "${STACKS_FORCE_DEPS:-0}" = "1" ]; }; then
    if [ -z "$PIPE_STAMP" ] && "$PIPELINE_VENV/bin/python" check_env.py --pipeline >/dev/null 2>&1; then
        echo "$PIPE_HASH" > "$PIPELINE_VENV/$STAMP_NAME"      # pre-stamp install that is complete: adopt it
    else
        echo "Installing pipeline packages (takes a few minutes the first time) ..." >&2
        pip_install "$PIPELINE_VENV" --upgrade pip || true
        if pip_install "$PIPELINE_VENV" -r requirements-pipeline.txt "${PIP_CONSTRAINTS[@]}"; then
            echo "$PIPE_HASH" > "$PIPELINE_VENV/$STAMP_NAME"
            echo "  Pipeline environment ready: $PIPELINE_VENV" >&2
        else
            echo "failed:$PIPE_HASH" > "$PIPELINE_VENV/$STAMP_NAME"
            echo "  Warning: some pipeline packages failed to install (no internet connection?)." >&2
            echo "  Retry manually: source $PIPELINE_VENV/bin/activate && pip install -r requirements-pipeline.txt" >&2
        fi
    fi
    echo "" >&2
fi

echo "$VENV_DIR"
