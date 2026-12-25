; Inno Setup script for the Windows installer. Run by build.py, which passes
; AppVersion, SourceDir (the assembled program) and OutputDir.
[Setup]
AppId={{6F0D3C5B-3B57-4E0F-9E55-2B1B0C7F4A61}
AppName=Karaoken
AppVersion={#AppVersion}
AppPublisher=Karaoken
AppPublisherURL=https://github.com/kseanra/ktv
DefaultDirName={autopf}\Karaoken
DisableProgramGroupPage=yes
DisableDirPage=auto
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0.17763
; Administrator rights are needed for the firewall rule that lets phones connect.
PrivilegesRequired=admin
SetupIconFile={#SourceDir}\karaoken\icon.ico
UninstallDisplayIcon={app}\karaoken\icon.ico
OutputDir={#OutputDir}
OutputBaseFilename=Karaoken-{#AppVersion}-Windows-Setup
Compression=lzma2/normal
SolidCompression=no
WizardStyle=modern
CloseApplications=yes

[Tasks]
Name: desktopicon; Description: "Put a Karaoken icon on the desktop"

[InstallDelete]
; An update must not leave files of the old version's libraries behind.
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\karaoken"
Type: filesandordirs; Name: "{app}\models"

[Files]
Source: "{#SourceDir}\models\*"; DestDir: "{app}\models"; Flags: recursesubdirs ignoreversion nocompression
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "\models\*"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autoprograms}\Karaoken"; Filename: "{app}\python\pythonw.exe"; Parameters: "-I -B ""{app}\karaoken\launcher.py"""; WorkingDir: "{app}"; IconFilename: "{app}\karaoken\icon.ico"; AppUserModelID: "Karaoken"
Name: "{autodesktop}\Karaoken"; Filename: "{app}\python\pythonw.exe"; Parameters: "-I -B ""{app}\karaoken\launcher.py"""; WorkingDir: "{app}"; IconFilename: "{app}\karaoken\icon.ico"; AppUserModelID: "Karaoken"; Tasks: desktopicon

[Run]
; Phones on the same network only (remoteip=localsubnet), not the internet.
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Karaoken"""; Flags: runhidden
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""Karaoken"" dir=in action=allow protocol=TCP localport=8000-8009 remoteip=localsubnet profile=any program=""{app}\python\pythonw.exe"""; Flags: runhidden; StatusMsg: "Letting phones on your Wi-Fi connect..."
Filename: "{app}\python\pythonw.exe"; Parameters: "-I -B ""{app}\karaoken\launcher.py"""; WorkingDir: "{app}"; Description: "Open Karaoken now"; Flags: postinstall nowait skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Karaoken"""; Flags: runhidden; RunOnceId: "firewall"
