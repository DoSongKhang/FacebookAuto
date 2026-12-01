#!/usr/bin/env python3
"""Lên lịch đăng bài hàng loạt lên Facebook Fanpage từ file CSV (hỗ trợ text, ảnh, video và Reels)."""

from __future__ import annotations

import argparse
import csv
import datetime
import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import requests

from fb_client import (
    DEFAULT_API_VERSION,
    DEFAULT_ENV_PATH,
    DEFAULT_PAGE_ID,
    MAX_RECOMMENDED_VIDEO_BYTES,
    MAX_REEL_DURATION_SECONDS,
    MAX_SCHEDULE_SECONDS,
    MAX_VIDEO_SCHEDULE_SECONDS,
    MIN_REEL_DURATION_SECONDS,
    MIN_SCHEDULE_SECONDS,
    PROJECT_DIR,
    SUPPORTED_IMAGE_EXTENSIONS,
    SUPPORTED_REEL_EXTENSIONS,
    SUPPORTED_VIDEO_EXTENSIONS,
    VALID_POST_TYPES,
    MetaAPIError,
    inspect_mp4_metadata,
    is_http_url,
    load_env,
    mask_token,
    resolve_local_image,
    schedule_page_post,
    schedule_page_reel,
    schedule_page_video,
    upload_unpublished_photo,
    verify_page_token,
)

RELATIVE_TIME_RE = re.compile(r"^\+(\d+)([mhd])$", re.IGNORECASE)
TRACKING_COLUMNS = ("status", "post_id", "error")
ALWAYS_SKIP_STATUSES = {"draft", "review", "scheduled", "skipped", "cancelled"}


@dataclass
class PlannedRow:
    """Validated representation of a pending schedule row."""

    row_index: int
    row_id: str
    raw_row: dict[str, str]
    scheduled_dt: datetime.datetime | None
    scheduled_unix: int | None
    message: str
    images: list[str]
    post_type: str
    warnings: list[str]
    errors: list[str]
    post_kind: str = "text"
    title: str = ""
    thumbnail_link: str = ""
    target_page: str = ""


def parse_scheduled_time(
    raw: str,
    now: datetime.datetime | None = None,
    max_seconds: int = MAX_SCHEDULE_SECONDS,
) -> tuple[datetime.datetime, list[str]]:
    """Parse relative (+15m/+2h/+1d) or local/ISO datetime and validate Meta's schedule window."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Thiếu giá trị scheduled_time.")

    base_now = now or datetime.datetime.now().astimezone()
    if base_now.tzinfo is None:
        base_now = base_now.astimezone()
    local_tz = base_now.tzinfo

    match = RELATIVE_TIME_RE.match(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        if amount <= 0:
            raise ValueError(f"Thời gian tương đối phải > 0: '{text}'.")
        if unit == "m":
            dt = base_now + datetime.timedelta(minutes=amount)
        elif unit == "h":
            dt = base_now + datetime.timedelta(hours=amount)
        else:
            dt = base_now + datetime.timedelta(days=amount)
    else:
        dt = _parse_absolute_datetime(text, local_tz)

    delta_seconds = dt.timestamp() - base_now.timestamp()
    if delta_seconds < MIN_SCHEDULE_SECONDS:
        raise ValueError(
            f"Thời gian hẹn '{text}' ({dt.strftime('%Y-%m-%d %H:%M:%S')}) chỉ cách hiện tại "
            f"{int(delta_seconds)} giây; Meta yêu cầu tối thiểu 10 phút (600 giây)."
        )
    if delta_seconds > max_seconds:
        max_days = int(max_seconds // 86400)
        raise ValueError(
            f"Thời gian hẹn '{text}' ({dt.strftime('%Y-%m-%d %H:%M:%S')}) vượt quá giới hạn tối đa "
            f"{max_days} ngày của Meta."
        )

    warnings: list[str] = []
    if MIN_SCHEDULE_SECONDS <= delta_seconds < 660:
        warnings.append(
            "Thời gian hẹn sát mốc tối thiểu 10 phút (dưới 11 phút); có thể chạm lỗi nếu mạng chậm."
        )

    return dt, warnings


def _parse_absolute_datetime(text: str, local_tz: datetime.tzinfo | None) -> datetime.datetime:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            parsed = datetime.datetime.strptime(text, fmt)
            return parsed.replace(tzinfo=local_tz)
        except ValueError:
            continue

    if ":" not in text:
        raise ValueError(
            f"Định dạng scheduled_time không hợp lệ: '{text}'. "
            "Dùng +15m/+2h/+1d hoặc YYYY-MM-DD HH:MM."
        )

    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"Định dạng scheduled_time không hợp lệ: '{text}'. "
            "Dùng +15m/+2h/+1d, YYYY-MM-DD HH:MM, hoặc ISO 8601."
        ) from exc

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=local_tz)
    return parsed


def parse_images(raw: str) -> list[str]:
    """Split pipe-delimited media URLs or file paths into a cleaned list."""
    if not raw:
        return []
    return [item.strip() for item in raw.split("|") if item.strip()]


def validate_images(images: list[str], base_dir: Path) -> tuple[list[str], str]:
    """Validate image references and return (errors, human_readable_type_label)."""
    if not images:
        return [], "Text"

    errors: list[str] = []
    has_url = False
    has_local = False

    for ref in images:
        if is_http_url(ref):
            has_url = True
            continue

        has_local = True
        resolved = resolve_local_image(ref, base_dir)
        if not resolved.is_file():
            errors.append(f"Không tìm thấy file ảnh: {resolved}")
            continue
        if resolved.stat().st_size <= 0:
            errors.append(f"File ảnh bị rỗng (0 byte): {resolved}")
            continue
        if resolved.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            errors.append(
                f"Định dạng ảnh '{resolved.suffix}' không được hỗ trợ ({resolved.name})."
            )

    if has_url and has_local:
        label = f"Ảnh URL+Local ({len(images)})"
    elif has_url:
        label = f"Ảnh URL ({len(images)})"
    else:
        label = f"Ảnh local ({len(images)})"

    return errors, label


def validate_video_media(
    media_items: list[str],
    base_dir: Path,
    post_kind: str,
    thumbnail_link: str = "",
) -> tuple[list[str], list[str], str]:
    """Validate video or reel media plus optional thumbnail and MP4 constraints."""
    errors: list[str] = []
    warnings: list[str] = []
    kind_title = "Reel" if post_kind == "reel" else "Video"

    if len(media_items) != 1:
        errors.append(f"Bài loại '{post_kind}' yêu cầu đúng 1 file/URL video (hiện có {len(media_items)}).")
        return errors, warnings, kind_title

    ref = media_items[0]
    if is_http_url(ref):
        label = f"{kind_title} URL"
        if post_kind == "reel" and not ref.lower().split("?", 1)[0].endswith(".mp4"):
            warnings.append("URL Reel nên trỏ trực tiếp tới file .mp4 để tránh Meta từ chối.")
    else:
        label = f"{kind_title} local"
        resolved = resolve_local_image(ref, base_dir)
        allowed_exts = SUPPORTED_REEL_EXTENSIONS if post_kind == "reel" else SUPPORTED_VIDEO_EXTENSIONS
        if not resolved.is_file():
            errors.append(f"Không tìm thấy file {kind_title.lower()}: {resolved}")
        else:
            size_bytes = resolved.stat().st_size
            if size_bytes <= 0:
                errors.append(f"File {kind_title.lower()} bị rỗng (0 byte): {resolved}")
            if resolved.suffix.lower() not in allowed_exts:
                exts_str = ", ".join(sorted(allowed_exts))
                errors.append(
                    f"Định dạng '{resolved.suffix}' không hợp lệ cho {post_kind} (chỉ hỗ trợ {exts_str})."
                )
            if size_bytes > MAX_RECOMMENDED_VIDEO_BYTES:
                warnings.append(
                    f"Dung lượng video ({size_bytes / (1024 ** 3):.2f} GB) vượt mức khuyến nghị 1 GB."
                )

            if post_kind == "reel" and resolved.suffix.lower() == ".mp4" and size_bytes > 0:
                meta = inspect_mp4_metadata(resolved)
                duration = meta.get("duration")
                width = meta.get("width")
                height = meta.get("height")
                if duration is not None:
                    if duration < MIN_REEL_DURATION_SECONDS or duration > MAX_REEL_DURATION_SECONDS:
                        errors.append(
                            f"Thời lượng Reel ({duration:.1f}s) ngoài giới hạn API Meta "
                            f"({int(MIN_REEL_DURATION_SECONDS)}–{int(MAX_REEL_DURATION_SECONDS)} giây)."
                        )
                if width is not None and height is not None:
                    if height <= width:
                        errors.append(
                            f"Reel bắt buộc khung dọc 9:16 (kích thước hiện tại: {width}x{height})."
                        )
                    else:
                        ratio = width / height
                        target_ratio = 9.0 / 16.0
                        if abs(ratio - target_ratio) / target_ratio > 0.10:
                            warnings.append(
                                f"Tỷ lệ khung hình Reel ({width}x{height}) lệch hơn 10% so với chuẩn 9:16."
                            )
                        if width < 540 or height < 960:
                            warnings.append(
                                f"Độ phân giải Reel ({width}x{height}) thấp hơn mức khuyến nghị tối thiểu 540x960."
                            )

    thumb = (thumbnail_link or "").strip()
    if thumb:
        if post_kind == "reel":
            warnings.append("Meta /video_reels chưa hỗ trợ upload thumbnail riêng; thumbnail_link sẽ được bỏ qua.")
        elif is_http_url(thumb):
            warnings.append("Meta /videos chỉ nhận file ảnh local cho thumb; URL thumbnail sẽ bị bỏ qua.")
        else:
            thumb_errs, _ = validate_images([thumb], base_dir)
            errors.extend(thumb_errs)

    return errors, warnings, label


def resolve_target_page_id(raw_target_page: str, default_page_id: str) -> str:
    """Use explicit numeric Page ID when provided, otherwise fall back to default_page_id."""
    cleaned = (raw_target_page or "").strip()
    if cleaned.isdigit():
        return cleaned
    return default_page_id


def read_csv_rows(csv_path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read CSV with UTF-8 BOM support and verify required schema columns."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"File CSV '{csv_path}' không có dòng tiêu đề (header).")

        fieldnames = [name.strip() for name in reader.fieldnames if name is not None]
        if "scheduled_time" not in fieldnames:
            raise ValueError("File CSV thiếu cột bắt buộc 'scheduled_time'.")
        if not any(col in fieldnames for col in ("message", "images", "media_links")):
            raise ValueError(
                "File CSV phải có ít nhất một trong các cột 'message', 'media_links' hoặc 'images'."
            )

        rows: list[dict[str, str]] = []
        for idx, raw_row in enumerate(reader, start=2):
            if None in raw_row and raw_row[None]:
                raise ValueError(
                    f"Dòng {idx} trong CSV có dư cột so với header (kiểm tra dấu phẩy chưa đặt trong ngoặc kép)."
                )
            normalized = {col: (raw_row.get(col) or "") for col in fieldnames}
            rows.append(normalized)

    return fieldnames, rows


def write_csv_atomic(csv_path: Path, fieldnames: list[str], rows: list[dict[str, str]]) -> None:
    """Persist updated CSV status/post_id/error safely with UTF-8 BOM."""
    output_fields = list(fieldnames)
    for col in TRACKING_COLUMNS:
        if col not in output_fields:
            output_fields.append(col)

    fd, tmp_name = tempfile.mkstemp(prefix=".csv.", dir=str(csv_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=output_fields)
            writer.writeheader()
            for row in rows:
                writer.writerow({col: row.get(col, "") for col in output_fields})
        os.replace(tmp_path, csv_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def build_plan(
    rows: list[dict[str, str]],
    base_dir: Path,
    now: datetime.datetime,
    force: bool = False,
    only_ready: bool = False,
    row_numbers: list[int] | None = None,
) -> tuple[list[PlannedRow], int]:
    """Validate all pending rows before sending any write API request."""
    planned: list[PlannedRow] = []
    skipped_count = 0

    for idx, row in enumerate(rows, start=1):
        actual_row_num = row_numbers[idx - 1] if row_numbers and idx - 1 < len(row_numbers) else idx
        status = row.get("status", "").strip().lower()

        if not force:
            if only_ready:
                if status != "ready":
                    skipped_count += 1
                    continue
            elif status in ALWAYS_SKIP_STATUSES:
                skipped_count += 1
                continue

        row_id = row.get("id", "").strip() or f"row_{actual_row_num}"
        title = row.get("title", "").strip()
        message = row.get("message", "").strip()
        media_raw = row.get("media_links", "").strip() or row.get("images", "").strip()
        media_items = parse_images(media_raw)
        thumbnail_link = row.get("thumbnail_link", "").strip()
        target_page = row.get("target_page", "").strip()

        raw_kind = row.get("post_type", "").strip().lower()
        errors: list[str] = []
        warnings: list[str] = []

        if not raw_kind:
            post_kind = "photo" if media_items else "text"
        elif raw_kind in VALID_POST_TYPES:
            post_kind = raw_kind
        else:
            post_kind = raw_kind
            errors.append(
                f"Loại bài viết post_type='{raw_kind}' không hợp lệ (chỉ nhận: {', '.join(VALID_POST_TYPES)})."
            )

        if not message and not media_items:
            errors.append("Cần có ít nhất nội dung 'message' hoặc media trong cột 'media_links'/'images'.")

        max_seconds = (
            MAX_VIDEO_SCHEDULE_SECONDS if post_kind in {"video", "reel"} else MAX_SCHEDULE_SECONDS
        )
        scheduled_dt: datetime.datetime | None = None
        scheduled_unix: int | None = None
        try:
            scheduled_dt, time_warnings = parse_scheduled_time(
                row.get("scheduled_time", ""),
                now=now,
                max_seconds=max_seconds,
            )
            scheduled_unix = int(scheduled_dt.timestamp())
            warnings.extend(time_warnings)
        except ValueError as exc:
            errors.append(str(exc))

        post_label = post_kind.capitalize()
        if post_kind == "text":
            if media_items:
                errors.append("Bài loại 'text' không được đính kèm media; hãy đổi post_type sang 'photo', 'video' hoặc 'reel'.")
            post_label = "Text"
        elif post_kind == "photo":
            if not media_items:
                errors.append("Bài loại 'photo' bắt buộc phải có ít nhất 1 ảnh.")
                post_label = "Ảnh (0)"
            else:
                img_errors, post_label = validate_images(media_items, base_dir=base_dir)
                errors.extend(img_errors)
        elif post_kind in {"video", "reel"}:
            vid_errors, vid_warnings, post_label = validate_video_media(
                media_items,
                base_dir=base_dir,
                post_kind=post_kind,
                thumbnail_link=thumbnail_link,
            )
            errors.extend(vid_errors)
            warnings.extend(vid_warnings)

        planned.append(
            PlannedRow(
                row_index=actual_row_num,
                row_id=row_id,
                raw_row=row,
                scheduled_dt=scheduled_dt,
                scheduled_unix=scheduled_unix,
                message=message,
                images=media_items,
                post_type=post_label,
                warnings=warnings,
                errors=errors,
                post_kind=post_kind,
                title=title,
                thumbnail_link=thumbnail_link,
                target_page=target_page,
            )
        )

    return planned, skipped_count


def _preview_text(text: str, limit: int = 55) -> str:
    single_line = " ".join(text.split())
    if not single_line:
        return "(Không có caption)"
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3] + "..."


def print_plan_summary(planned: list[PlannedRow], skipped_count: int, total_rows: int) -> None:
    """Print human-readable schedule plan table before execution."""
    print(
        f"\n📋 Tổng số dòng: {total_rows} | Cần xử lý: {len(planned)} | Bỏ qua (status không hợp lệ/đã lên lịch): {skipped_count}"
    )
    if not planned:
        return

    print("-" * 96)
    for item in planned:
        time_str = (
            f"{item.scheduled_dt.strftime('%Y-%m-%d %H:%M:%S')} (unix:{item.scheduled_unix})"
            if item.scheduled_dt and item.scheduled_unix is not None
            else f"KHÔNG HỢP LỆ ({item.raw_row.get('scheduled_time', '').strip()})"
        )
        state_icon = "❌" if item.errors else ("⚠️" if item.warnings else "✅")
        preview_src = f"[{item.title}] {item.message}".strip() if item.title else item.message
        print(
            f"{state_icon} [{item.row_id}] {time_str} | {item.post_type} | {_preview_text(preview_src)}"
        )
        for warn in item.warnings:
            print(f"   ⚠️ Cảnh báo: {warn}")
        for err in item.errors:
            print(f"   ❌ Lỗi: {err}")
    print("-" * 96)


def _check_token_for_dry_run(
    env: dict[str, str],
    skip_token_check: bool,
) -> None:
    if skip_token_check:
        print("ℹ️ Đã bỏ qua kiểm tra token (--skip-token-check).")
        return

    page_id = env.get("META_PAGE_ID", "").strip() or DEFAULT_PAGE_ID
    page_token = env.get("META_PAGE_ACCESS_TOKEN", "").strip()
    api_version = env.get("META_API_VERSION", "").strip() or DEFAULT_API_VERSION

    if not page_token:
        print("ℹ️ Chưa cấu hình META_PAGE_ACCESS_TOKEN trong .env (bỏ qua bước kiểm tra token).")
        return

    try:
        info = verify_page_token(page_id, page_token, api_version=api_version)
        print(
            f"✅ Token hợp lệ ({mask_token(page_token)}) — Fanpage: "
            f"{info.get('name', '(Không tên)')} (ID: {info.get('id', page_id)})"
        )
    except MetaAPIError as exc:
        print(f"⚠️ Token trong .env chưa dùng được: {exc}")
        if exc.is_token_expired:
            print("   👉 Hãy chạy `python auth_token.py --exchange` để làm mới token.")


def execute_planned_item(
    item: PlannedRow,
    default_page_id: str,
    page_token: str,
    base_dir: Path,
    api_version: str = DEFAULT_API_VERSION,
) -> str:
    """Publish and schedule one validated item (text, photo, video, or reel) on Meta."""
    assert item.scheduled_unix is not None
    target_pid = resolve_target_page_id(item.target_page, default_page_id)

    if item.post_kind == "text":
        return schedule_page_post(
            page_id=target_pid,
            page_access_token=page_token,
            message=item.message,
            scheduled_unix=item.scheduled_unix,
            media_fbids=None,
            api_version=api_version,
        )

    if item.post_kind == "photo":
        total_imgs = len(item.images)
        if total_imgs == 1:
            print(f"   ⬆️ Đang upload ảnh 1/1: {item.images[0]}")
            media_fbids = [
                upload_unpublished_photo(
                    page_id=target_pid,
                    page_access_token=page_token,
                    image_ref=item.images[0],
                    base_dir=base_dir,
                    api_version=api_version,
                )
            ]
        else:
            for img_idx, image_ref in enumerate(item.images, start=1):
                print(f"   ⬆️ Đang upload song song ảnh {img_idx}/{total_imgs}: {image_ref}")
            ordered_fbids: list[str] = [""] * total_imgs
            with ThreadPoolExecutor(max_workers=min(3, total_imgs)) as pool:
                future_to_idx = {
                    pool.submit(
                        upload_unpublished_photo,
                        page_id=target_pid,
                        page_access_token=page_token,
                        image_ref=image_ref,
                        base_dir=base_dir,
                        api_version=api_version,
                    ): idx
                    for idx, image_ref in enumerate(item.images)
                }
                for future in as_completed(future_to_idx):
                    ordered_fbids[future_to_idx[future]] = future.result()
            media_fbids = ordered_fbids

        return schedule_page_post(
            page_id=target_pid,
            page_access_token=page_token,
            message=item.message,
            scheduled_unix=item.scheduled_unix,
            media_fbids=media_fbids,
            api_version=api_version,
        )

    if item.post_kind == "video":
        print(f"   🎬 Đang upload video lên /videos: {item.images[0]}")
        return schedule_page_video(
            page_id=target_pid,
            page_access_token=page_token,
            video_ref=item.images[0],
            scheduled_unix=item.scheduled_unix,
            base_dir=base_dir,
            title=item.title,
            description=item.message,
            thumbnail_ref=item.thumbnail_link,
            api_version=api_version,
        )

    if item.post_kind == "reel":
        print(f"   📱 Đang upload Reel 3 bước (start -> rupload -> finish): {item.images[0]}")
        return schedule_page_reel(
            page_id=target_pid,
            page_access_token=page_token,
            video_ref=item.images[0],
            scheduled_unix=item.scheduled_unix,
            base_dir=base_dir,
            title=item.title,
            description=item.message,
            api_version=api_version,
        )

    raise ValueError(f"post_kind không được hỗ trợ: {item.post_kind}")


def run_scheduler(args: argparse.Namespace) -> int:
    """Main batch scheduling workflow."""
    csv_path = Path(args.csv_file)
    if not csv_path.is_file():
        print(f"❌ Không tìm thấy file CSV: {csv_path}")
        return 1

    try:
        fieldnames, rows = read_csv_rows(csv_path)
    except ValueError as exc:
        print(f"❌ Lỗi cấu trúc CSV: {exc}")
        return 1

    now = datetime.datetime.now().astimezone()
    planned, skipped_count = build_plan(
        rows=rows,
        base_dir=csv_path.resolve().parent,
        now=now,
        force=args.force,
        only_ready=args.only_ready,
    )
    print_plan_summary(planned, skipped_count=skipped_count, total_rows=len(rows))

    has_validation_errors = any(item.errors for item in planned)
    if has_validation_errors:
        print("\n❌ Phát hiện lỗi dữ liệu đầu vào. Đã hủy trước khi gửi bất kỳ bài nào lên Meta.")
        return 1

    env = load_env(Path(args.env_file))

    if args.dry_run:
        _check_token_for_dry_run(env, skip_token_check=args.skip_token_check)
        print("🧪 CHẾ ĐỘ DRY-RUN: Không gửi request đăng bài và không ghi thay đổi vào CSV.")
        return 0

    if not planned:
        print("✅ Không có bài viết nào cần lên lịch thêm.")
        return 0

    page_id = env.get("META_PAGE_ID", "").strip() or DEFAULT_PAGE_ID
    page_token = env.get("META_PAGE_ACCESS_TOKEN", "").strip()
    api_version = env.get("META_API_VERSION", "").strip() or DEFAULT_API_VERSION

    if not page_token:
        print("❌ Thiếu META_PAGE_ACCESS_TOKEN trong .env.")
        print("👉 Hãy chạy trước: python auth_token.py --exchange")
        return 1

    print(f"🔍 Đang kiểm tra Page Access Token ({mask_token(page_token)}) cho Page {page_id}...")
    try:
        page_info = verify_page_token(page_id, page_token, api_version=api_version)
    except MetaAPIError as exc:
        print(f"❌ Kiểm tra token thất bại: {exc}")
        if exc.is_token_expired:
            print("👉 Token hết hạn/bị thu hồi (Error 190). Hãy chạy: python auth_token.py --exchange")
        return 1

    print(
        f"✅ Kết nối Fanpage: {page_info.get('name', '(Không tên)')} (ID: {page_info.get('id', page_id)})"
    )
    print(f"\n🚀 Bắt đầu lên lịch {len(planned)} bài viết...\n")

    scheduled_count = 0
    failed_count = 0
    aborted_token = False
    base_dir = csv_path.resolve().parent

    for pos, item in enumerate(planned):
        assert item.scheduled_unix is not None and item.scheduled_dt is not None
        print(f"[{pos + 1}/{len(planned)}] Đang xử lý '{item.row_id}' ({item.post_type})...")

        try:
            post_id = execute_planned_item(
                item=item,
                default_page_id=page_id,
                page_token=page_token,
                base_dir=base_dir,
                api_version=api_version,
            )

            item.raw_row["status"] = "scheduled"
            item.raw_row["post_id"] = post_id
            item.raw_row["error"] = ""
            write_csv_atomic(csv_path, fieldnames, rows)

            scheduled_count += 1
            print(
                f"   ✅ Thành công! Giờ đăng: {item.scheduled_dt.strftime('%Y-%m-%d %H:%M:%S')} | ID: {post_id}"
            )
        except (MetaAPIError, FileNotFoundError, ValueError, requests.RequestException) as exc:
            failed_count += 1
            err_text = str(exc)[:300]
            item.raw_row["status"] = "failed"
            item.raw_row["error"] = err_text
            write_csv_atomic(csv_path, fieldnames, rows)

            print(f"   ❌ Thất bại: {err_text}")
            if isinstance(exc, MetaAPIError) and exc.is_token_expired:
                aborted_token = True
                print(
                    "\n🛑 Token đã hết hạn hoặc bị thu hồi (Error 190). Dừng batch ngay để tránh lỗi hàng loạt.\n"
                    "👉 Chạy `python auth_token.py --exchange` để cấp lại token rồi chạy lại lệnh này (các bài đã xong sẽ tự được bỏ qua)."
                )
                break
            if not args.continue_on_error:
                print("\n🛑 Đã dừng batch theo tùy chọn --no-continue-on-error.")
                break

        if pos < len(planned) - 1 and args.delay > 0:
            time.sleep(args.delay)

    print("\n📊 KẾT QUẢ BATCH:")
    print(f"   • Thành công (scheduled): {scheduled_count}")
    print(f"   • Bỏ qua sẵn (skipped):   {skipped_count}")
    print(f"   • Thất bại (failed):      {failed_count}")

    return 1 if (failed_count > 0 or aborted_token) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Đọc bài viết từ CSV và lên lịch hàng loạt lên Facebook Fanpage qua Meta Graph API.",
    )
    parser.add_argument(
        "csv_file",
        help="Đường dẫn file CSV cần lên lịch.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Chỉ kiểm tra dữ liệu và hiển thị kế hoạch lên lịch, không gửi request đăng bài.",
    )
    parser.add_argument(
        "--skip-token-check",
        action="store_true",
        help="Bỏ qua kiểm tra token khi chạy --dry-run (hữu ích khi test offline chưa có .env).",
    )
    parser.add_argument(
        "--only-ready",
        action="store_true",
        help="Chỉ xử lý các dòng có status='ready' (bỏ qua draft, review, trống, failed...).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Lên lịch lại cả các dòng có status='scheduled' hoặc 'skipped'.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.25,
        help="Thời gian nghỉ (giây) giữa mỗi bài viết (mặc định: 0.25).",
    )
    parser.add_argument(
        "--continue-on-error",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Tiếp tục các bài còn lại nếu một bài gặp lỗi API (mặc định: bật).",
    )
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_PATH),
        help=f"Đường dẫn file .env (mặc định: {DEFAULT_ENV_PATH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_scheduler(args)


if __name__ == "__main__":
    raise SystemExit(main())
