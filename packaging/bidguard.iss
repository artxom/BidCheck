; BidGuard (标书智检) — Zero-Dependency Windows x64 Standalone Installer (Inno Setup 6)
; Per-user install (no Administrator / UAC required), preserves user data in %LOCALAPPDATA%\BidGuard\data.

#ifndef AppVersion
  #define AppVersion "0.9.0"
#endif

#define AppName "标书智检"
#define AppFullName "标书智检 (BidGuard)"
#define AppPublisher "BidGuard"
#define AppExeName "BidGuard.exe"

[Setup]
AppId={{8E2D7A4C-5B1F-49E3-9F60-4B1C8D2A7E91}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppFullName} v{#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={localappdata}\Programs\BidGuard
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
#if VER >= 0x06030000
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
#else
ArchitecturesAllowed=x64
ArchitecturesInstallIn64BitMode=x64
#endif
OutputDir=..\release
OutputBaseFilename=BidGuard-v{#AppVersion}-Setup-x64
SetupIconFile=..\build\bidguard.ico
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppFullName} v{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "default"; MessagesFile: "compiler:Default.isl"

[Messages]
SetupWindowTitle=安装 — {#AppFullName} v{#AppVersion}
WelcomeLabel1=欢迎使用 {#AppFullName} v{#AppVersion} 安装向导
WelcomeLabel2=本程序将在您的计算机上安装 {#AppFullName} v{#AppVersion}。%n%n软件已内置全部运行环境（免安装 Python / Node.js）。打开即呈现单一桌面应用窗口，首次启动将引导您填写自己的大模型 API 并完成模型选择配置。%n%n点击“下一步”继续安装。
ButtonNext=下一步(&N) >
ButtonBack=< 上一步(&B)
ButtonCancel=取消
ButtonInstall=立即安装(&I)
ButtonFinish=完成(&F)
WizardSelectDir=选择安装位置
SelectDirDesc=您希望将 {#AppName} 安装在哪个文件夹？
SelectDirLabel3=安装程序将把 {#AppName} 安装至以下文件夹。
SelectDirBrowseLabel=如需更改目录，请点击“浏览”。
ButtonBrowse=浏览(&R)...
WizardSelectTasks=选择附加任务
SelectTasksDesc=您希望执行哪些附加任务？
SelectTasksLabel2=请选择安装 {#AppName} 时需要执行的附加任务：
WizardReady=准备安装
ReadyLabel1=安装程序已准备好在您的计算机上安装 {#AppName}。
ReadyLabel2a=点击“立即安装”开始安装，或点击“上一步”检查设置。
WizardInstalling=正在安装
InstallingLabel=正在安装 {#AppName}，请稍候...
FinishedHeadingLabel={#AppFullName} 安装完成
FinishedLabelNoIcons={#AppName} 已成功安装到您的计算机。
FinishedLabel={#AppName} 已成功安装。您可以通过桌面或开始菜单快捷方式启动软件。
ClickFinish=点击“完成”退出安装向导。
ExitSetupTitle=退出安装
ExitSetupMessage=安装尚未完成。确定要退出安装程序吗？

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式(&D)"; GroupDescription: "附加图标:"

[Files]
Source: "..\dist\BidGuard\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\build\installer_marker\.installed"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"
Name: "{group}\卸载 {#AppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "立即启动 {#AppFullName}"; Flags: nowait postinstall skipifsilent
