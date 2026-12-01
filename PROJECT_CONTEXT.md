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
   * Thời gian xuất bản phải cách thời điểm gọi API **tối thiểu 10 phút**.
   * Giới hạn tối đa: **75 ngày** đối với bài `text` / `photo`, và **29 ngày** đối với `video` / `reel`.
   * Thời gian phải được truyền dưới dạng số nguyên **Unix Timestamp (giây)**.
2. **Quy tắc giới hạn tốc độ (Rate Limit):**
   * Meta cấp hạn mức gọi API trượt theo chu kỳ 1 giờ (khoảng 200 lệnh/người dùng/giờ), và tối đa **30 Reels / 24 giờ / Fanpage** qua Reels Publishing API.
   * Giữa các lượt đăng bài liên tiếp nên thêm `time.sleep(1)` (và nghỉ 0.5 giây giữa các ảnh trong cùng một bài) để đảm bảo gửi từ tốn, an toàn.
   * Nếu chạm 100% hạn mức: Hệ thống chỉ tạm từ chối nhận bài mới, không bị khóa nick, sau 30-60 phút hạn mức tự động hồi phục về 0%.
3. **Vòng đời Token & Đổi sang Long-Lived Page Token (Không hết hạn):**
   * Token lấy trực tiếp từ *Graph API Explorer* chỉ sống 1–2 tiếng.
   * Quy trình chuẩn 3 bước qua `auth_token.py`:
     1. Lấy **Short-Lived User Token** (chú ý chọn *User Token*, không chọn *Page Token*).
     2. Gọi `GET /oauth/access_token` (`grant_type=fb_exchange_token`) với `APP_ID` + `APP_SECRET` để đổi sang **Long-Lived User Token (~60 ngày)**.
     3. Gọi `GET /me/accounts` lấy **Page Access Token** và xác nhận qua `GET /debug_token` (`expires_at == 0` tức là không hết hạn theo thời gian).
   * Token được lưu an toàn vào `.env` (quyền `0600`, không commit lên Git). Lưu ý: token vẫn có thể mất hiệu lực nếu đổi mật khẩu Facebook, gỡ quyền App hoặc mất quyền Admin Fanpage (lúc đó API báo `Error 190`).
4. **Quy tắc đăng kèm ảnh, Video và Reels hẹn giờ:**
   * **Ảnh (`photo`, Upload 2 bước):** Không gửi `scheduled_publish_time` trực tiếp vào `/{PAGE_ID}/photos` (dễ lỗi `OAuthException code 1`). Upload ảnh lên `POST /{PAGE_ID}/photos` với `published=false` để lấy `media_fbid`, rồi lên lịch qua `POST /{PAGE_ID}/feed` với `attached_media[i]`.
   * **Video thường (`video`):** Upload qua `POST https://graph-video.facebook.com/{VERSION}/{PAGE_ID}/videos` với `published=false`, `scheduled_publish_time`, `title`, `description`, `source` (hoặc `file_url`) và tùy chọn `thumb`.
   * **Reels dọc (`reel`, Upload 3 bước):** Bắt buộc `.mp4` dọc `9:16`, thời lượng **3–90 giây**:
     1. `POST /{PAGE_ID}/video_reels` (`upload_phase=start`) → nhận `video_id` & `upload_url`.
     2. `POST upload_url` (`rupload.facebook.com`) với header bắt buộc `Authorization: OAuth {PAGE_ACCESS_TOKEN}`, `offset: 0`, `file_size`.
     3. `POST /{PAGE_ID}/video_reels` (`upload_phase=finish`, `video_state=SCHEDULED`, `scheduled_publish_time`, `description`).
5. **Hợp đồng dữ liệu 11 cột (Creator ↔ Bot Handoff):**
   * Cột chuẩn: `id, post_type, scheduled_time, title, message, media_links, thumbnail_link, target_page, status, post_id, error`.
   * Cổng duyệt `--only-ready`: chỉ các dòng có `status = ready` mới được đồng bộ/lên lịch; `draft`, `review`, `scheduled`, `cancelled` được bỏ qua tự động.

---

## 4. Kiến trúc Mã nguồn & Cách Vận hành Tự động

Các tệp trong `/home/kane/Documents/TestFacebook`:

* [fb_client.py](file:///home/kane/Documents/TestFacebook/fb_client.py): Thư viện dùng chung (đọc/ghi `.env` quyền `0600`, che token khi log, HTTP Keep-Alive session pooling, nhận diện magic-byte ảnh/video, Meta OAuth, `/me/accounts`, `/debug_token`, `/photos`, `/feed`, `/videos`, `/video_reels`, và phân tích metadata MP4 thuần Python).
* [auth_token.py](file:///home/kane/Documents/TestFacebook/auth_token.py): Script CLI tự động hóa lấy/đổi Long-Lived Page Access Token (`--exchange`, `--oauth`, `--check`).
* [schedule_posts.py](file:///home/kane/Documents/TestFacebook/schedule_posts.py): Script lên lịch hàng loạt từ CSV (`utf-8-sig`), hỗ trợ đủ 11 cột (`text`, `photo`, `video`, `reel`), upload đa ảnh song song giữ đúng thứ tự, tương thích ngược với CSV 7 cột cũ, có `--only-ready`, `--dry-run`, và ghi checkpoint `status/post_id/error` sau từng bài.
* [sync_google_hub.py](file:///home/kane/Documents/TestFacebook/sync_google_hub.py): Cầu nối tốc độ cao giữa **Google Drive (`Facebook_Content_Hub`) + Google Sheets (`00_Content_Calendar`)** và Meta (`--setup`, `--dry-run`, đồng bộ live): đọc phân trang gọn bằng `read-links` song song với kiểm tra Meta token, tải Drive 1 bước (nhận diện đuôi file qua magic bytes, bỏ qua `gdrive info`), tải đa media song song, ghi gộp `status/post_id/error` theo lô về Sheet và tự giữ nguyên ID số dài (`'`).
* [.agents/skills/facebook-content-scheduler/SKILL.md](file:///home/kane/Documents/TestFacebook/.agents/skills/facebook-content-scheduler/SKILL.md): Antigravity Agent Skill cho luồng Publisher (đồng bộ Google Hub, CSV, kiểm tra token, `--dry-run`, ghi ngược trạng thái).
* [fb_post.py](file:///home/kane/Documents/TestFacebook/fb_post.py): Script thử nghiệm ban đầu (đọc cấu hình từ `.env`).
* [.env.example](file:///home/kane/Documents/TestFacebook/.env.example) & [.gitignore](file:///home/kane/Documents/TestFacebook/.gitignore): Mẫu cấu hình (bao gồm `GOOGLE_*`) và quy tắc chặn lộ `.env` / `.cache/`.

### Lệnh thao tác nhanh

```bash
# 1. Thiết lập Long-Lived Page Access Token (1 lần duy nhất)
.venv/bin/python auth_token.py --exchange
.venv/bin/python auth_token.py --check

# 2. Khởi tạo thư mục Drive & Google Sheet bàn giao cho Creator (1 lần duy nhất)
.venv/bin/python sync_google_hub.py --setup

# 3. Kiểm tra thử dữ liệu từ Google Sheets + Drive (chưa đăng bài)
.venv/bin/python sync_google_hub.py --dry-run

# 4. Đồng bộ & lên lịch tất cả các dòng status='ready' từ Google Sheets
.venv/bin/python sync_google_hub.py

# 5. Hoặc lên lịch trực tiếp từ CSV nội bộ
.venv/bin/python schedule_posts.py <plan.csv> --dry-run
.venv/bin/python schedule_posts.py <plan.csv>

# 6. Chạy bộ kiểm thử tự động (unit tests)
.venv/bin/python -m unittest discover -s tests -v
```

---

## 5. Trạng thái Triển khai Hệ thống Hai Khâu (Creator Codex ↔ Publisher Antigravity)

1. ~~**Thiết lập Long-lived Page Access Token:**~~ Đã hoàn thành qua `auth_token.py`.
2. ~~**Đọc dữ liệu từ CSV & Đăng kèm hình ảnh:**~~ Đã hoàn thành qua `schedule_posts.py`.
3. ~~**Kết nối Google Sheets + Google Drive & Hỗ trợ Video / Reels:**~~ Đã hoàn thành qua `sync_google_hub.py` và `fb_client.py` (`Facebook_Content_Hub` ID `1rU45HtyRn4cV1sj-yLpNNgHnCfHzKxpt`, `00_Content_Calendar` ID `1Wnx2hUlbREcTLI3xtk-gCf4iFJnGGzbhhrTWmEpsQb8`).
4. ~~**Đóng gói Agent Skill cho Publisher (Antigravity):**~~ Đã hoàn thành tại [.agents/skills/facebook-content-scheduler/SKILL.md](file:///home/kane/Documents/TestFacebook/.agents/skills/facebook-content-scheduler/SKILL.md). Bộ `creator_handoff_kit` cho phía Creator (OpenAI Codex) đã được đóng gói và bàn giao riêng.
