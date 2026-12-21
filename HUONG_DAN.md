# Hướng dẫn sử dụng nhanh DriveFlow

**Trang tải chính thức (Windows & macOS — miễn phí 100%):**  
https://github.com/monet88/photodrive/releases  

---

## 1. Cài đặt & Đăng nhập lần đầu
- **Windows:** Tải **`DriveFlow-Setup.exe`** → bấm **Next → Install**. Bộ cài tự tạo lối tắt ngoài màn hình nền và bật sẵn chế độ chạy ẩn cùng Windows (dưới khay hệ thống).
- **macOS (khuyên dùng — 1 lệnh, không bị Gatekeeper chặn):** Mở Terminal và chạy:
  ```bash
  curl -fsSL https://raw.githubusercontent.com/monet88/photodrive/main/install.sh | bash
  ```
  Hoặc cài qua Homebrew: `brew tap monet88/photodrive https://github.com/monet88/photodrive && brew install --cask driveflow`.
  *(Nếu tải file `.dmg` thủ công: chọn `arm64` cho M1–M4 hoặc `x86_64` cho Intel → kéo **DriveFlow** vào **Applications**. Khi macOS 15+ chặn mở lần đầu, bấm **Xong** → **Cài đặt hệ thống → Quyền riêng tư & Bảo mật → Mở dù sao**, hoặc chạy `xattr -cr /Applications/DriveFlow.app`.)*
- **Kết nối Google Drive (chỉ làm 1 lần duy nhất):**
  1. Bấm nút **Chế độ Link công khai** (góc trên bên phải) → **Kết nối Google Drive**.
  2. Chọn tài khoản Gmail. Khi hiện màn hình Google chưa xác minh, bấm **Nâng cao (Advanced)** → **Đi tới DriveFlow (không an toàn)** → **Tiếp tục**.
  3. Từ các lần sau app tự đăng nhập — tải/up được cả file riêng tư và thư mục hàng nghìn ảnh không sót file.

---

## 2. Tải xuống từ Google Drive (Tab `↓ Tải xuống từ Drive`)
1. Chọn thư mục lưu trên máy ở mục **Lưu vào**.
2. Dán 1 hoặc nhiều link thư mục / file Drive (hoặc bật **Bắt Clipboard** để cứ copy link Drive là app tự bắt).
3. Bấm **+ Thêm & tải** để tải ngay, hoặc **Xem trước** nếu muốn lọc theo đuôi file (`.NEF`, `.CR3`, `.JPG`, `.MP4`...).

**Tính năng nổi bật:**
- Tải nguyên cấu trúc thư mục con, không bị nén tách file `.zip 2GB`.
- File lớn (`≥ 32 MB`) tự động tải đa luồng 4–8 kết nối song song; rớt mạng hoặc **Tạm dừng** giữ nguyên tiến độ `.part` để tải nối tiếp.
- Kiểm tra toàn vẹn **MD5**, hỗ trợ **Smart Sync** (chỉ tải file mới) và hẹn giờ **Ngủ / Tắt máy** sau khi tải xong.

---

## 3. Tải lên & Quản lý Drive (Tab `↑ Tải lên & Quản lý Drive`)
- Giao diện Explorer 2 khung: bên trái là **Cây thư mục** (*Drive của tôi, Được chia sẻ với tôi, Bộ nhớ dùng chung, Thùng rác*), bên phải có **ảnh xem trước (Thumbnail)**.
- **Tự nhớ thư mục mở lần cuối** — lần sau mở lại vào đúng chỗ đang làm việc.
- **3 cách tải file / thư mục lên nhanh:**
  1. **Kéo thả** file hoặc cả thư mục từ máy tính vào khung bên phải.
  2. **Copy – Paste:** `Ctrl+C` (`⌘C`) trên máy tính → bấm vào cửa sổ DriveFlow nhấn `Ctrl+V` (`⌘V`).
  3. Bấm nút **↑ Tải file lên** hoặc **📁 Tải thư mục lên**.
- Bấm **🔗 Lấy link share thư mục này** (hoặc chuột phải) để bật chia sẻ & copy link trong 1 chạm.
- Kéo thanh ngang hoặc bấm **⤢ Mở rộng** để xem rõ danh sách tải lên, tốc độ, thời gian còn lại và giờ dự kiến xong. Tiến độ tải lên được tự động lưu — lỡ tắt máy/cúp điện, mở lại chỉ cần bấm **Tiếp tục** để tải nốt phần còn thiếu.

---

## 4. Dọn dẹp & Dung lượng Drive (Tab `🧹 Dọn dẹp & Dung lượng`)
- Bấm **🔍 Quét dung lượng Drive** để phân tích trực tiếp trên đám mây (không tốn băng thông tải về):
  - **File trùng lặp (MD5):** Gom nhóm các file giống hệt nhau, tự đánh dấu giữ lại bản gốc và nút **⚡ Chọn tự động bản thừa** để đẩy vào Thùng rác an toàn trong 1 chạm.
  - **File nặng nhất & Thư mục nặng nhất:** Tìm nhanh những file/thư mục đang ngốn nhiều GB nhất hoặc dọn sạch Thùng rác giải phóng dung lượng ngay.

---

## 5. Phím tắt & Mẹo dùng
- **Phím tắt Explorer:** `Ctrl/⌘ + C` (Sao chép), `Ctrl/⌘ + X` (Cắt), `Ctrl/⌘ + V` (Dán / Tải lên), `Ctrl/⌘ + A` (Chọn hết), `F2` (Đổi tên), `Delete` (Xoá), `F5` (Làm mới).
- **Cài đặt tốc độ:** Vào **Tuỳ chọn** để chỉnh số luồng, giới hạn tốc độ hoặc bật **Tự động** (tự chừa 20% mạng cho ứng dụng khác).
- **Chạy ẩn & Tự cập nhật (Windows):** Bấm dấu `X` app thu gọn xuống khay hệ thống (chuột phải icon khay → **Thoát hoàn toàn** để tắt hẳn). Khi có bản mới, bấm **⚡ Cập nhật ngay** trên thanh thông báo để app tự tải, tự cài và tự mở lại.
