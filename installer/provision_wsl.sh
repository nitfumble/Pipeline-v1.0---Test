#!/usr/bin/env bash
# System-level provisioning inside WSL. Must run as root (the installer calls it
# with `wsl -u root`). Installs the packages the pipeline needs:
#   python3.11 + venv   - the Python the project targets (essentia has no wheels
#                         for newer interpreters)
#   libchromaprint-tools - fpcalc, used for content fingerprinting
#   ffmpeg               - yt-dlp's mp3 conversion and the waveform renderer
#   nodejs (best effort) - JavaScript runtime yt-dlp uses for YouTube
# Idempotent: does nothing when everything is already there, so re-running the
# installer for an update is instant.
#
# Package servers fail now and then (the deadsnakes archive answered "503
# Service Unavailable" for a few minutes during testing), so every apt call is
# retried with a growing pause. The audio tools come from Ubuntu's own
# servers and are installed BEFORE anything touches the deadsnakes archive, so
# an outage there can't take ffmpeg down with it.
#
# On failure the LAST line printed starts with "STACKS: " -- a sentence meant
# for the person running the installer (Setup-Prerequisites.ps1 shows it).
# Exit codes: 2 no apt, 10 package download failed, 11 python3.11, 12 ffmpeg/fpcalc.
set -u
export DEBIAN_FRONTEND=noninteractive

say() { echo "$*" >&2; }                                  # progress lines (shown live by the installer)
die() { local code=$1; shift; echo "STACKS: $*" >&2; exit "$code"; }

have_python311() { command -v python3.11 >/dev/null 2>&1 && python3.11 -c "import venv, ensurepip" >/dev/null 2>&1; }
have_audio()     { command -v fpcalc >/dev/null 2>&1 && command -v ffmpeg >/dev/null 2>&1; }
py311_candidate() { apt-cache policy python3.11 2>/dev/null | awk '/Candidate:/ {print $2}' | grep -qv '(none)'; }

if ! command -v apt-get >/dev/null 2>&1; then
    say "Install one with:  wsl --install -d Ubuntu   and make it the default:  wsl --set-default Ubuntu"
    die 2 "This WSL distribution has no apt-get. STACKS needs an Ubuntu or Debian distribution."
fi

APT_OPTS=(-o Acquire::Retries=5 -o DPkg::Lock::Timeout=120 -o Dpkg::Use-Pty=0)

# apt_retry <what it is for> <apt-get arguments...>
apt_retry() {
    local what=$1; shift
    local attempt delay
    for attempt in 1 2 3 4; do
        if apt-get "${APT_OPTS[@]}" "$@"; then return 0; fi
        [ "$attempt" -lt 4 ] || break
        delay=$((attempt * attempt * 5))                   # 5 s, 20 s, 45 s
        say "Download problem while getting $what - trying again in ${delay} s (attempt $((attempt + 1)) of 4) ..."
        sleep "$delay"
        apt-get "${APT_OPTS[@]}" update >/dev/null 2>&1 || true
    done
    return 1
}

if have_python311 && have_audio; then
    say "Python 3.11 and the audio tools are already installed - nothing to do."
    command -v node >/dev/null 2>&1 || apt-get "${APT_OPTS[@]}" install -y nodejs >/dev/null 2>&1 || true
    python3.11 --version
    exit 0
fi

say "Updating the package lists ..."
apt_retry "the package lists" update || say "Couldn't refresh every package list - carrying on with what is cached."

# ── 1. audio tools (Ubuntu's own servers) ────────────────────────────────────
if ! have_audio; then
    say "Installing ffmpeg and fpcalc ..."
    apt_retry "ffmpeg and fpcalc" install -y --fix-missing ffmpeg libchromaprint-tools || \
        die 10 "Couldn't download ffmpeg / fpcalc from the Ubuntu package servers. This is usually temporary - check your internet connection and run the installer again."
    have_audio || die 12 "ffmpeg or fpcalc is still missing after installing. Run the installer again; if it keeps failing, send the setup log."
fi

# ── 2. Python 3.11 ───────────────────────────────────────────────────────────
if ! have_python311; then
    if py311_candidate; then
        say "Installing Python 3.11 ..."
        apt_retry "Python 3.11" install -y --fix-missing python3.11 python3.11-venv || true
    fi
fi
if ! have_python311; then
    # Some Ubuntu releases (24.04 defaults to 3.12, 26.04 to 3.14) don't carry
    # python3.11 -- the deadsnakes archive backports it.
    say "Python 3.11 is not in this Ubuntu's own package lists - adding the deadsnakes archive ..."
    apt_retry "the tools to add the archive" install -y software-properties-common || \
        die 10 "Couldn't download the package tools needed to add the Python archive. This is usually temporary - check your internet connection and run the installer again."
    added=0
    for attempt in 1 2 3; do
        if add-apt-repository -y ppa:deadsnakes/ppa; then added=1; break; fi
        say "Couldn't reach launchpad.net (attempt $attempt of 3) - waiting a moment ..."
        sleep $((attempt * 10))
    done
    [ "$added" = 1 ] || die 10 "Couldn't reach launchpad.net to add the Python 3.11 archive. This is usually temporary - check your internet connection and run the installer again."
    apt_retry "the package lists" update || true
    apt_retry "Python 3.11" install -y --fix-missing python3.11 python3.11-venv || \
        die 11 "Couldn't download Python 3.11 from the deadsnakes archive (launchpad.net). It is sometimes unavailable for a few minutes - run the installer again in a little while."
fi
have_python311 || die 11 "Python 3.11 is installed but its venv module doesn't work. Run the installer again; if it keeps failing, send the setup log."

python3.11 --version
command -v fpcalc >/dev/null || die 12 "fpcalc is missing after the install."
command -v ffmpeg >/dev/null || die 12 "ffmpeg is missing after the install."

# yt-dlp needs a JavaScript runtime (node >= 20 or deno) to solve YouTube's
# signature challenge. Best effort only: older Ubuntu releases ship an older
# node, which still installs fine but may not satisfy yt-dlp.
apt-get "${APT_OPTS[@]}" install -y nodejs || say "nodejs not installed - yt-dlp may fail on some videos"
command -v node >/dev/null && node --version || true
