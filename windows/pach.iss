; The Windows installer. Built by build.py, which lays out {#Files} and gives the version.
; It installs for the one user, with no administrator rights asked for.

[Setup]
AppId={{6B0B5C0E-6E0B-4E57-9C55-2F0B7B3B7A41}
AppName=PACh
AppVersion={#Version}
AppVerName=PACh {#Version}
AppPublisher=fireshaper
AppPublisherURL=https://github.com/fireshaper/PACh
AppSupportURL=https://github.com/fireshaper/PACh/issues
VersionInfoVersion={#Numbers}
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
DefaultDirName={autopf}\PACh
DisableProgramGroupPage=yes
DisableDirPage=auto
WizardStyle=modern
SetupIconFile={#Files}\pach\pach.ico
UninstallDisplayIcon={app}\pach\pach.ico
UninstallDisplayName=PACh
OutputDir={#Output}
OutputBaseFilename=PACh-{#Version}-setup
Compression=lzma2/max
SolidCompression=yes
; PACh is stopped below, properly; Windows need not go looking for what holds the files.
CloseApplications=no

[Tasks]
Name: autostart; Description: "Start PACh when I sign in to Windows, so characters live their days while the computer is on"
Name: desktopicon; Description: "Put an icon on the desktop"; Flags: unchecked

[InstallDelete]
; What an older version left behind, and the start with Windows if it is no longer wanted.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\pach"
Type: files; Name: "{userstartup}\PACh.lnk"

[Files]
Source: "{#Files}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\PACh"; Filename: "{app}\python\pythonw.exe"; Parameters: "-B -m pach.desktop"; WorkingDir: "{app}"; IconFilename: "{app}\pach\pach.ico"; Comment: "Open PACh"
Name: "{userdesktop}\PACh"; Filename: "{app}\python\pythonw.exe"; Parameters: "-B -m pach.desktop"; WorkingDir: "{app}"; IconFilename: "{app}\pach\pach.ico"; Comment: "Open PACh"; Tasks: desktopicon
Name: "{userstartup}\PACh"; Filename: "{app}\python\pythonw.exe"; Parameters: "-B -m pach.desktop --quiet"; WorkingDir: "{app}"; IconFilename: "{app}\pach\pach.ico"; Tasks: autostart

[Run]
Filename: "{app}\python\pythonw.exe"; Parameters: "-B -m pach.desktop"; WorkingDir: "{app}"; Description: "Open PACh now"; Flags: postinstall nowait skipifsilent

[Code]
function StopPACh(): Boolean;
var
  Code: Integer;
begin
  Result := True;
  if FileExists(ExpandConstant('{app}\pach\desktop.py')) then
    Result := Exec(ExpandConstant('{app}\python\pythonw.exe'), '-B -m pach.desktop --quit',
                   ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  if not StopPACh() then
    Result := 'PACh is running and did not stop. Quit it from its icon by the clock, then try again.';
end;

function InitializeUninstall(): Boolean;
begin
  Result := StopPACh();
  if not Result then
    SuppressibleMsgBox('PACh is running and did not stop. Quit it from its icon by the clock, then try again.',
                       mbError, MB_OK, IDOK);
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Kept: String;
begin
  Kept := ExpandConstant('{localappdata}\PACh');
  if (Step = usPostUninstall) and DirExists(Kept) then
    if SuppressibleMsgBox('Delete your characters too?' + #13#10#13#10 + 'Their memories, your conversations, the pictures and the '
        + 'nightly copies are in' + #13#10 + Kept + #13#10#13#10 + 'This cannot be undone. Choose No to keep them: '
        + 'they will be there if you install PACh again.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES then
      DelTree(Kept, True, True, True);
end;
