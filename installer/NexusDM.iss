; Inno Setup 6 Script for Korpus IDM
#define MyAppName "Korpus IDM"
#ifndef MyAppVersion
  #define MyAppVersion "1.0.1"
#endif
#define MyAppPublisher "Korpus IDM"
#define MyAppExeName "NexusDM.exe"
#define MyHostExeName "NexusDMHost.exe"

[Setup]
AppId={{8D6B5E2A-4B94-4E2A-9F7E-9A4C6C1B5D10}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
VersionInfoVersion={#MyAppVersion}.0
AppPublisher={#MyAppPublisher}
DefaultDirName={localappdata}\Programs\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=KorpusIDM-Setup-{#MyAppVersion}
SetupIconFile=nexusdm.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
CloseApplicationsFilter=NexusDM.exe,NexusDMHost.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "nativehost"; Description: "Register Chrome & Edge Native Messaging bridge (recommended)"; GroupDescription: "Browser Integration:"
Name: "startup"; Description: "Start NexusDM automatically when Windows starts"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "..\dist\NexusDM\*"; DestDir: "{app}"; Excludes: "*\VCRUNTIME*.dll"; Flags: ignoreversion recursesubdirs createallsubdirs restartreplace
Source: "..\dist\NexusDM\_internal\VCRUNTIME*.dll"; DestDir: "{app}\_internal"; Flags: restartreplace onlyifdoesntexist

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Browser Extension Setup"; Filename: "{app}\{#MyAppExeName}"; Parameters: "--setup-extension"
Name: "{group}\{cm:UninstallProgram,{#MyAppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "NexusDM"; ValueData: """{app}\{#MyAppExeName}"""; Flags: uninsdeletevalue; Tasks: startup

[Run]
Filename: "{app}\{#MyHostExeName}"; Parameters: "--install-host"; Tasks: nativehost; Flags: runhidden waituntilterminated
Filename: "{app}\{#MyAppExeName}"; Parameters: "--with-extension-wizard"; Description: "Launch NexusDM & set up Chrome/Edge Extension"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{app}\{#MyHostExeName}"; Parameters: "--uninstall-host"; Flags: runhidden waituntilterminated; RunOnceId: "RemoveNexusDMHost"
