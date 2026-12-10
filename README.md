<div align="center">

<img src="assets/icon.png" alt="DriveFlow Logo" width="96" />

# DriveFlow

**Ứng dụng tải xuống & quản lý Google Drive tốc độ cao cho Windows và macOS**
Giữ nguyên cấu trúc thư mục · Không chia file ZIP · Không sót file · Explorer 2 khung tải lên & quản lý trực quan

<!-- Thống kê lượt tải tự động từ GitHub Releases -->
[![Phiên bản mới nhất](https://img.shields.io/github/v/release/hoangdiep99/DriveFlow?style=for-the-badge&label=Phi%C3%AAn%20b%E1%BA%A3n&color=6366f1&cacheSeconds=300)](https://github.com/hoangdiep99/DriveFlow/releases/latest)
[![Tổng lượt tải](https://img.shields.io/github/downloads/hoangdiep99/DriveFlow/total?style=for-the-badge&label=T%E1%BB%95ng%20l%C6%B0%E1%BB%A3t%20t%E1%BA%A3i&color=10b981&cacheSeconds=300)](https://github.com/hoangdiep99/DriveFlow/releases)
[![Lượt tải bản mới nhất](https://img.shields.io/github/downloads/hoangdiep99/DriveFlow/latest/total?style=for-the-badge&label=B%E1%BA%A3n%20m%E1%BB%9Bi%20nh%E1%BA%A5t&color=38bdf8&cacheSeconds=300)](https://github.com/hoangdiep99/DriveFlow/releases/latest)

</div>

---

## 📥 Tải về & Thống kê lượt tải theo hệ điều hành

| Hệ điều hành | File tải về | Lượt tải |
| :--- | :--- | :---: |
| **Windows 10 / 11 (64-bit)** | [⬇️ DriveFlow.exe](https://github.com/hoangdiep99/DriveFlow/releases/latest/download/DriveFlow.exe) | ![Windows Downloads](https://img.shields.io/github/downloads/hoangdiep99/DriveFlow/latest/DriveFlow.exe?style=flat-square&label=Windows&color=6366f1&cacheSeconds=300) |
| **macOS Apple Silicon (M1/M2/M3/M4)** | [⬇️ DriveFlow-macOS-arm64.dmg](https://github.com/hoangdiep99/DriveFlow/releases/latest/download/DriveFlow-macOS-arm64.dmg) | ![macOS ARM64 Downloads](https://img.shields.io/github/downloads/hoangdiep99/DriveFlow/latest/DriveFlow-macOS-arm64.dmg?style=flat-square&label=Mac%20M1-M4&color=38bdf8&cacheSeconds=300) |
| **macOS Intel (x86_64)** | [⬇️ DriveFlow-macOS-x86_64.dmg](https://github.com/hoangdiep99/DriveFlow/releases/latest/download/DriveFlow-macOS-x86_64.dmg) | ![macOS Intel Downloads](https://img.shields.io/github/downloads/hoangdiep99/DriveFlow/latest/DriveFlow-macOS-x86_64.dmg?style=flat-square&label=Mac%20Intel&color=8b5cf6&cacheSeconds=300) |

> Xem toàn bộ lịch sử phiên bản và lượt tải chi tiết từng file tại trang [Releases](https://github.com/hoangdiep99/DriveFlow/releases).

---

## ✨ Tính năng nổi bật

### 1. Tải xuống Google Drive không chia folder, không sót file
- **Giữ nguyên cấu trúc thư mục:** Duyệt đệ quy toàn bộ thư mục con, tạo đúng cây thư mục trên máy tính thay vì nén `.zip` chia nhỏ 2 GB như trình duyệt web.
- **Không sót file:** Phân trang đầy đủ (`pageSize=1000`, hỗ trợ *Shared Drives* & *Shortcut*), tự động đánh số file trùng tên thành `... (1)`, kiểm tra kích thước & toàn vẹn **MD5**, tự thử lại khi gặp lỗi mạng / `429` / `5xx` và tự làm mới OAuth token khi gặp `401` lúc chạy qua đêm.
- **Tốc độ thông minh & Huỷ tức thì:** Tự đo băng thông mạng và chừa sẵn % băng thông (mặc định 20%) cho các ứng dụng khác; hỗ trợ **Tạm dừng / Tiếp tục (HTTP Range Resume)** giữ file `.part` và **Huỷ tức thì**.
- **Xem trước & Lọc file:** Xem tổng số file/dung lượng và lọc theo đuôi (`.jpg`, `.raw`, `.mp4`...) trước khi tải; hỗ trợ **Smart Sync** (chỉ tải file mới/thay đổi).
- **Tiện ích chạy nền:** Tự bắt link Google Drive từ Clipboard, lưu lịch sử các thư mục `LƯU VÀO`, thu nhỏ xuống **System Tray** (Windows) / **Dock** (macOS), tự **Ngủ máy (Sleep)** hoặc **Tắt máy** sau khi hoàn tất hàng đợi.

### 2. Quản lý & Tải lên Drive dạng Explorer 2 khung
- **Cây thư mục bên trái + Khung hiển thị bên phải:** Hiển thị dung lượng Drive còn trống, tự đồng bộ khi đổi tài khoản hoặc khi tạo/xoá/tải lên.
- **8 chế độ hiển thị & Sắp xếp chuẩn Windows 11:** *Extra large / Large / Medium / Small icons, List, Details, Tiles, Content*; sắp xếp theo *Tên, Ngày sửa, Loại, Kích thước*.
- **Xem Thumbnail & Phóng to ảnh:** Xem trước hình thu nhỏ của ảnh/video và double-click để xem phóng to ngay trong app.
- **Tải lên đa luồng (Resumable Upload):** Kéo thả trực tiếp file hoặc cả thư mục từ máy tính (hoặc copy trong Windows Explorer / macOS Finder rồi dán `Ctrl+V` / `⌘V` vào app) để tải lên giữ nguyên cây thư mục, hỗ trợ Tạm dừng / Tiếp tục và giới hạn băng thông.
- **Quản lý nhanh:** Tạo thư mục, đổi tên, chuyển vào thùng rác và **🔗 Lấy link share** (tự bật chia sẻ công khai & copy sẵn vào clipboard).

---

## 🔐 Hướng dẫn đăng nhập Google Drive lần đầu (3 bước)

Khi bấm **Kết nối Google Drive** trong mục **Tuỳ chọn**, nếu trình duyệt hiện cảnh báo *"Google chưa xác minh ứng dụng này"*, bạn làm theo đúng 3 bước sau (chỉ cần làm **1 lần duy nhất**, các lần mở sau app tự động kết nối):

1. Bấm **Nâng cao** (*Advanced*).
2. Bấm **Đi tới DriveMaster Pro (không an toàn)**.
3. Bấm **Tiếp tục** (*Continue*) để cấp quyền cho DriveFlow.

![Hướng dẫn đăng nhập Google Drive 3 bước](assets/huong_dan_dang_nhap.png)

> **Lưu ý trên macOS khi mở app lần đầu:** Kéo `DriveFlow.app` từ file `.dmg` vào thư mục **Applications**. Nếu macOS cảnh báo nhà phát triển chưa xác minh, bấm chuột phải vào `DriveFlow.app` → chọn **Open** (hoặc mở Terminal chạy `xattr -cr /Applications/DriveFlow.app`).

---

## ⌨️ Phím tắt trong tab Explorer & Tải lên

| Phím tắt (Win / Mac) | Chức năng |
| :--- | :--- |
| `Ctrl+C` / `⌘C` | Sao chép mục đang chọn trên Drive |
| `Ctrl+X` / `⌘X` | Cắt (di chuyển) mục đang chọn trên Drive |
| `Ctrl+V` / `⌘V` | Dán trên Drive — hoặc **tải lên ngay** file/thư mục vừa copy từ Windows Explorer / Finder |
| `Ctrl+A` / `⌘A` | Chọn tất cả mục trong thư mục hiện tại |
| `F2` | Đổi tên mục đang chọn |
| `Delete` | Chuyển các mục đang chọn vào thùng rác Drive |
| `F5` | Làm mới cả Cây thư mục và Khung thư mục |
| `Esc` | Bỏ chọn / Huỷ lệnh cắt |

---

## 🛠 Tự chạy hoặc đóng gói từ mã nguồn

```bash
pip install -r requirements.txt
python main.py
```

- Đóng gói Windows: chạy `build\build_win.bat` → xuất ra `dist\DriveFlow.exe`.
- Đóng gói macOS: chạy `./build/build_mac.sh` → xuất ra `dist/DriveFlow.app` và `dist/DriveFlow-macOS-<arch>.dmg` (xem thêm [README_MAC.md](README_MAC.md)).
- Chạy unit tests: `python -m pytest -v`.
