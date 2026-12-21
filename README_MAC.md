# Hướng dẫn build DriveFlow cho macOS (.app & .dmg)

Mã nguồn **DriveFlow** đã tương thích sẵn với macOS (WKWebView gốc của macOS, phím tắt `⌘C / ⌘X / ⌘V / ⌘A`, dán file từ Finder vào Drive, hỗ trợ Retina HiDPI).

Vì Apple yêu cầu đóng gói `.app`/`.dmg` trên môi trường macOS, bạn có 2 cách cực nhanh:

## Cách 1: Build trực tiếp trên máy Mac (mất ~1 phút)
1. Copy thư mục `drive-downloader` sang máy Mac.
2. Mở **Terminal** trong thư mục đó và chạy:
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt pyinstaller
   chmod +x build/build_mac.sh
   ./build/build_mac.sh
   ```
3. File cài đặt tạo ra nằm tại:
   - `dist/DriveFlow.app`
   - `dist/DriveFlow-macOS-arm64.dmg` (Apple Silicon M1–M4) hoặc `dist/DriveFlow-macOS-x86_64.dmg` (Mac Intel)
   - Mở `.dmg` và kéo **DriveFlow.app** vào thư mục **Applications**.
   - Nếu mở thủ công trên macOS 15+ bị Gatekeeper chặn: bấm **Xong** → vào **Cài đặt hệ thống → Quyền riêng tư & Bảo mật → Mở dù sao (Open Anyway)**, hoặc chạy `xattr -cr /Applications/DriveFlow.app`.
   - Người dùng cuối có thể cài 1 lệnh (tự xóa quarantine): `curl -fsSL https://raw.githubusercontent.com/monet88/photodrive/main/install.sh | bash` hoặc `brew tap monet88/photodrive https://github.com/monet88/photodrive && brew install --cask driveflow`.

## Cách 2: Không cần máy Mac — Build tự động bằng GitHub Actions (miễn phí)
1. Đẩy thư mục dự án lên một **Private Repository** trên GitHub (nhớ đặt Private vì có file `credentials.json`).
2. Vào tab **Actions** → chọn **Build & Release DriveFlow (Windows & macOS)** → bấm **Run workflow**.
3. Đợi ~3 phút, tải về cả 3 bản cài đặt hoàn chỉnh ở mục **Artifacts**:
   - `DriveFlow-Windows-x64` (`DriveFlow.exe`)
   - `DriveFlow-macOS-arm64` (`.dmg` cho Mac M1/M2/M3/M4)
   - `DriveFlow-macOS-x86_64` (`.dmg` cho Mac Intel)

## Kiểm thử phát hành trên Mac thật (Bắt buộc)

Trước khi chốt bản phát hành `.dmg` trên macOS 14+, thực hiện đầy đủ 5 bước kiểm thử tại [docs/mac-release-smoke-test.md](docs/mac-release-smoke-test.md).
