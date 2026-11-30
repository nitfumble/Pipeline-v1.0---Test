<#
.SYNOPSIS
  Downloads the large assets STACKS needs that aren't checked into git:
  the Essentia/TensorFlow ML model weights and the slskd binary.

.DESCRIPTION
  Pulled out of git on purpose (see ../.gitignore) -- they're ~425MB
  combined and don't belong in source control. Instead they're attached to
  a GitHub Release of this repo as two zips and fetched here at install time.
  Each zip is verified against a pinned SHA256 before it is extracted; if a
  release is ever re-uploaded, update the hashes below
  (`gh release view <tag> --json assets --jq '.assets[] | "\(.name) \(.digest)"'`).

  Updates: every asset below names the release tag it comes from. After a
  successful extract a marker file (.stacks-asset, "<tag>|<zip name>") is left in
  the asset's folder. Running a newer installer re-downloads an asset only when
  the tag/zip named here differs from its marker -- so shipping new models or a
  new slskd means uploading a new assets release and changing Tag/Name/Sha256 here.
  A folder that has the files but no marker (installed before markers existed) is
  taken to be from `v1.0-assets` and just gets its marker written.

  Failure contract: this script THROWS on any problem. The caller
  (Setup-Prerequisites.ps1) catches it and reports it to the wizard -- never
  `exit`/`Write-Error` here, a terminating error that nobody catches would
  leave the wizard waiting for a result that never comes.

.PARAMETER AppDir
  The installed STACKS directory (Inno Setup's {app}).

.PARAMETER StatusCallback
  Optional scriptblock invoked as StatusCallback($percent0to100, $message, $detail)
  so the caller can relay progress to the wizard ($detail = e.g. "ML models: 120 / 350 MB").

.PARAMETER LogFile
  Optional path of the setup log to append to.
#>
param(
    [Parameter(Mandatory = $true)][string]$AppDir,
    [scriptblock]$StatusCallback = { param($pct, $msg, $detail) },
    [string]$LogFile = ''
)

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'    # PS 5.1's progress bar slows downloads by ~10x
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Add-Type -AssemblyName System.Net.Http
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Write-FetchLog([string]$Text) {
    if ($LogFile) { Add-Content -Path $LogFile -Value ("{0:yyyy-MM-dd HH:mm:ss}  [assets] {1}" -f (Get-Date), $Text) -Encoding UTF8 }
}

$ReleaseRepo = 'nitfumble/Pipeline-v1.0---Test'
$Assets = @(
    @{ Label = 'ML models'; Tag = 'v1.0-assets'; Name = 'models.zip';               ExtractTo = Join-Path $AppDir 'models'; Sha256 = 'acd43eb66b4826a893ec2aaab9d84631b22b2a4b46fb510a24a3e2861d50be21' }
    @{ Label = 'slskd';     Tag = 'v1.0-assets'; Name = 'slskd-0.25.1-win-x64.zip'; ExtractTo = Join-Path $AppDir 'slskd';  Sha256 = '5435531bd256a13c026180e30f3123a5d9f61e5653eca149cd93f1acfdbc2b99' }
)
$LegacyTag  = 'v1.0-assets'      # what an install without a marker file was built from
$MarkerName = '.stacks-asset'

function Get-DirSizeOk([string]$Dir, [long]$MinBytes) {
    if (-not (Test-Path $Dir)) { return $false }
    $size = (Get-ChildItem -Recurse -File -Path $Dir -ErrorAction SilentlyContinue | Measure-Object -Sum Length).Sum
    return ($size -ge $MinBytes)
}

# Does the asset's folder hold what STACKS looks for?
function Test-AssetPresent($Asset) {
    if ($Asset.Label -eq 'ML models') { return (Get-DirSizeOk $Asset.ExtractTo 300000000) }
    return (Test-Path (Join-Path $Asset.ExtractTo 'slskd.exe'))
}

# '<tag>|<zip>' recorded when the asset was last extracted ('' = no marker).
function Get-AssetMarker($Asset) {
    $p = Join-Path $Asset.ExtractTo $MarkerName
    if (Test-Path $p) { return ((Get-Content -Path $p -Raw) -replace '\s', '') }
    return ''
}

function Set-AssetMarker($Asset) {
    Set-Content -Path (Join-Path $Asset.ExtractTo $MarkerName) -Value "$($Asset.Tag)|$($Asset.Name)" -Encoding ASCII
}

# Streams a download to disk, reporting (bytesDone, bytesTotal-or-$null) a few times a second.
function Save-Download([string]$Url, [string]$Dest, [scriptblock]$OnProgress) {
    $client = New-Object System.Net.Http.HttpClient
    $client.Timeout = [TimeSpan]::FromMinutes(30)
    [void]$client.DefaultRequestHeaders.UserAgent.ParseAdd('STACKS-installer')
    try {
        $resp = $client.GetAsync($Url, [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
        [void]$resp.EnsureSuccessStatusCode()
        $total  = $resp.Content.Headers.ContentLength
        $in     = $resp.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
        $out    = [System.IO.File]::Create($Dest)
        try {
            $buf  = New-Object byte[] 1048576
            $done = [long]0
            $last = [DateTime]::MinValue
            while (($n = $in.Read($buf, 0, $buf.Length)) -gt 0) {
                $out.Write($buf, 0, $n)
                $done += $n
                if (([DateTime]::UtcNow - $last).TotalMilliseconds -gt 250) {
                    $last = [DateTime]::UtcNow
                    & $OnProgress $done $total
                }
            }
            & $OnProgress $done $total
        } finally {
            $out.Dispose(); $in.Dispose()
        }
    } finally {
        $client.Dispose()
    }
}

# Extracts a zip entry by entry (so progress can be reported); refuses entries that
# would land outside the destination.
function Expand-ZipWithProgress([string]$ZipPath, [string]$Dest, [scriptblock]$OnProgress) {
    $destFull = [System.IO.Path]::GetFullPath($Dest).TrimEnd('\') + '\'
    $zip = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        $count = $zip.Entries.Count
        $i = 0
        $last = [DateTime]::MinValue
        foreach ($e in $zip.Entries) {
            $i++
            $target = [System.IO.Path]::GetFullPath((Join-Path $Dest $e.FullName))
            if (-not $target.StartsWith($destFull, [StringComparison]::OrdinalIgnoreCase)) {
                throw "The download contains an unexpected path ($($e.FullName))."
            }
            if ($e.FullName.EndsWith('/')) {
                New-Item -ItemType Directory -Force -Path $target | Out-Null
            } else {
                New-Item -ItemType Directory -Force -Path (Split-Path -Parent $target) | Out-Null
                [System.IO.Compression.ZipFileExtensions]::ExtractToFile($e, $target, $true)
            }
            if (([DateTime]::UtcNow - $last).TotalMilliseconds -gt 250) {
                $last = [DateTime]::UtcNow
                & $OnProgress $i $count
            }
        }
        & $OnProgress $count $count
    } finally {
        $zip.Dispose()
    }
}

$tempDir = Join-Path $env:TEMP 'stacks-assets'
New-Item -ItemType Directory -Force -Path $tempDir | Out-Null

$count = $Assets.Count
for ($i = 0; $i -lt $count; $i++) {
    $asset = $Assets[$i]
    $slice = 100 / $count
    $base  = $i * $slice
    $want  = "$($asset.Tag)|$($asset.Name)"

    # Already there and from the right release? (No marker = the original v1.0 assets.)
    if (Test-AssetPresent $asset) {
        $have = Get-AssetMarker $asset
        if (-not $have) { $have = "$LegacyTag|$($asset.Name)" }
        if ($have -eq $want) {
            Write-FetchLog "$($asset.Label) already up to date ($want)"
            Set-AssetMarker $asset
            & $StatusCallback ([int]($base + $slice)) "$($asset.Label) already up to date." ''
            continue
        }
        Write-FetchLog "$($asset.Label): installed '$have', wanted '$want' - updating"
    }

    $url     = "https://github.com/$ReleaseRepo/releases/download/$($asset.Tag)/$($asset.Name)"
    $zipPath = Join-Path $tempDir $asset.Name
    $label   = $asset.Label

    & $StatusCallback ([int]$base) "Downloading $label..." $asset.Name
    Write-FetchLog "downloading $url"
    try {
        Save-Download $url $zipPath {
            param($done, $total)
            $mb = [math]::Round($done / 1MB)
            if ($total) {
                $frac = [math]::Min(1.0, $done / $total)
                & $StatusCallback ([int]($base + $slice * 0.80 * $frac)) "Downloading $label..." ("{0}: {1} / {2} MB" -f $asset.Name, $mb, [math]::Round($total / 1MB))
            } else {
                & $StatusCallback ([int]($base + $slice * 0.40)) "Downloading $label..." ("{0}: {1} MB" -f $asset.Name, $mb)
            }
        }
    } catch {
        throw "Could not download $label from GitHub. Check your internet connection and run the installer again. ($($_.Exception.Message))"
    }

    & $StatusCallback ([int]($base + $slice * 0.82)) "Checking $label..." "Verifying $($asset.Name)"
    $actual = (Get-FileHash -Algorithm SHA256 -Path $zipPath).Hash.ToLowerInvariant()
    if ($actual -ne $asset.Sha256) {
        Remove-Item -Force -ErrorAction SilentlyContinue $zipPath
        throw "The downloaded $label file failed its integrity check, so it was discarded (expected $($asset.Sha256), got $actual). Run the installer again."
    }

    # A running slskd.exe is locked and can't be overwritten: stop it (STACKS starts it again on demand).
    if ($asset.Label -eq 'slskd') {
        $running = Get-Process -Name 'slskd' -ErrorAction SilentlyContinue
        if ($running) {
            Write-FetchLog 'stopping slskd.exe so it can be updated'
            $running | Stop-Process -Force -ErrorAction SilentlyContinue
            Start-Sleep -Seconds 2
        }
    }

    Write-FetchLog "extracting $($asset.Name) -> $($asset.ExtractTo)"
    New-Item -ItemType Directory -Force -Path $asset.ExtractTo | Out-Null
    try {
        Expand-ZipWithProgress $zipPath $asset.ExtractTo {
            param($n, $total)
            & $StatusCallback ([int]($base + $slice * (0.85 + 0.15 * ($n / [math]::Max(1, $total)))) ) "Unpacking $label..." ("{0} of {1} files" -f $n, $total)
        }
    } catch {
        throw "Could not unpack ${label}: $($_.Exception.Message) (If slskd or another program is using these files, close it and run the installer again.)"
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $zipPath

    # Catch a wrong archive layout (e.g. an extra top-level folder) here, loudly,
    # instead of as a confusing "model not found" on first pipeline run.
    if (-not (Test-AssetPresent $asset)) {
        throw "$label was unpacked but the files STACKS needs aren't where it looks for them (the download may be damaged). Run the installer again."
    }
    Set-AssetMarker $asset
}

& $StatusCallback 100 'Downloads ready.' ''
