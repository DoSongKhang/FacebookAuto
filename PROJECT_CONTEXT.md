# HỒ SƠ DỰ ÁN: TỰ ĐỘNG HÓA ĐĂNG BÀI FACEBOOK (FACEBOOK AUTO-POSTER)

Tài liệu này tổng hợp toàn bộ ngữ cảnh, kiến trúc kỹ thuật, thông số cấu hình và các bước đã triển khai thành công, phục vụ cho các thử nghiệm và phát triển tiếp theo trên Antigravity / AI Agent.

---

## 1. Tổng quan & Bản chất Kỹ thuật
* **Mục tiêu:** Xây dựng hệ thống tự động hoá sản xuất nội dung và đăng bài theo lịch hẹn lên Facebook mà không cần thao tác tay, máy tính không cần bật 24/7.
* **Cơ chế hoạt động:** 
  * Sử dụng **Meta Graph API (Chính quy 100%)** với Fanpage thay vì can thiệp trang cá nhân (tránh rủi ro quét checkpoint tài khoản).
  * Lên lịch trực tiếp lên máy chủ Meta bằng tham số `published=false` và `scheduled_publish_time` (Unix timestamp).
  * Meta lưu bài vào hàng đợi và tự động xuất bản công khai cho toàn bộ người theo dõi đúng giờ hẹn.

---

## 2. Thông số Cấu hình Hệ thống (Infrastructure & Credentials)

| Mục | Chi tiết cấu hình | Ghi chú |
| :--- | :--- | :--- |
| **Thư mục dự án** | `/home/kane/Documents/TestFacebook` | Chứa môi trường ảo `.venv` và mã nguồn |
| **Tên Fanpage** | `Auto Bot Test` | Trang đích nhận bài đăng |
| **Page ID** | `1431210013415131` | Định danh Trang trên Graph API |
| **Tên Meta App** | `My Auto Bot` | Ứng dụng trung gian cấp quyền gọi API |
| **App ID** | `4533835583534625` | ID ứng dụng nhà phát triển |
| **Quyền hạn (Permissions)** | `pages_show_list`<br>`pages_read_engagement`<br>`pages_manage_posts` | Cấp trong trường hợp sử dụng *"Quản lý mọi thứ trên Trang"* |
| **Trạng thái App** | **Live Mode (Đã đăng)** | Đã điền Privacy Policy, bài viết hiển thị công khai cho mọi người |
| **Phiên bản API** | `v27.0` (hoặc `v19.0`+) | Endpoint: `https://graph.facebook.com/v27.0/{PAGE_ID}/feed` |

---

## 3. Các Quy tắc Kỹ thuật Quan trọng Cần Nhớ

1. **Quy tắc thời gian hẹn giờ (`scheduled_publish_time`):**
   * Thời gian xuất bản phải cách thời điểm gọi API **tối thiểu 10 phút** và **tối đa 75 ngày**.
   * Thời gian phải được truyền dưới dạng số nguyên **Unix Timestamp (giây)**.
2. **Quy tắc giới hạn tốc độ (Rate Limit):**
   * Meta cấp hạn mức gọi API trượt theo chu kỳ 1 giờ (khoảng 200 lệnh/người dùng/giờ).
   * Giữa các lượt đăng bài liên tiếp nên thêm `time.sleep(1)` (và nghỉ 0.5 giây giữa các ảnh trong cùng một bài) để đảm bảo gửi từ tốn, an toàn.
   * Nếu chạm 100% hạn mức: Hệ thống chỉ tạm từ chối nhận bài mới, không bị khóa nick, sau 30-60 phút hạn mức tự động hồi phục về 0%.
3. **Vòng đời Token & Đổi sang Long-Lived Page Token (Không hết hạn):**
   * Token lấy trực tiếp từ *Graph API Explorer* chỉ sống 1–2 tiếng.
   * Quy trình chuẩn 3 bước qua `auth_token.py`:
     1. Lấy **Short-Lived User Token** (chú ý chọn *User Token*, không chọn *Page Token*).
     2. Gọi `GET /oauth/access_token` (`grant_type=fb_exchange_token`) với `APP_ID` + `APP_SECRET` để đổi sang **Long-Lived User Token (~60 ngày)**.
     3. Gọi `GET /me/accounts` lấy **Page Access Token** và xác nhận qua `GET /debug_token` (`expires_at == 0` tức là không hết hạn theo thời gian).
   * Token được lưu an toàn vào `.env` (quyền `0600`, không commit lên Git). Lưu ý: token vẫn có thể mất hiệu lực nếu đổi mật khẩu Facebook, gỡ quyền App hoặc mất quyền Admin Fanpage (lúc đó API báo `Error 190`).
4. **Quy tắc đăng kèm ảnh hẹn giờ (Upload 2 bước):**
   * **Không** gửi `scheduled_publish_time` trực tiếp vào `/{PAGE_ID}/photos` (dễ gặp lỗi `OAuthException code 1` trên API mới / New Pages Experience).
   * Thay vào đó dùng quy trình 2 bước ổn định:
     1. Upload từng ảnh (qua `url` hoặc file `source`) tới `POST /{PAGE_ID}/photos` với `published=false` để lấy `media_fbid`.
     2. Lên lịch bài viết tại `POST /{PAGE_ID}/feed` với `published=false`, `scheduled_publish_time` và `attached_media[i] = {"media_fbid": "..."}`.

---

## 4. Kiến trúc Mã nguồn & Cách Vận hành Tự động

Các tệp trong `/home/kane/Documents/TestFacebook`:

* [fb_client.py](file:///home/kane/Documents/TestFacebook/fb_client.py): Thư viện dùng chung (đọc/ghi `.env` quyền `0600`, che token khi log, các hàm gọi Meta OAuth, `/me/accounts`, `/debug_token`, `/photos`, `/feed`).
* [auth_token.py](file:///home/kane/Documents/TestFacebook/auth_token.py): Script CLI tự động hóa lấy/đổi Long-Lived Page Access Token và kiểm tra sức khỏe token:
  * Chế độ `--exchange`: Nhập User Token ngắn hạn 1 lần đầu → tự đổi sang Page Token không hết hạn → lưu `.env`.
  * Chế độ `--oauth`: Mở trình duyệt Facebook Login với callback `http://localhost:8765/callback` để nhận code tự động.
  * Chế độ `--check`: Kiểm tra trạng thái token (`is_valid`, `expires_at == 0`, `scopes`).
* [schedule_posts.py](file:///home/kane/Documents/TestFacebook/schedule_posts.py): Script lên lịch hàng loạt từ file CSV (`utf-8-sig`), hỗ trợ:
  * Thời gian tương đối (`+15m`, `+2h`, `+1d`) hoặc tuyệt đối (`YYYY-MM-DD HH:MM`, ISO 8601).
  * Bài chữ, ảnh URL, ảnh local hoặc nhiều ảnh phân tách bằng dấu `|`.
  * Chế độ `--dry-run` kiểm tra toàn bộ dữ liệu trước khi gửi thật.
  * Ghi checkpoint trực tiếp vào cột `status`, `post_id`, `error` của file CSV sau từng bài để chạy lại không bị trùng bài.
* [posts_sample.csv](file:///home/kane/Documents/TestFacebook/posts_sample.csv) & [assets/sample_post.png](file:///home/kane/Documents/TestFacebook/assets/sample_post.png): Bộ dữ liệu mẫu (bài text, bài ảnh local, bài ảnh URL) để kiểm thử.
* [fb_post.py](file:///home/kane/Documents/TestFacebook/fb_post.py): Script thử nghiệm ban đầu (đã bỏ token hardcode, đọc cấu hình từ `.env`).
* [.env.example](file:///home/kane/Documents/TestFacebook/.env.example) & [.gitignore](file:///home/kane/Documents/TestFacebook/.gitignore): Mẫu cấu hình và quy tắc chặn lộ `.env`.

### Lệnh thao tác nhanh

```bash
# 1. Thiết lập Long-Lived Page Access Token (1 lần duy nhất)
.venv/bin/python auth_token.py --exchange
# (Hoặc qua trình duyệt localhost nếu đã thêm http://localhost:8765/callback vào Valid OAuth Redirect URIs)
.venv/bin/python auth_token.py --oauth

# 2. Kiểm tra sức khỏe token bất kỳ lúc nào
.venv/bin/python auth_token.py --check

# 3. Kiểm tra thử kế hoạch đăng từ CSV (không gọi API đăng bài, không sửa CSV)
.venv/bin/python schedule_posts.py posts_sample.csv --dry-run

# 4. Chạy lên lịch thật hàng loạt
.venv/bin/python schedule_posts.py posts_sample.csv

# 5. Chạy bộ kiểm thử tự động (unit tests)
.venv/bin/python -m unittest discover -s tests -v
```

---

## 5. Lộ trình Triển khai Tiếp theo (Next Steps)

1. ~~**Thiết lập Long-lived Page Access Token:**~~ Đã hoàn thành qua `auth_token.py`.
2. ~~**Đọc dữ liệu từ CSV & Đăng kèm hình ảnh:**~~ Đã hoàn thành qua `schedule_posts.py` (hỗ trợ CSV, text, ảnh URL & ảnh local nhiều ảnh).
3. **Mở rộng nguồn dữ liệu & media:**
   * Đọc trực tiếp từ Google Sheets hoặc file Excel (`.xlsx`).
   * Hỗ trợ đăng Video lên lịch qua endpoint `/videos`.
4. **Đóng gói thành Antigravity Agent Skill:**
   * Tạo skill `facebook-content-scheduler` trong Antigravity để có thể ra lệnh bằng văn bản tự nhiên: *"Hãy lên lịch 7 bài tuần này từ file plan.csv"*.
