; DriveFlow Windows Installer Script (Inno Setup 6)
#ifndef MyAppVersion
  #define MyAppVersion "2.7.11"
#endif
#ifndef MyAppSource
  #define MyAppSource "..\dist\DriveFlow"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\dist"
#endif

[Setup]
AppId={{8E6B3A42-9D1C-4B7E-A915-7C2E4F1D6B80}}
AppName=DriveFlow
AppVersion={#MyAppVersion}
AppVerName=DriveFlow v{#MyAppVersion}
AppPublisher=Hoàng Điệp · DriveFlow
AppPublisherURL=https://hoangdiep99.github.io/DriveFlow/
AppSupportURL=https://www.facebook.com/HoangdiepLN
AppUpdatesURL=https://hoangdiep99.github.io/DriveFlow/
AppCopyright=Copyright © 2026 Hoàng Điệp (DriveFlow)
VersionInfoVersion={#MyAppVersion}.0
VersionInfoCompany=Hoàng Điệp · DriveFlow
VersionInfoDescription=Bộ cài đặt DriveFlow - Tải & Quản lý Google Drive tốc độ cao
VersionInfoProductName=DriveFlow
VersionInfoProductVersion={#MyAppVersion}
VersionInfoCopyright=Copyright © 2026 Hoàng Điệp (DriveFlow)
DefaultDirName={autopf}\DriveFlow
DefaultGroupName=DriveFlow
DisableWelcomePage=no
DisableProgramGroupPage=yes
DisableDirPage=no
InfoBeforeFile=setup_info_vi.rtf
PrivilegesRequired=lowest
OutputDir={#MyOutputDir}
OutputBaseFilename=DriveFlow-Setup
SetupIconFile=..\assets\icon.ico
UninstallDisplayIcon={app}\DriveFlow.exe
UninstallDisplayName=DriveFlow
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern dynamic
WizardImageFile=..\assets\setup_sidebar_100.bmp,..\assets\setup_sidebar_150.bmp,..\assets\setup_sidebar_200.bmp
WizardImageFileDynamicDark=..\assets\setup_sidebar_100.bmp,..\assets\setup_sidebar_150.bmp,..\assets\setup_sidebar_200.bmp
WizardSmallImageFile=..\assets\setup_small_100.png,..\assets\setup_small_150.png,..\assets\setup_small_200.png
WizardSmallImageFileDynamicDark=..\assets\setup_small_100.png,..\assets\setup_small_150.png,..\assets\setup_small_200.png
WizardImageStretch=yes
WizardImageAlphaFormat=defined
WizardImageBackColor=$0b0e1e
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=DriveFlow.exe
RestartApplications=no

[Languages]
Name: "vietnamese"; MessagesFile: "compiler:Default.isl"

[Messages]
SetupAppTitle=Cài đặt DriveFlow
SetupWindowTitle=Cài đặt %1
UninstallAppTitle=Gỡ cài đặt DriveFlow
UninstallAppFullTitle=Gỡ cài đặt %1
InformationTitle=Thông tin
ConfirmTitle=Xác nhận
ErrorTitle=Lỗi cài đặt
ExitSetupTitle=Thoát cài đặt
ExitSetupMessage=Quá trình cài đặt chưa hoàn tất. Nếu thoát ngay, DriveFlow sẽ chưa được cài vào máy.%n%nBạn có chắc chắn muốn huỷ bỏ?
AboutSetupMenuItem=&Thông tin trình cài đặt...
AboutSetupTitle=Thông tin trình cài đặt
AboutSetupMessage=%1 phiên bản %2%n%3%n%nTrang chủ %1:%n%4
ButtonBack=< &Quay lại
ButtonNext=&Tiếp tục >
ButtonInstall=&Cài đặt ngay
ButtonOK=Đồng ý
ButtonCancel=Huỷ bỏ
ButtonYes=&Có
ButtonYesToAll=Có &tất cả
ButtonNo=&Không
ButtonNoToAll=Khô&ng tất cả
ButtonFinish=&Hoàn tất
ButtonBrowse=&Chọn...
ButtonWizardBrowse=&Duyệt thư mục...
ButtonNewFolder=&Tạo thư mục mới
ClickNext=Bấm Tiếp tục để đi tiếp, hoặc Huỷ bỏ để thoát cài đặt.
BeveledLabel=DriveFlow · Hoàng Điệp
BrowseDialogTitle=Chọn thư mục cài đặt
BrowseDialogLabel=Chọn thư mục bên dưới rồi bấm Đồng ý.
NewFolderName=Thư mục mới

WelcomeLabel1=Chào mừng đến với [name]
WelcomeLabel2=Trình cài đặt sẽ đưa [name/ver] lên máy tính của bạn.%n%n• Tải nguyên cấu trúc thư mục Drive — không nén ZIP, không sót file%n• Explorer 2 khung: kéo thả, dán Ctrl+V, chọn nhiều file Ctrl / Shift%n• Chống mất điện, kiểm tra MD5 & tự cập nhật 1 chạm%n%nPhát triển bởi Hoàng Điệp · Miễn phí 100%

WizardInfoBefore=Thông tin ứng dụng & Tính năng
InfoBeforeLabel=Tìm hiểu thông tin, tính năng nổi bật và cam kết bảo mật của DriveFlow.
InfoBeforeClickLabel=Khi bạn đã sẵn sàng cài đặt, bấm Tiếp tục.

WizardSelectDir=Chọn thư mục cài đặt
SelectDirDesc=Bạn muốn cài đặt [name] vào đâu?
SelectDirLabel3=Trình cài đặt sẽ chép tệp [name] vào thư mục dưới đây.
SelectDirBrowseLabel=Bấm Tiếp tục để dùng thư mục mặc định, hoặc bấm Duyệt thư mục để đổi vị trí khác.
DiskSpaceGBLabel=Yêu cầu tối thiểu [gb] GB dung lượng trống.
DiskSpaceMBLabel=Yêu cầu tối thiểu [mb] MB dung lượng trống.
CannotInstallToNetworkDrive=Không thể cài đặt trực tiếp lên ổ đĩa mạng.
InvalidPath=Vui lòng nhập đường dẫn đầy đủ kèm ký tự ổ đĩa (ví dụ: C:\DriveFlow).
InvalidDrive=Ổ đĩa bạn chọn không tồn tại hoặc không truy cập được.
DiskSpaceWarningTitle=Không đủ dung lượng trống
DiskSpaceWarning=Cần tối thiểu %1 KB trống để cài đặt, nhưng ổ đĩa chỉ còn %2 KB.%n%nBạn vẫn muốn tiếp tục chứ?
DirExistsTitle=Thư mục đã tồn tại
DirExists=Thư mục:%n%n%1%n%nđã tồn tại (nếu đang nâng cấp bản mới, dữ liệu cũ sẽ được giữ nguyên). Tiếp tục cài vào thư mục này?
DirDoesntExistTitle=Thư mục chưa tồn tại
DirDoesntExist=Thư mục:%n%n%1%n%nchưa tồn tại. Bạn có muốn tạo mới thư mục này không?

WizardSelectTasks=Tuỳ chọn sau khi cài đặt
SelectTasksDesc=Chọn các thiết lập bổ sung bạn muốn bật:
SelectTasksLabel2=Đánh dấu vào các tuỳ chọn bên dưới cho [name], rồi bấm Tiếp tục.

WizardReady=Sẵn sàng cài đặt
ReadyLabel1=Mọi thiết lập đã hoàn tất để cài đặt [name] lên máy tính của bạn.
ReadyLabel2a=Bấm Cài đặt ngay để bắt đầu, hoặc bấm Quay lại nếu muốn thay đổi thiết lập.
ReadyLabel2b=Bấm Cài đặt ngay để bắt đầu.
ReadyMemoDir=Thư mục cài đặt:
ReadyMemoTasks=Tuỳ chọn bổ sung:

WizardPreparing=Đang chuẩn bị cài đặt
PreparingDesc=Đang chuẩn bị cài đặt [name] vào máy tính của bạn.
ApplicationsFound=Các ứng dụng sau đang sử dụng tệp cần cập nhật. Trình cài đặt sẽ tự đóng các ứng dụng này trước khi tiếp tục.
CloseApplications=&Tự động đóng ứng dụng đang chạy
DontCloseApplications=&Không tự động đóng
ErrorCloseApplications=Không thể tự đóng toàn bộ ứng dụng. Vui lòng đóng DriveFlow thủ công rồi bấm Tiếp tục.

WizardInstalling=Đang cài đặt DriveFlow
InstallingLabel=Vui lòng chờ trong giây lát trong khi cài đặt [name] vào máy tính của bạn.
StatusClosingApplications=Đang đóng phiên bản cũ...
StatusCreateDirs=Đang tạo thư mục...
StatusExtractFiles=Đang giải nén tệp ứng dụng...
StatusCreateIcons=Đang tạo biểu tượng lối tắt...
StatusCreateRegistryEntries=Đang thiết lập tự khởi động...
StatusSavingUninstall=Đang lưu thông tin gỡ cài đặt...
StatusRunProgram=Đang hoàn tất cài đặt...
StatusRollback=Đang khôi phục trạng thái trước...

FinishedHeadingLabel=Cài đặt [name] thành công!
FinishedLabelNoIcons=Đã hoàn tất cài đặt [name] trên máy tính của bạn.
FinishedLabel=Đã hoàn tất cài đặt [name] trên máy tính của bạn. Bạn có thể mở app ngay hoặc khởi động từ biểu tượng ngoài màn hình nền.
ClickFinish=Bấm Hoàn tất để đóng trình cài đặt.

SetupAborted=Quá trình cài đặt đã bị dừng.%n%nVui lòng thử lại hoặc kiểm tra quyền ghi thư mục.
ConfirmUninstall=Bạn có chắc chắn muốn gỡ bỏ hoàn toàn %1 khỏi máy tính không?
UninstallStatusLabel=Đang gỡ bỏ %1 khỏi máy tính của bạn...
UninstalledAll=Đã gỡ bỏ hoàn toàn %1 khỏi máy tính của bạn.
UninstalledMost=Đã gỡ cài đặt %1.%n%nMột số tệp cấu hình cá nhân vẫn được giữ lại và có thể xoá thủ công nếu muốn.

[Tasks]
Name: "desktopicon"; Description: "Tạo biểu tượng DriveFlow ngoài màn hình nền (Desktop)"; GroupDescription: "Tuỳ chọn bổ sung:"
Name: "autostart"; Description: "Tự khởi động ẩn cùng Windows (chạy gọn dưới khay hệ thống)"; GroupDescription: "Tuỳ chọn bổ sung:"

[Files]
Source: "{#MyAppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\DriveFlow"; Filename: "{app}\DriveFlow.exe"; AppUserModelID: "PhotoDrive.Gallery"
Name: "{autoprograms}\Trang chủ DriveFlow"; Filename: "https://hoangdiep99.github.io/DriveFlow/"
Name: "{autoprograms}\Gỡ cài đặt DriveFlow"; Filename: "{uninstallexe}"
Name: "{autodesktop}\DriveFlow"; Filename: "{app}\DriveFlow.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "DriveFlow"; ValueData: """{app}\DriveFlow.exe"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\DriveFlow.exe"; Description: "Mở DriveFlow ngay sau khi hoàn tất"; Flags: nowait postinstall skipifsilent
Filename: "{app}\DriveFlow.exe"; Flags: nowait; Check: WizardSilent

[Code]
var
  WebsiteLinkLabel: TNewStaticText;

procedure WebsiteLinkClick(Sender: TObject);
var
  ErrorCode: Integer;
begin
  ShellExec('open', 'https://hoangdiep99.github.io/DriveFlow/', '', '', SW_SHOWNORMAL, ewNoWait, ErrorCode);
end;

procedure InitializeWizard;
begin
  WebsiteLinkLabel := TNewStaticText.Create(WizardForm);
  WebsiteLinkLabel.Parent := WizardForm;
  WebsiteLinkLabel.Caption := 'Trang chủ: hoangdiep99.github.io/DriveFlow';
  WebsiteLinkLabel.Font.Style := [fsUnderline];
  WebsiteLinkLabel.Font.Color := clHotLight;
  WebsiteLinkLabel.Cursor := crHand;
  WebsiteLinkLabel.Left := ScaleX(16);
  WebsiteLinkLabel.Top := WizardForm.CancelButton.Top + ScaleY(6);
  WebsiteLinkLabel.OnClick := @WebsiteLinkClick;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
begin
  Result := '';
  { Give running DriveFlow a short grace period to exit cleanly, then ensure no lock remains }
  Sleep(500);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM DriveFlow.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Sleep(350);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    if not WizardIsTaskSelected('autostart') then
    begin
      RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'DriveFlow');
    end;
  end;
end;
