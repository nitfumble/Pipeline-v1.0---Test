; STACKS installer. Builds STACKS-Setup-<version>.exe from the cleaned, source-only
; repo tree. Requires Inno Setup 6+ (https://jrsoftware.org/isinfo.php).
;
; Build with:  powershell -ExecutionPolicy Bypass -File installer\build.ps1
; (it reads the VERSION file and passes /DMyAppVersion=<version> to ISCC, then
; runs the checks that have bitten before). Compiling this file directly also works:
;   "C:\Program Files\Inno Setup 7\ISCC.exe" /DMyAppVersion=1.0.0 installer\stacks.iss
; Output lands in installer\output\.
;
; WSL/Python/dependency provisioning is deliberately NOT written in Pascal
; Script here -- it lives in Setup-Prerequisites.ps1 (+ bootstrap_env.sh),
; which can be run and debugged standalone from a terminal. This script's
; job is just: copy files, run that script once post-install with a
; progress page, create shortcuts.
;
; Updating: run a newer STACKS-Setup-<version>.exe over an existing install. The
; AppId below makes Inno treat it as an upgrade of the same app: code is replaced,
; config.json / secrets.json (not part of the installer) and the music library are
; untouched, and the provisioning script only does what is missing or out of date.
;
; Test switch: STACKS-Setup-<version>.exe /SKIPPREREQS=1 copies the files and creates
; shortcuts but skips WSL/Python/downloads (to check the installed file layout fast).

#ifndef MyAppVersion
  #define MyAppVersion "0.0.0"
#endif
#define MyAppName "STACKS"
#define MyAppPublisher "Nitfumble"

[Setup]
; Real GUID, generated once and never to change: Inno uses AppId to recognise
; an existing install for upgrades/uninstall. (Leading "{{" is Inno's escape
; for a literal "{".)
AppId={{68664BB2-D99C-43B4-B812-ABE788E505E7}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=output
OutputBaseFilename=STACKS-Setup-{#MyAppVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
; App icon (regenerate with tools/make_icon.py): the setup .exe itself, and the entry
; in Settings > Apps.
SetupIconFile=..\assets\stacks.ico
UninstallDisplayIcon={app}\assets\stacks.ico
; Having this set means a repair/repeat run (including the post-reboot
; RunOnce resume) lands on the same install directory automatically.
UsePreviousAppDir=yes
; Inno's own log of what setup did (copied files, registry, ...) goes to
; %TEMP%\Setup Log <date> #NNN.txt -- the provisioning log is separate (see below).
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Messages]
FinishedRestartMessage=To finish setting up STACKS, Windows has to restart (it is switching on the Windows Subsystem for Linux, which STACKS runs in).%n%nAfter you sign in again, setup continues by itself and shows a progress window.%n%nRestart now?
FinishedRestartLabel=To finish setting up STACKS, Windows has to restart. After you sign in again, setup continues by itself. Restart now?

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Dirs]
; STACKS writes config.json, secrets.json, backups/ ... next to its own code
; (config.py resolves CONFIG_DIR from __file__), and it runs as the ordinary
; user -- Program Files is read-only for that user, so grant modify rights on
; the install dir. Created before [Files], so the copied files inherit it.
Name: "{app}"; Permissions: users-modify

[Files]
; The cleaned, source-only repo tree. Mirrors ../.gitignore exactly, PLUS
; config.json/secrets.json: those are only gitignored (removed from git
; tracking, not deleted from the dev's disk), so [Files] -- which copies
; whatever's physically present regardless of git state -- would otherwise
; bundle the dev's real, live secrets and machine-specific config straight
; into the installer. ML models and slskd's exe/zip are fetched at install
; time (Fetch-Assets.ps1) instead of bundled; slskd's LICENSE and example
; config are small tracked source files and DO ship.
; Also left out: one-off developer scripts/notes and unused UI drafts
; (nothing in the app references them). NOT excluded on purpose:
; _sp_list_playlists.py -- app.py runs it for the Spotify playlist picker.
; No "createallsubdirs": excluded folders (.claude, audio, db, tests ...) must not
; show up as empty directories in the install folder.
Source: "..\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs; Excludes: ".git\*,.gitignore,.gitattributes,installer\output\*,__pycache__\*,*.pyc,.cache\*,audio\*,bin\*,source\*,db\*,backups\*,logs\*,playlists\*,tmp\*,models\*,slskd\*.exe,slskd\*.zip,slskd\wwwroot\*,slskd\etc\*,slskd\*.json,slskd\.stacks-asset,.venv\*,.claude\*,config.json,secrets.json,*.wav,*.mp3,*.flac,*.aiff,*.db,*.sqlite,restore_flacs.py,rename_back.py,CLAUDE_CODE_HANDOFF.md,stacks-implementation-brief.md,webpage (proof of concept).html,web\index_new.html,web\index_not.html,tests\*,tools\*,installer\build.ps1,.pytest_cache\*"

[Icons]
; The shortcuts point at a .bat, so without IconFilename they'd show the generic batch-file icon.
Name: "{group}\{#MyAppName}"; Filename: "{app}\start_stacks.bat"; WorkingDir: "{app}"; IconFilename: "{app}\assets\stacks.ico"
; ProgramData is a hidden folder in Explorer, so give people a way to the setup log.
Name: "{group}\STACKS setup log"; Filename: "{commonappdata}\STACKS\setup.log"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\start_stacks.bat"; WorkingDir: "{app}"; IconFilename: "{app}\assets\stacks.ico"; Tasks: desktopicon

[Run]
; Offered only when setup actually finished: with a pending restart (WSL not
; usable yet) or a failed setup the launch would just error out.
Filename: "{app}\start_stacks.bat"; Description: "Launch {#MyAppName} now"; Flags: postinstall skipifsilent nowait; Check: CanLaunchNow
Filename: "{commonappdata}\STACKS\setup.log"; Description: "View the setup log"; Flags: postinstall shellexec skipifsilent unchecked

[Code]
const
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{68664BB2-D99C-43B4-B812-ABE788E505E7}_is1';

var
  ProgressPage: TOutputProgressWizardPage;
  PrereqsNeedReboot: Boolean;
  PrereqsFailed: Boolean;
  InstalledVersion: String;
  { Poll counter (one per ~0.4 s) and the counter value when the current phase began,
    to show how long the current step has been running. }
  PollTicks: Integer;
  PhaseStartTick: Integer;
  LastPhase: String;

function CanLaunchNow(): Boolean;
begin
  Result := (not PrereqsNeedReboot) and (not PrereqsFailed);
end;

{ ---- versions ---- }

function NextVersionPart(var S: String): Integer;
var
  P: Integer;
begin
  P := Pos('.', S);
  if P = 0 then
  begin
    Result := StrToIntDef(S, 0);
    S := '';
  end
  else
  begin
    Result := StrToIntDef(Copy(S, 1, P - 1), 0);
    S := Copy(S, P + 1, MaxInt);
  end;
end;

{ -1 / 0 / 1 for A older / equal / newer than B ("1.10.0" > "1.9.0"). }
function CompareVersions(A, B: String): Integer;
var
  I, X, Y: Integer;
begin
  Result := 0;
  for I := 1 to 4 do
  begin
    X := NextVersionPart(A);
    Y := NextVersionPart(B);
    if X < Y then begin Result := -1; Exit; end;
    if X > Y then begin Result := 1; Exit; end;
  end;
end;

function GetInstalledVersion(): String;
var
  V: String;
begin
  Result := '';
  if RegQueryStringValue(HKLM, UninstallKey, 'DisplayVersion', V) then
    Result := V;
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  InstalledVersion := GetInstalledVersion();
  if (InstalledVersion <> '') and (CompareVersions(InstalledVersion, '{#MyAppVersion}') > 0) and (not WizardSilent) then
    Result := MsgBox('A newer version of STACKS (' + InstalledVersion + ') is already installed. ' +
      'This installer is for version {#MyAppVersion}.' + #13#10 + #13#10 +
      'Install the older version anyway?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES;
end;

procedure InitializeWizard;
begin
  ProgressPage := CreateOutputProgressPage(
    'Setting Up STACKS',
    'Installing WSL, Python 3.11, and dependencies inside it. The first run can take several minutes; please keep this window open.');
  if (InstalledVersion <> '') and (InstalledVersion <> '{#MyAppVersion}') then
    WizardForm.WelcomeLabel2.Caption :=
      'This will update STACKS from version ' + InstalledVersion + ' to {#MyAppVersion}.' + #13#10 + #13#10 +
      'Your settings and your music library are kept. Please close STACKS (its console window) first.' + #13#10 + #13#10 +
      'Click Next to continue.';
end;

{ ---- progress ---- }

function TwoDigits(N: Integer): String;
begin
  Result := IntToStr(N);
  if N < 10 then Result := '0' + Result;
end;

{ "m:ss" for a number of poll ticks (one tick is about 0.4 s). }
function ElapsedText(Ticks: Integer): String;
var
  Secs: Integer;
begin
  Secs := (Ticks * 2) div 5;
  Result := IntToStr(Secs div 60) + ':' + TwoDigits(Secs mod 60);
end;

{ Reads "<percent>|<phase>|<detail>" from StatusFile and reflects it on ProgressPage:
  the phase (with how long it has been running) above the bar, what is running right
  now under it. Returns True once DoneFile appears. }
function PollPrerequisites(const StatusFile, DoneFile: String): Boolean;
var
  Line: AnsiString;
  S, Rest, Phase, Detail: String;
  P1, P2, Percent: Integer;
begin
  Result := FileExists(DoneFile);
  if LoadStringFromFile(StatusFile, Line) then
  begin
    S := Trim(String(Line));
    P1 := Pos('|', S);
    if P1 > 0 then
    begin
      Percent := StrToIntDef(Copy(S, 1, P1 - 1), 0);
      Rest := Copy(S, P1 + 1, MaxInt);
      P2 := Pos('|', Rest);
      if P2 > 0 then
      begin
        Phase := Copy(Rest, 1, P2 - 1);
        Detail := Copy(Rest, P2 + 1, MaxInt);
      end
      else
      begin
        Phase := Rest;
        Detail := '';
      end;
      if Phase <> LastPhase then
      begin
        LastPhase := Phase;
        PhaseStartTick := PollTicks;
      end;
      if (PollTicks - PhaseStartTick) >= 25 then        { after ~10 s show the elapsed time }
      begin
        Phase := Phase + '  (' + ElapsedText(PollTicks - PhaseStartTick) + ')';
        if Detail = '' then
          Detail := 'Still working - this step can take several minutes.';
      end;
      ProgressPage.SetText(Phase, Detail);
      ProgressPage.SetProgress(Percent, 100);
    end;
  end;
end;

{ Runs Setup-Prerequisites.ps1, polling its status file until it signals
  completion. Returns 'OK', 'REBOOT', or 'FAIL|<message>'. }
function RunPrerequisites(): String;
var
  StateDir, StatusFile, DoneFile, LockFile, LogFile, PSExe, Params: String;
  DoneContents: AnsiString;
  ResultCode: Integer;
  Waited: Integer;
  Finished: Boolean;
begin
  StateDir := ExpandConstant('{commonappdata}\STACKS');
  StatusFile := StateDir + '\status.txt';
  DoneFile := StateDir + '\done.txt';
  LockFile := StateDir + '\running.lock';
  LogFile := StateDir + '\setup.log';
  ForceDirectories(StateDir);
  DeleteFile(DoneFile);
  DeleteFile(StatusFile);
  DeleteFile(LockFile); { stale lock from a previous run; fails harmlessly if one is genuinely running }
  PollTicks := 0;
  PhaseStartTick := 0;
  LastPhase := '';

  PSExe := ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe');
  Params := '-NoProfile -ExecutionPolicy Bypass -File "' +
    ExpandConstant('{app}\installer\Setup-Prerequisites.ps1') + '" ' +
    '-AppDir "' + ExpandConstant('{app}') + '" ' +
    '-SrcExe "' + ExpandConstant('{srcexe}') + '"';

  ProgressPage.Show;
  try
    ProgressPage.SetText('Starting...', '');
    ProgressPage.SetProgress(0, 100);
    if not Exec(PSExe, Params, '', SW_HIDE, ewNoWait, ResultCode) then
    begin
      Result := 'FAIL|Could not launch PowerShell to run the setup script.';
      Exit;
    end;

    { Setup-Prerequisites.ps1 writes DoneFile exactly once, at the very end
      (success, reboot-needed, or failure) -- wait for it rather than for
      the process handle, since ewNoWait doesn't give us one to poll.

      Liveness: the script holds LockFile open exclusively for as long as it
      runs, so Windows refuses to delete it. If DeleteFile succeeds the
      script has exited; if it did so without writing DoneFile (crash, kill,
      logoff) we report a failure instead of waiting forever. If the lock
      never appears the script failed to start at all. }
    Waited := 0;
    Finished := False;
    while (not Finished) and (not PollPrerequisites(StatusFile, DoneFile)) do
    begin
      Sleep(400); { Inno's Sleep pumps messages, so the wizard stays responsive }
      Waited := Waited + 1;
      PollTicks := PollTicks + 1;
      if FileExists(LockFile) then
      begin
        if DeleteFile(LockFile) and (not FileExists(DoneFile)) then
        begin
          Result := 'FAIL|The setup script stopped unexpectedly.';
          Finished := True;
        end;
      end
      else if Waited > 225 then { about 90 s at 400 ms per pass }
      begin
        Result := 'FAIL|The setup script did not start.';
        Finished := True;
      end;
    end;
    if Finished then Exit;

    if not LoadStringFromFile(DoneFile, DoneContents) then
      DoneContents := 'FAIL|The setup script did not report a result.';
    Result := Trim(String(DoneContents));
  finally
    ProgressPage.Hide;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Outcome, LogPath: String;
  P, ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    if ExpandConstant('{param:SKIPPREREQS|0}') = '1' then
      Exit; { test switch: files and shortcuts only }
    Outcome := RunPrerequisites();
    if Outcome = 'OK' then
    begin
      { nothing further to do -- the [Run] entry launches STACKS on Finish }
    end
    else if Outcome = 'REBOOT' then
    begin
      PrereqsNeedReboot := True;
    end
    else
    begin
      PrereqsFailed := True;
      { Outcome is 'FAIL|<message> (details: <log path>)'; show just the message --
        the log path is given once, below. }
      if Copy(Outcome, 1, 5) = 'FAIL|' then
        Outcome := Copy(Outcome, 6, MaxInt);
      P := Pos(' (details:', Outcome);
      if P > 0 then
        Outcome := Copy(Outcome, 1, P - 1);
      LogPath := ExpandConstant('{commonappdata}\STACKS\setup.log');
      if MsgBox('Setting up STACKS hit a problem:' + #13#10 + #13#10 + Outcome + #13#10 + #13#10 +
        'Running this installer again usually fixes temporary problems such as a failed download.' + #13#10 + #13#10 +
        'Open the log file with the technical details?' + #13#10 +
        '(It is saved at ' + LogPath + ' and is also in the Start Menu, under STACKS.)',
        mbError, MB_YESNO) = IDYES then
        ShellExec('open', LogPath, '', '', SW_SHOWNORMAL, ewNoWait, ResultCode);
    end;
  end;
end;

function NeedRestart(): Boolean;
begin
  Result := PrereqsNeedReboot;
end;
