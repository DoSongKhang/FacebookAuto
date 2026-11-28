"""Script test tối giản ban đầu (đọc cấu hình từ .env).

Ghi chú: Để lên lịch hàng loạt từ CSV kèm ảnh URL/local và --dry-run,
hãy sử dụng `schedule_posts.py` (khuyến nghị).
"""

import datetime
import sys
import time

from fb_client import (
    DEFAULT_API_VERSION,
    DEFAULT_PAGE_ID,
    MetaAPIError,
    load_env,
    schedule_page_post,
)

# 1. ĐỌC CẤU HÌNH TỪ FILE .env (KHÔNG HARDCODE TOKEN TRONG CODE)
env = load_env()
PAGE_ID = env.get("META_PAGE_ID", "").strip() or DEFAULT_PAGE_ID
PAGE_ACCESS_TOKEN = env.get("META_PAGE_ACCESS_TOKEN", "").strip()
API_VERSION = env.get("META_API_VERSION", "").strip() or DEFAULT_API_VERSION

if not PAGE_ACCESS_TOKEN:
    print("❌ Thiếu META_PAGE_ACCESS_TOKEN trong file .env.")
    print("👉 Hãy chạy trước: .venv/bin/python auth_token.py --exchange")
    sys.exit(1)

# 2. DANH SÁCH 5 BÀI VIẾT MẪU
posts = [
    "🚀 [Bài 1/5] Khởi động chuỗi bài viết tự động! Bạn đã biết cách làm việc hiệu quả với AI chưa?",
    "💡 [Bài 2/5] Mẹo số 1: Tự động hóa những việc lặp đi lặp lại để giải phóng thời gian sáng tạo.",
    "⚙️ [Bài 3/5] Mẹo số 2: Kết hợp AI Agent với API giúp bạn quản lý nội dung đa kênh dễ dàng.",
    "📊 [Bài 4/5] Mẹo số 3: Luôn lập lịch bài viết trước 1 tuần để giữ tương tác đều đặn trên Fanpage.",
    "🎯 [Bài 5/5] Hoàn thành chuỗi 5 bài test tự động! Cảm ơn mọi người đã theo dõi hệ thống bot.",
]

now = datetime.datetime.now().astimezone()
print(f"Bắt đầu lên lịch {len(posts)} bài viết lúc {now.strftime('%H:%M:%S')}...\n")

# 3. VÒNG LẶP HẸN GIỜ TỪNG BÀI (BÀI ĐẦU SAU 15 PHÚT, CÁC BÀI SAU CÁCH 5 PHÚT)
for index, content in enumerate(posts, start=1):
    minutes_ahead = 15 + (index - 1) * 5
    schedule_time = now + datetime.timedelta(minutes=minutes_ahead)
    unix_timestamp = int(schedule_time.timestamp())

    try:
        post_id = schedule_page_post(
            page_id=PAGE_ID,
            page_access_token=PAGE_ACCESS_TOKEN,
            message=content,
            scheduled_unix=unix_timestamp,
            api_version=API_VERSION,
        )
        print(f"✅ Đã lên lịch thành công Bài {index}/{len(posts)}:")
        print(f"   ⏰ Giờ xuất bản: {schedule_time.strftime('%H:%M:%S')}")
        print(f"   📌 ID: {post_id}\n")
    except MetaAPIError as exc:
        print(f"❌ Bài {index} thất bại. Lỗi: {exc}\n")
        if exc.is_token_expired:
            print("👉 Token hết hạn/bị thu hồi. Hãy chạy lại: .venv/bin/python auth_token.py --exchange")
            break

    time.sleep(1)

print("🎉 ĐÃ HOÀN TẤT LÊN LỊCH!")
