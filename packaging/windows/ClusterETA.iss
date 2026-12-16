[Setup]
AppId={{6D1BEDC6-389F-4A13-A955-FEF1B1359798}
AppName=ClusterETA
AppVersion={#AppVersion}
DefaultDirName={localappdata}\Programs\ClusterETA
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayIcon={app}\ClusterETA.exe
SetupIconFile={#AppIcon}
OutputDir={#ArtifactsDir}
OutputBaseFilename=ClusterETA-windows-x64-setup
WizardStyle=modern
Compression=lzma2
SolidCompression=yes

[Files]
Source: "{#BundleDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{userprograms}\ClusterETA"; Filename: "{app}\ClusterETA.exe"; WorkingDir: "{app}"

[Code]
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  Value, Exe, Quoted: String;
begin
  if CurUninstallStep = usUninstall then begin
    Exe := ExpandConstant('{app}\ClusterETA.exe');
    Quoted := '"' + Exe + '"';
    if RegQueryStringValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'ClusterETA', Value) then
      if (CompareText(Value, Exe) = 0) or (CompareText(Value, Quoted) = 0) or
         (CompareText(Value, Exe + ' --startup') = 0) or (CompareText(Value, Quoted + ' --startup') = 0) or
         (CompareText(Value, Exe + ' --background') = 0) or (CompareText(Value, Quoted + ' --background') = 0) then
        RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'ClusterETA');
  end;
end;
