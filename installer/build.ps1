<#
.SYNOPSIS
  Builds installer\output\STACKS-Setup-<version>.exe after the checks that have bitten
  before, then prints the SHA256 to paste into the release notes.

.DESCRIPTION
  Run from anywhere:   powershell -ExecutionPolicy Bypass -File installer\build.ps1

  The version comes from the VERSION file in the repo root (x.y.z). It is baked into
  the exe's name and properties, shown in Add/Remove Programs, and is what the app's
  "update available" check compares against the newest GitHub release tag (vX.Y.Z).
  Bump it before every release build.

  Refuses to build when
    * a shell script has Windows (CRLF) line endings -- bash inside WSL then fails on
      `set -e\r`. A branch switch with core.autocrlf=true can silently do this, and the
      exe is built from the working tree, so the broken script would ship;
    * a file the installer needs at runtime is missing from the tree.
#>
$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

# -- 1. shell scripts must be LF ------------------------------------------------
$skip = '\\(\.venv|\.git|\.cache|models|audio|source|slskd|bin|tmp|db|backups|logs|playlists)\\'
$crlf = Get-ChildItem -Path $root -Recurse -Filter *.sh -File |
    Where-Object { $_.FullName -notmatch $skip } |
    Where-Object { [System.IO.File]::ReadAllBytes($_.FullName) -contains 13 }
if ($crlf) {
    Write-Host 'These shell scripts have CRLF line endings and would break inside WSL:' -ForegroundColor Red
    $crlf | ForEach-Object { Write-Host "  $($_.FullName)" }
    Write-Host 'Fix:  wsl dos2unix <file>   (or: git add --renormalize . after .gitattributes is committed)' -ForegroundColor Yellow
    exit 1
}

# -- 2. files the installed app needs ---------------------------------------------
$required = @(
    'VERSION', 'app.py', 'config.py', 'config.template.json', 'secrets.template.json', 'dj_paths.py',
    'matching.py', 'fingerprint.py', 'pipeline_00_download.py', 'pipeline_01_embed.py',
    'pipeline_02_cluster.py', 'pipeline_03_tag.py', 'sp2slsk.py', '_sp_list_playlists.py',
    'sp_popularity.py', 'cluster_naming.py',
    'rb_safety.py', 'rb_tags.py', 'rb_tool.py', 'tag_links.py', 'tag_edits.py', 'vibe.py', 'slsk_match.py', 'library_merge.py',
    'assets\tag_catalog_default.json', 'assets\rb_mytag_template.json',
    'requirements.txt', 'requirements-pipeline.txt', 'constraints.txt', 'LICENSE',
    'start.sh', 'start_stacks.bat', 'web\index.html', 'web\favicon.svg', 'assets\stacks.ico',
    'installer\Setup-Prerequisites.ps1', 'installer\Fetch-Assets.ps1', 'installer\bootstrap_env.sh',
    'installer\provision_wsl.sh', 'installer\verify_env.sh', 'installer\stacks.iss'
)
$missing = $required | Where-Object { -not (Test-Path (Join-Path $root $_)) }
if ($missing) {
    Write-Host 'Missing from the tree:' -ForegroundColor Red
    $missing | ForEach-Object { Write-Host "  $_" }
    exit 1
}

# -- 3. version ---------------------------------------------------------------------
$version = (Get-Content -Path (Join-Path $root 'VERSION') -Raw).Trim()
if ($version -notmatch '^\d+\.\d+\.\d+$') {
    throw "VERSION must look like 1.2.3 (found '$version')."
}

# -- 4. compile ---------------------------------------------------------------------
$iscc = @(
    "$env:ProgramFiles\Inno Setup 7\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 7\ISCC.exe",
    "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
    "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe"
) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw 'Inno Setup (ISCC.exe) not found. Install it from https://jrsoftware.org/isinfo.php' }

& $iscc "/DMyAppVersion=$version" (Join-Path $root 'installer\stacks.iss')
if ($LASTEXITCODE -ne 0) { throw "ISCC failed with exit code $LASTEXITCODE" }

$exe = Join-Path $root "installer\output\STACKS-Setup-$version.exe"
$hash = (Get-FileHash -Algorithm SHA256 -Path $exe).Hash.ToLowerInvariant()
$mb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host ''
Write-Host "Built $exe ($mb MB), version $version" -ForegroundColor Green
Write-Host "SHA256: $hash"
