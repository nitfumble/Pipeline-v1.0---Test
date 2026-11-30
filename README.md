# STACKS

A DJ music library management pipeline: downloads/imports tracks, embeds and
clusters them (Essentia/TensorFlow audio ML), tags and syncs playlists to
Rekordbox, with a small web UI (`app.py`) for browsing and configuring your
library.

## Installing

### Before you start

`STACKS-Setup-<version>.exe` is a single file. You can copy it to another PC or share it
as-is: it carries all of STACKS, and fetches the large parts during installation. The PC
it runs on needs:

- **An internet connection for the whole install.** It downloads WSL, Python and its
  packages, plus the ML models and slskd (about 425 MB, from this project's public
  `v1.0-assets` release, each checked against a pinned SHA256).
- **Administrator rights.** Windows asks for permission (UAC) when the installer starts.
- **Hardware virtualization switched on** (Intel VT-x / AMD-V in the BIOS/UEFI; it is
  on by default on most PCs). WSL 2 doesn't run without it.
- **The installer left where it is until setup has finished.** If WSL has to be switched
  on, Windows restarts once, and after you sign in setup continues by running the same
  `.exe` again *from the place you started it*. Don't delete or move it (for example out
  of your Downloads folder) before the installer's last page ("Completing the STACKS
  Setup Wizard").

### Steps

1. Download `STACKS-Setup-<version>.exe` (from the project's Releases page) and run it.
   Windows SmartScreen may say *"Windows protected your PC"* because the installer
   is not code-signed: click **More info -> Run anyway**. (The release notes list the
   file's SHA256 if you want to check the download.) Accept the UAC prompt.
2. The installer checks for WSL and Python 3.11, installs whatever's
   missing, and sets up the project's Python environments automatically.
   - **If WSL isn't installed yet**, Windows needs one restart to finish
     enabling it. The installer tells you when this is about to happen —
     let it restart, log back in, and it picks up automatically where it
     left off. You don't need to re-run anything by hand.
   - First-time setup (installing Python packages, ML libraries, etc.) can
     take several minutes — this is normal, it only happens once.
   - The progress window shows what is running right now (a download with its
     size, a package being installed, ...) under the bar.
3. When setup finishes, STACKS opens in your browser and walks you through
   first-run configuration:
   - **Music library folder** — one folder where STACKS keeps everything it manages:
     downloaded tracks (in an `audio` subfolder), the library database, playlists and
     logs. It suggests your Windows Music folder (`C:\Users\<you>\Music`); pick any
     folder on any drive, but not `C:\Program Files` (the program itself lives there).
   - **Spotify and Soulseek accounts** — required, STACKS can't download without them.
     The form explains where to get each one.
   - **Rekordbox** — optional; switch it on if you want tags and playlists synced.

No existing files, accounts, or credentials are bundled in the installer —
you point it at your own music library during that first-run setup.

### Updating

When a newer release exists, STACKS shows an **Update available** badge at the top of its
window (it asks github.com once every few hours; switch that off under Settings → Updates,
or use *Check for updates now* there). Click the badge to see what's new, then
**Download & install**: STACKS downloads the new installer, checks it against the
release's SHA256 checksum, and starts it (Windows asks for permission). STACKS then closes
itself and slskd so the installer can replace their files; tick *Launch STACKS now* on the
installer's last page to open the new version. Nothing is installed without that click,
and updating is refused while a pipeline stage is running.

You can also update by hand: download the newer `STACKS-Setup-<version>.exe` and run it
over your existing install (close STACKS first).

**What an update keeps:**

- your settings and accounts: `config.json` and `secrets.json` in the STACKS folder, and
  the `backups/` of earlier settings. When a new version changes the settings format,
  STACKS upgrades `config.json` itself on first start and keeps the old file as
  `backups/pre-migration_v<N>_<date>.json`;
- your whole music library folder: tracks, database, ledger, playlists, logs and the
  Soulseek download folder;
- the downloaded ML models and slskd (fetched again only if the new version needs
  different ones), WSL and the Python environments (only changed packages are installed);
- what the browser remembers (key format, table columns, a dismissed update badge).

Installing an *older* version over a newer one is possible but asks first. If the newer
version had already upgraded `config.json`, the older one says so and leaves the file
untouched.

What the installer changes outside its own folder: it installs WSL (if
missing) plus `python3.11`, `ffmpeg`, `fpcalc` and `nodejs` inside it, and —
only if you don't already have one — creates `%USERPROFILE%\.wslconfig` with
`vmIdleTimeout=-1`. Without that setting Windows shuts the WSL VM down when it
looks idle, which kills a long pipeline stage midway. Delete the file to undo.

## Third-party software

STACKS is MIT-licensed (see [LICENSE](LICENSE)); what it installs and uses is not:

- [slskd](https://github.com/slskd/slskd) (AGPL-3.0) -- downloaded at install time, run unmodified.
- [Essentia](https://essentia.upf.edu) model weights from the Music Technology Group
  (CC BY-NC-SA 4.0 -- attribution, **non-commercial use only**) -- downloaded at install time.
- Python packages (numpy, scikit-learn, umap-learn, hdbscan, spotipy, yt-dlp, ...) are installed
  from PyPI at the versions pinned in [constraints.txt](constraints.txt).

You are responsible for using Spotify, Soulseek and YouTube downloads in line with their terms
and the copyright law where you live.

## Developing locally

If you're working on STACKS itself (this repo), you don't need the
installer — just run:

```
start_stacks.bat
```

from Windows (it hands off to WSL and runs [start.sh](start.sh)), or
`./start.sh` directly from inside WSL. Both manage their own Python venvs
automatically (see [installer/bootstrap_env.sh](installer/bootstrap_env.sh),
shared with the installer so there's one copy of that logic) and reuse them
on subsequent runs.

## Running the tests

The track-matching rules (which file counts as "the same track / the same
version") and the music.db path repair have regression tests built from real
strings in the pipeline logs. Inside WSL, with the pipeline venv:

```
python tests/test_matching.py
python tests/test_db_relink.py
python tests/test_config_migrate.py
python tests/test_cluster_naming.py
```

`python tools/audit_library.py` writes `db/audit_report.txt`: library files that hold the
same audio, and pairs whose names don't fit each other (nothing is changed).

(`python -m pytest tests` works too if pytest is installed.)

## Testing the installer

The installer targets a machine that has none of this already installed —
which your own dev machine doesn't, since you're using it daily. Test it on a
**clean physical machine or a clean VM** (a spare laptop is ideal):

- WSL 2 needs hardware virtualization (Intel VT-x / AMD-V) enabled in the
  BIOS/UEFI. A VM needs *nested virtualization* turned on (Hyper-V Gen 2:
  `Set-VMProcessor -VMName <vm> -ExposeVirtualizationExtensions $true`).
- Windows Sandbox is **not** a reliable target: it can restart (Windows 11
  22H2+ keeps its state across a restart), but running WSL 2 inside it needs
  nested virtualization, which is unverified there.

Checklist for one test pass (machine has no WSL, no Python):

1. Copy `installer\output\STACKS-Setup-<version>.exe` over and run it (accept the UAC prompt).
2. If WSL was missing, the installer announces a restart. Restart, log in, and
   it resumes by itself (a "STACKS" setup window appears again).
3. When it finishes, tick *Launch STACKS now*. The first launch opens the web
   UI at `http://localhost:8000` and the first-run setup wizard.
4. Run one pipeline stage from the UI (e.g. Embed on a few files) to prove the
   Python environments work.

If anything fails, the installer shows the reason and offers to open the log:
`C:\ProgramData\STACKS\setup.log` (also in the Start Menu under STACKS → *STACKS setup
log*). ProgramData is a hidden folder in Explorer; paste `%ProgramData%\STACKS` into the
address bar to get there (`status.txt` / `done.txt` are in the same folder). Send the log
when reporting a problem. Fix, rebuild, and repeat from a fresh machine state — each
phase is idempotent, so re-running the installer on a half-provisioned machine is also a
valid test. Temporary package-server outages (HTTP 503) are retried automatically.

To check just the installed file layout without provisioning anything, run
`STACKS-Setup-<version>.exe /SKIPPREREQS=1` (it still needs the UAC prompt).

Build the installer itself (needs Inno Setup 6/7):
```
powershell -ExecutionPolicy Bypass -File installer\build.ps1
```
It first refuses to build if a `.sh` file has CRLF line endings or a runtime file is
missing, then runs ISCC with the version from the `VERSION` file and prints the SHA256 of
`installer\output\STACKS-Setup-<version>.exe`.

## Releasing an update

1. Bump the number in `VERSION` (`x.y.z`).
2. Run `installer\build.ps1`.
3. On GitHub create a release tagged `vX.Y.Z` (same number) and attach
   `STACKS-Setup-X.Y.Z.exe`; put its SHA256 in the notes. The release notes are what
   users see in the update panel, so write them for users. The app's update badge picks
   the highest `vX.Y.Z` release that is not a draft or pre-release (the `v1.0-assets`
   release is ignored on purpose). One-click update verifies the download against the
   checksum GitHub records for the uploaded asset. Until the first `vX.Y.Z` release
   exists, no update notice is ever shown.
4. Only if the ML models or slskd changed: upload a new assets release, then change that
   asset's `Tag`, `Name` and `Sha256` in `installer\Fetch-Assets.ps1`. Installs whose
   marker (`models\.stacks-asset`, `slskd\.stacks-asset`) names a different release
   re-download it; everything else is skipped.
5. Python packages: edit `requirements*.txt` / `constraints.txt` as usual. Each venv
   remembers a hash of them (`.stacks-deps`), so the next launch after an update installs
   what changed.
6. If the `config.json` structure changed, bump `CONFIG_VERSION` in `config.py` and add a
   step to `MIGRATIONS` there (keyed by the version it upgrades *from*; the comment above
   it shows the shape). `tests/test_config_migrate.py` fails if a version has no step.
   Inno Setup never deletes files that a release stops shipping; list them in an
   `[InstallDelete]` section of `installer\stacks.iss` when removing files.

To try the update flow without publishing, start the server with
`STACKS_UPDATE_FEED=/path/to/releases.json` (same shape as GitHub's `/releases` response,
with an asset whose `browser_download_url` points at a test installer).
