<#
.SYNOPSIS
  Provisions everything STACKS needs on a fresh Windows machine: WSL, a
  Python 3.11 environment inside it, and the two project venvs. Runs BEFORE
  Python exists on the machine, so this has to be PowerShell, not Python.

.DESCRIPTION
  Called by installer/stacks.iss during setup, and safe to run standalone
  from an elevated PowerShell prompt while developing/testing it (that's the
  point of keeping this logic out of Pascal Script).

  Every phase here is idempotent -- re-running this script (e.g. after the
  one unavoidable WSL reboot) just re-checks reality and continues from
  wherever it actually got to, rather than tracking its own "I did step N"
  state. The one exception is a reboot counter, which exists only to stop a
  WSL install that can never succeed from rebooting the machine forever.

  Contract with the Inno Setup wizard (all files live in <StateDir>):
      running.lock  held open (exclusive) for the lifetime of this process, so
                    the wizard can tell "still running" from "died without
                    reporting" (a lock that can be deleted = process is gone)
      status.txt    "<percent>|<phase text>|<detail>"            (live; detail =
                    the command / download currently running, shown under the bar)
      done.txt      "OK" | "REBOOT" | "FAIL|<message>"           (final, once)
      setup.log     full transcript of this run, for bug reports (the wizard
                    offers to open it, and the Start Menu has a shortcut to it)
      wsl_user.txt  the WSL user the launcher must use (see start_stacks.bat)

.PARAMETER AppDir
  The installed STACKS directory (Inno Setup's {app}) -- where
  installer/bootstrap_env.sh and the rest of the repo live.

.PARAMETER SrcExe
  The original downloaded Setup.exe (Inno's {srcexe}) -- survives the one
  possible reboot, unlike Inno's self-extracted temp copy, so RunOnce can
  point back at it reliably.

.PARAMETER StateDir
  Where the contract files live. Defaults to a per-machine location so it
  survives the reboot that triggered this script's own re-invocation.
#>
param(
    [Parameter(Mandatory = $true)][string]$AppDir,
    [string]$SrcExe = '',
    [string]$StateDir = "$env:ProgramData\STACKS"
)

$ErrorActionPreference = 'Stop'
$ProgressPreference    = 'SilentlyContinue'
$env:WSL_UTF8          = '1'      # wsl.exe management output as UTF-8 instead of UTF-16

New-Item -ItemType Directory -Force -Path $StateDir | Out-Null
$StatusFile = Join-Path $StateDir 'status.txt'
$DoneFile   = Join-Path $StateDir 'done.txt'
$LogFile    = Join-Path $StateDir 'setup.log'
$LockFile   = Join-Path $StateDir 'running.lock'
$RebootFile = Join-Path $StateDir 'reboot_count.txt'
$UserFile   = Join-Path $StateDir 'wsl_user.txt'

Remove-Item -Force -ErrorAction SilentlyContinue $DoneFile

# Hold the lock for the life of the process (released automatically on exit/kill).
$script:LockStream = [System.IO.File]::Open($LockFile, 'OpenOrCreate', 'ReadWrite', 'None')

function Write-Log([string]$Text) {
    $line = '{0:yyyy-MM-dd HH:mm:ss}  {1}' -f (Get-Date), $Text
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

# status.txt / done.txt are parsed by Inno Setup's Pascal Script, which reads
# them as ANSI. PowerShell 5.1's "-Encoding UTF8" prepends a BOM, which would
# break both the percent parse and the "OK" comparison -- so write plain
# BOM-less ASCII (anything else becomes '?').
function Write-Plain([string]$Path, [string]$Text) {
    $ascii = $Text -replace '[^\x20-\x7E]', '?'
    [System.IO.File]::WriteAllText($Path, $ascii, (New-Object System.Text.ASCIIEncoding))
}

# What the wizard shows: the phase above the bar, the detail (what is running
# right now) under it. '|' separates the fields, so it must not appear inside them.
$script:Pct        = 0
$script:Phase      = ''
$script:LastDetail = [DateTime]::MinValue

function Write-StatusFile([string]$Detail) {
    $d = (($Detail -replace '[^\x20-\x7E]+', ' ') -replace '\s+', ' ').Trim()    # box-drawing / check marks would show as '?'
    if ($d.Length -gt 90) { $d = $d.Substring(0, 87) + '...' }
    $phase = $script:Phase -replace '\|', '/'
    try { Write-Plain $StatusFile ("{0}|{1}|{2}" -f $script:Pct, $phase, ($d -replace '\|', '/')) } catch { }   # the wizard may be reading it right now
}

function Write-Status([int]$Percent, [string]$Phase, [string]$Detail = '') {
    $script:Pct   = $Percent
    $script:Phase = $Phase
    Write-StatusFile $Detail
    Write-Log "[$Percent%] $Phase"
}

# Live detail line (throttled: a chatty command prints hundreds of lines a second).
function Write-Detail([string]$Detail) {
    $now = Get-Date
    if (($now - $script:LastDetail).TotalMilliseconds -lt 300) { return }
    $script:LastDetail = $now
    Write-StatusFile $Detail
}

function Write-Done([string]$Value) {
    Write-Log "RESULT: $Value"
    Write-Plain $DoneFile $Value
}

function Fail([string]$Message) {
    Write-Done "FAIL|$Message (details: $LogFile)"
    exit 1
}

# Last lines printed by the most recent Invoke-Logged command, for error messages.
$script:LastLines = New-Object System.Collections.Generic.List[string]

# Run a native command, appending everything it prints to setup.log (and
# showing the latest line in the wizard), and return its exit code.
# 2>&1 on a native exe makes PowerShell 5.1 wrap stderr lines in ErrorRecords,
# which would trip $ErrorActionPreference='Stop' -- so relax it for the call.
# Output is decoded as UTF-8: commands running inside WSL print UTF-8, which
# PowerShell would otherwise read with the OEM code page (garbled check marks).
function Invoke-Logged([string]$File, [string[]]$Arguments, [switch]$NoDetail) {
    Write-Log "> $File $($Arguments -join ' ')"
    $script:LastLines.Clear()
    $prev = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $prevEnc = $null
    try {
        try {
            $prevEnc = [Console]::OutputEncoding
            [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
        } catch { $prevEnc = $null }       # no console attached: nothing to change
        & $File @Arguments 2>&1 | ForEach-Object {
            $line = $_.ToString().TrimEnd()
            if ($line -eq '' -or $line -match '^\(Reading database') { return }   # apt's per-percent noise
            Write-Log ("    " + $line)
            $script:LastLines.Add($line)
            if ($script:LastLines.Count -gt 40) { $script:LastLines.RemoveAt(0) }
            if (-not $NoDetail) { Write-Detail $line }
        }
        return $LASTEXITCODE
    } finally {
        if ($prevEnc) { try { [Console]::OutputEncoding = $prevEnc } catch { } }
        $ErrorActionPreference = $prev
    }
}

# The sentence a script inside WSL left for the person installing ("STACKS: ...").
function Get-StacksMessage {
    for ($i = $script:LastLines.Count - 1; $i -ge 0; $i--) {
        if ($script:LastLines[$i].StartsWith('STACKS: ')) { return $script:LastLines[$i].Substring(8) }
    }
    return ''
}

# The last few output lines, as a fallback explanation when nothing friendlier exists.
function Get-OutputTail([int]$Count = 2) {
    $n = [Math]::Min($Count, $script:LastLines.Count)
    if ($n -le 0) { return '' }
    return ($script:LastLines.GetRange($script:LastLines.Count - $n, $n) -join ' / ')
}

function Test-WslReady {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return $false }
    # Something registered and actually runnable (not just the shim present).
    $prev = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
    try {
        $distros = (& wsl.exe -l -q 2>$null) -join ''
        if ([string]::IsNullOrWhiteSpace($distros)) { return $false }
        & wsl.exe -u root -- true 2>$null | Out-Null
        return ($LASTEXITCODE -eq 0)
    } finally {
        $ErrorActionPreference = $prev
    }
}

function Invoke-Main {
    Write-Log "=== STACKS setup starting. AppDir='$AppDir' SrcExe='$SrcExe' ==="
    Write-Log ("OS: " + [Environment]::OSVersion.VersionString + "   PowerShell " + $PSVersionTable.PSVersion)

    # -- Phase 1: WSL itself --------------------------------------------------
    Write-Status 5 'Checking for WSL...'

    if (-not (Test-WslReady)) {
        if ([Environment]::OSVersion.Version.Build -lt 19041) {
            Fail 'STACKS needs Windows 10 version 2004 (build 19041) or newer, or Windows 11, for WSL 2.'
        }
        $hv = (Get-CimInstance Win32_ComputerSystem).HypervisorPresent
        $fw = [bool](Get-CimInstance Win32_Processor | Where-Object { $_.VirtualizationFirmwareEnabled })
        if (-not $hv -and -not $fw) {
            Fail 'Hardware virtualization looks disabled. Enable Intel VT-x / AMD-V (SVM) in the BIOS/UEFI, then run this installer again.'
        }

        $priorReboots = 0
        if (Test-Path $RebootFile) { $priorReboots = [int](Get-Content $RebootFile -Raw) }

        Write-Status 10 'Installing WSL (this is the one step that may need a restart)...'
        # --no-launch: we drive everything ourselves afterwards; we don't want
        # the distro's interactive first-run (username/password) prompt at all.
        $code = Invoke-Logged 'wsl.exe' @('--install', '--no-launch')
        Write-Log "wsl --install exit code: $code"

        # The distro can take a few seconds to register after `wsl --install`
        # returns; give it a minute before deciding a restart is needed.
        $ready = $false
        for ($i = 0; $i -lt 12 -and -not $ready; $i++) {
            $ready = Test-WslReady
            if (-not $ready) { Start-Sleep -Seconds 5 }
        }

        if (-not $ready) {
            if ($priorReboots -ge 1) {
                # We already restarted once for this and it still isn't usable:
                # another restart will not fix it. Stop instead of looping.
                Remove-ItemProperty -Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce' -Name 'STACKSResume' -ErrorAction SilentlyContinue
                Fail 'WSL is still not usable after a restart. Open PowerShell and run "wsl --install" to see the exact error (a common cause is virtualization being disabled in the BIOS), then run this installer again.'
            }
            if (-not $SrcExe) { Fail 'WSL needs a restart to finish installing, but no installer path was given to resume from.' }
            # Needs the pending reboot to finish enabling the WSL/VM platform
            # Windows features. Register this exact installer to silently
            # re-run at next logon and pick up where it left off.
            ($priorReboots + 1) | Set-Content -Path $RebootFile -Encoding ASCII
            $runOnceKey = 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\RunOnce'
            New-ItemProperty -Path $runOnceKey -Name 'STACKSResume' -PropertyType String `
                -Value "`"$SrcExe`" /SILENT" -Force | Out-Null
            Write-Done 'REBOOT'
            exit 0
        }
    }
    Remove-Item -Force -ErrorAction SilentlyContinue $RebootFile
    try { Write-Log ("WSL: " + (((& wsl.exe --version 2>$null) -join ' | ') -replace '\s+', ' ')) } catch { }
    try { Write-Log ("WSL distributions: " + (((& wsl.exe -l -v 2>$null) -join ' | ') -replace '\s+', ' ')) } catch { }

    # WSL shuts its VM down when it looks idle, which kills a long pipeline stage
    # mid-run (it happened on 18 Sep). Opt out -- but never overwrite a .wslconfig
    # the user already has.
    $wslConfig = Join-Path $env:USERPROFILE '.wslconfig'
    if (-not (Test-Path $wslConfig)) {
        Set-Content -Path $wslConfig -Value "[wsl2]`r`nvmIdleTimeout=-1`r`n" -Encoding ASCII
        # (applies the next time the WSL VM starts; deliberately no `wsl --shutdown`
        # here, that would kill anything the user already has running in WSL)
        Write-Log "Created $wslConfig (vmIdleTimeout=-1 so WSL stays up during long runs)"
    }

    # -- Phase 2: system packages (python3.11, venv, fpcalc, ffmpeg) ----------
    Write-Status 30 'Installing Python 3.11 and audio tools inside WSL...'
    $code = Invoke-Logged 'wsl.exe' @('--cd', $AppDir, '-u', 'root', '--', 'bash', 'installer/provision_wsl.sh')
    if ($code -ne 0) {
        # provision_wsl.sh ends with a "STACKS: <what went wrong, what to do>" line.
        $why = Get-StacksMessage
        if (-not $why) { $why = 'Installing Python 3.11 and the audio tools (ffmpeg, fpcalc) inside WSL failed. ' + (Get-OutputTail) }
        Fail $why
    }

    # The launcher (start_stacks.bat) must run as the SAME WSL user the venvs
    # are created for -- they live under that user's $HOME. Pin it explicitly.
    $wslUser = ((& wsl.exe -- whoami 2>$null) -join '').Trim()
    if (-not $wslUser) { Fail 'Could not determine the default WSL user.' }
    Set-Content -Path $UserFile -Value $wslUser -Encoding ASCII
    Write-Log "WSL launch user: $wslUser"

    # -- Phase 3: venvs + pip deps (shared with start.sh) ---------------------
    Write-Status 55 'Setting up the Python environments (this can take several minutes)...'
    # STACKS_FORCE_DEPS: retry packages even if an earlier attempt failed (see bootstrap_env.sh).
    $env:STACKS_FORCE_DEPS = '1'
    $env:WSLENV = if ($env:WSLENV) { "STACKS_FORCE_DEPS:$env:WSLENV" } else { 'STACKS_FORCE_DEPS' }
    $code = Invoke-Logged 'wsl.exe' @('--cd', $AppDir, '-u', $wslUser, '--', 'bash', 'installer/bootstrap_env.sh')
    if ($code -ne 0) {
        Fail ('Setting up the Python environments failed. Check your internet connection and run the installer again. ' + (Get-OutputTail))
    }

    # -- Phase 4: large assets (ML models, slskd) -----------------------------
    Write-Status 85 'Downloading ML models and slskd...'
    & (Join-Path $PSScriptRoot 'Fetch-Assets.ps1') -AppDir $AppDir -LogFile $LogFile -StatusCallback {
        param($pct, $msg, $detail) Write-Status (85 + [int]($pct * 0.12)) $msg $detail
    }

    # -- Phase 5: verify -------------------------------------------------------
    Write-Status 98 'Verifying the install...' 'Checking that every component loads (about 20 seconds)'
    # Login shell on purpose: start_stacks.bat launches the app with `bash -lc`, so the
    # check must see the same PATH the app will (e.g. a user-installed fpcalc in ~/.local/bin).
    $code = Invoke-Logged 'wsl.exe' @('--cd', $AppDir, '-u', $wslUser, '--', 'bash', '-lc', 'bash installer/verify_env.sh') -NoDetail
    if ($code -ne 0) {
        Fail ('The final check found something missing after the install (a Python package, ffmpeg or fpcalc). Run the installer again; if it keeps failing, send the setup log. ' + (Get-OutputTail))
    }

    Write-Status 100 'Done.'
    Write-Done 'OK'
}

try {
    Invoke-Main
} catch {
    # Anything unexpected (download failure, extraction error, ...) lands here,
    # so the wizard always gets a final answer instead of waiting forever.
    Write-Log ("EXCEPTION: " + $_.Exception.Message)
    Write-Log ($_.ScriptStackTrace)
    Fail $_.Exception.Message
}
