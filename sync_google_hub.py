#!/usr/bin/env python3
"""Đồng bộ lịch đăng bài Facebook giữa Google Sheets + Google Drive và Meta Graph API."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import requests

from fb_client import (
    DEFAULT_API_VERSION,
    DEFAULT_ENV_PATH,
    DEFAULT_PAGE_ID,
    PROJECT_DIR,
    MetaAPIError,
    detect_media_extension,
    is_http_url,
    load_env,
    mask_token,
    resolve_local_image,
    save_env,
    verify_page_token,
)
from schedule_posts import (
    PlannedRow,
    build_plan,
    execute_planned_item,
    parse_images,
    print_plan_summary,
)

HUB_FOLDER_NAME = "Facebook_Content_Hub"
CALENDAR_TITLE = "00_Content_Calendar"
CALENDAR_TAB_NAME = "Content_Calendar"
CANONICAL_HEADERS = [
    "id",
    "post_type",
    "scheduled_time",
    "title",
    "message",
    "media_links",
    "thumbnail_link",
    "target_page",
    "status",
    "post_id",
    "error",
]
CACHE_DIR = PROJECT_DIR / ".cache" / "media"
SHEET_PAGE_SIZE = 200
WRITEBACK_BATCH_SIZE = 10

MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")
DRIVE_FILE_D_RE = re.compile(
    r"https?://(?:drive|docs)\.google\.com/(?:file|spreadsheets|document|presentation)/d/([a-zA-Z0-9_-]+)"
)
GOOGLE_ID_RE = re.compile(r"\b([a-zA-Z0-9_-]{20,})\b")


class GoogleAuthRequiredError(RuntimeError):
    """Raised when gdrive or gsheets plugin is not yet authenticated."""


def col_index_to_a1(idx: int) -> str:
    """Convert 0-based column index to A1 column letters (0 -> A, 26 -> AA)."""
    if idx < 0:
        raise ValueError(f"Column index must be >= 0, got {idx}")
    letters = []
    current = idx + 1
    while current > 0:
        current, rem = divmod(current - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def _format_a1_tab(tab_name: str) -> str:
    if any(ch in tab_name for ch in (" ", "'", "!", "-")):
        escaped = tab_name.replace("'", "''")
        return f"'{escaped}'"
    return tab_name


def unwrap_markdown_link(cell_value: str) -> str:
    """Extract target URL(s) from markdown links emitted by `gsheets --markdown-links`."""
    cleaned = (cell_value or "").strip()
    if not cleaned:
        return ""
    return MD_LINK_RE.sub(lambda m: m.group(1), cleaned).strip()


def extract_drive_file_id(value: str) -> str | None:
    """Extract Google Drive file ID from a URL or markdown link, or return None."""
    unwrapped = unwrap_markdown_link(value)
    if not unwrapped:
        return None

    match = DRIVE_FILE_D_RE.search(unwrapped)
    if match:
        return match.group(1)

    parsed = urlparse(unwrapped)
    if parsed.netloc.lower().endswith("drive.google.com"):
        qs = parse_qs(parsed.query)
        id_vals = qs.get("id")
        if id_vals and id_vals[0].strip():
            return id_vals[0].strip()

    return None


def parse_sheet_table(rows_2d: list[list[Any]]) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Parse 2D sheet cells into normalized headers and (1-based sheet row num, row dict) pairs."""
    if not rows_2d:
        return [], []

    headers = [str(cell).strip() for cell in rows_2d[0]]
    parsed_rows: list[tuple[int, dict[str, str]]] = []

    for row_num, raw_row in enumerate(rows_2d[1:], start=2):
        cells = [("" if cell is None else str(cell)) for cell in raw_row]
        if all(not c.strip() for c in cells):
            continue

        row_dict: dict[str, str] = {}
        for idx, col_name in enumerate(headers):
            if not col_name:
                continue
            val = cells[idx] if idx < len(cells) else ""
            if col_name in {"media_links", "images", "thumbnail_link"}:
                val = unwrap_markdown_link(val)
            row_dict[col_name] = val

        parsed_rows.append((row_num, row_dict))

    return headers, parsed_rows


def build_status_batch_ops(
    tab_name: str,
    headers: list[str],
    sheet_row_num: int,
    status: str,
    post_id: str,
    error: str,
) -> list[dict[str, Any]]:
    """Build narrow `gsheets mutate batch` ops writing only status, post_id, and error."""
    safe_post_id = f"'{post_id}" if (post_id.isdigit() and len(post_id) >= 12) else post_id
    col_values = {"status": status, "post_id": safe_post_id, "error": error}
    found: list[tuple[int, str, str]] = []
    for name in ("status", "post_id", "error"):
        if name in headers:
            found.append((headers.index(name), name, col_values[name]))

    if not found:
        return []

    tab_ref = _format_a1_tab(tab_name)
    found_sorted = sorted(found, key=lambda x: x[0])

    # Emit one contiguous range op when status, post_id, error sit in consecutive columns
    if len(found_sorted) == 3 and (
        found_sorted[1][0] == found_sorted[0][0] + 1
        and found_sorted[2][0] == found_sorted[1][0] + 1
    ):
        start_a1 = col_index_to_a1(found_sorted[0][0])
        end_a1 = col_index_to_a1(found_sorted[2][0])
        return [
            {
                "op": "write",
                "range": f"{tab_ref}!{start_a1}{sheet_row_num}:{end_a1}{sheet_row_num}",
                "data": [[item[2] for item in found_sorted]],
            }
        ]

    ops: list[dict[str, Any]] = []
    for col_idx, _, val in found_sorted:
        col_a1 = col_index_to_a1(col_idx)
        ops.append(
            {
                "op": "write",
                "range": f"{tab_ref}!{col_a1}{sheet_row_num}",
                "data": [[val]],
            }
        )
    return ops


def run_plugin_cli(cmd: list[str]) -> str:
    """Execute gdrive/gsheets plugin CLI and surface auth or command failures cleanly."""
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = f"{proc.stdout}\n{proc.stderr}".strip()
    lower = combined.lower()
    if "needs authentication" in lower or "<plugin-card" in lower:
        tool_name = cmd[0] if cmd else "google plugin"
        raise GoogleAuthRequiredError(
            f"Plugin '{tool_name}' chưa đăng nhập Google. Hãy bấm Sign in trên thẻ plugin trong Antigravity rồi chạy lại."
        )
    if proc.returncode != 0:
        raise RuntimeError(f"Lệnh {' '.join(cmd)} thất bại (exit {proc.returncode}): {combined}")
    return proc.stdout


def _extract_json_payload(raw_output: str) -> Any:
    text = (raw_output or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for idx, ch in enumerate(text):
            if ch in "{[":
                try:
                    return json.loads(text[idx:])
                except json.JSONDecodeError:
                    continue
    return None


def _extract_id_from_output(raw_output: str) -> str | None:
    payload = _extract_json_payload(raw_output)
    if isinstance(payload, list) and payload:
        first = payload[0]
        if isinstance(first, dict):
            for key in ("id", "spreadsheetId", "fileId", "folderId"):
                val = first.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    if isinstance(payload, dict):
        for key in ("id", "spreadsheetId", "fileId", "folderId"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for nested_key in ("file", "folder", "spreadsheet", "data"):
            nested = payload.get(nested_key)
            if isinstance(nested, dict) and isinstance(nested.get("id"), str):
                return nested["id"].strip()

    drive_id = extract_drive_file_id(raw_output)
    if drive_id:
        return drive_id

    id_label = re.search(r"(?:id|ID)\s*[:=]\s*([a-zA-Z0-9_-]{20,})", raw_output or "")
    if id_label:
        return id_label.group(1)

    for candidate in GOOGLE_ID_RE.findall(raw_output or ""):
        if candidate in {HUB_FOLDER_NAME, CALENDAR_TITLE, CALENDAR_TAB_NAME}:
            continue
        if len(candidate) >= 25 or any(ch.isdigit() for ch in candidate):
            return candidate
    return None


def _extract_tab_rows(payload: Any, tab_name: str) -> list[list[Any]]:
    if isinstance(payload, list):
        if not payload:
            return []
        if isinstance(payload[0], list):
            return payload
        if isinstance(payload[0], dict):
            for entry in payload:
                title = str(entry.get("title") or entry.get("name") or "")
                if title == tab_name:
                    for key in ("rows", "values", "data"):
                        if isinstance(entry.get(key), list):
                            return entry[key]
            for key in ("rows", "values", "data"):
                if isinstance(payload[0].get(key), list):
                    return payload[0][key]

    if isinstance(payload, dict):
        if isinstance(payload.get(tab_name), list):
            return payload[tab_name]
        sheets = payload.get("sheets")
        if isinstance(sheets, dict) and isinstance(sheets.get(tab_name), list):
            return sheets[tab_name]
        if isinstance(sheets, list):
            return _extract_tab_rows(sheets, tab_name)
        for key in ("values", "data", "rows"):
            if isinstance(payload.get(key), list):
                return payload[key]
        for val in payload.values():
            if isinstance(val, list) and (not val or isinstance(val[0], list)):
                return val

    raise ValueError(f"Không trích xuất được dữ liệu bảng cho tab '{tab_name}' từ JSON trả về.")


def _sanitize_filename(name: str, fallback: str) -> str:
    cleaned = Path(name or fallback).name.strip()
    cleaned = re.sub(r"[^\w.\-()]+", "_", cleaned)
    return cleaned or fallback


def _search_drive_file_by_name(
    filename: str,
    drive_folder_id: str,
    runner: Callable[[list[str]], str],
    search_cache: dict[str, dict[str, Any]] | None = None,
    search_lock: threading.Lock | None = None,
) -> dict[str, Any]:
    if search_cache is not None:
        if search_lock:
            with search_lock:
                cached = search_cache.get(filename)
        else:
            cached = search_cache.get(filename)
        if cached is not None:
            return cached

    out = runner(["gdrive", "readonly", "search", "--name-contains", filename, "--json"])
    payload = _extract_json_payload(out)
    items: list[dict[str, Any]] = []
    if isinstance(payload, list):
        items = [x for x in payload if isinstance(x, dict)]
    elif isinstance(payload, dict):
        for key in ("files", "items", "data", "results"):
            if isinstance(payload.get(key), list):
                items = [x for x in payload[key] if isinstance(x, dict)]
                break

    exact = [item for item in items if str(item.get("name", "")).strip() == filename and not item.get("trashed")]
    if not exact:
        raise FileNotFoundError(
            f"Không tìm thấy file '{filename}' trên Google Drive (hãy kiểm tra tên file và quyền chia sẻ)."
        )

    chosen = exact[0]
    if drive_folder_id:
        for item in exact:
            parents = item.get("parents") or []
            if drive_folder_id in parents:
                chosen = item
                break

    if search_cache is not None:
        if search_lock:
            with search_lock:
                search_cache[filename] = chosen
        else:
            search_cache[filename] = chosen

    return chosen


def _fetch_drive_remote_name(file_id: str, runner: Callable[[list[str]], str]) -> str:
    info_out = runner(["gdrive", "readonly", "info", file_id, "--json"])
    info_data = _extract_json_payload(info_out)
    if isinstance(info_data, dict) and isinstance(info_data.get("file"), dict):
        info_data = info_data["file"]
    return (str(info_data.get("name", "")) if isinstance(info_data, dict) else "") or f"{file_id}.bin"


def _resolve_single_media_item(
    idx: int,
    entry: str,
    drive_folder_id: str,
    cache_dir: Path,
    base_dir: Path,
    runner: Callable[[list[str]], str],
    download: bool,
    search_cache: dict[str, dict[str, Any]] | None = None,
    search_lock: threading.Lock | None = None,
) -> str:
    file_id = extract_drive_file_id(entry)
    if file_id:
        if not download:
            remote_name = _fetch_drive_remote_name(file_id, runner=runner)
            return f"drive://{file_id}/{_sanitize_filename(remote_name, f'{file_id}.bin')}"

        # Single-call Drive download: download first, detect extension from magic bytes, fallback to info
        tmp_dest = cache_dir / f"{idx:02d}_{file_id}.part"
        runner(["gdrive", "readonly", "download", file_id, "--out", str(tmp_dest)])
        detected_ext = detect_media_extension(tmp_dest)
        if detected_ext:
            final_dest = cache_dir / f"{idx:02d}_{file_id}{detected_ext}"
        else:
            remote_name = _fetch_drive_remote_name(file_id, runner=runner)
            final_dest = cache_dir / f"{idx:02d}_{_sanitize_filename(remote_name, f'{file_id}.bin')}"
        if tmp_dest.exists():
            os.replace(tmp_dest, final_dest)
        return str(final_dest)

    if is_http_url(entry):
        return entry

    local_candidate = resolve_local_image(entry, base_dir)
    if local_candidate.is_file():
        return str(local_candidate)

    # Treat bare filename as a file placed by Creator inside Google Drive
    found = _search_drive_file_by_name(
        entry,
        drive_folder_id=drive_folder_id,
        runner=runner,
        search_cache=search_cache,
        search_lock=search_lock,
    )
    found_id = str(found.get("id") or "").strip()
    if not found_id:
        raise FileNotFoundError(f"Kết quả tìm kiếm Drive cho '{entry}' không có file ID.")

    if not download:
        return f"drive://{found_id}/{_sanitize_filename(entry, found_id)}"

    local_name = f"{idx:02d}_{_sanitize_filename(entry, found_id)}"
    dest = cache_dir / local_name
    runner(["gdrive", "readonly", "download", found_id, "--out", str(dest)])
    return str(dest)


def resolve_hub_media(
    raw_ref: str,
    drive_folder_id: str,
    cache_dir: Path,
    base_dir: Path = PROJECT_DIR,
    runner: Callable[[list[str]], str] = run_plugin_cli,
    download: bool = True,
    search_cache: dict[str, dict[str, Any]] | None = None,
    search_lock: threading.Lock | None = None,
) -> str:
    """Resolve pipe-delimited Drive URLs/filenames/HTTP URLs into local cached paths or URLs."""
    items = parse_images(raw_ref)
    if not items:
        return ""

    if download:
        cache_dir.mkdir(parents=True, exist_ok=True)

    if len(items) == 1:
        return _resolve_single_media_item(
            1,
            items[0],
            drive_folder_id=drive_folder_id,
            cache_dir=cache_dir,
            base_dir=base_dir,
            runner=runner,
            download=download,
            search_cache=search_cache,
            search_lock=search_lock,
        )

    ordered: list[str] = [""] * len(items)
    with ThreadPoolExecutor(max_workers=min(4, len(items))) as pool:
        future_to_pos = {
            pool.submit(
                _resolve_single_media_item,
                idx + 1,
                entry,
                drive_folder_id,
                cache_dir,
                base_dir,
                runner,
                download,
                search_cache,
                search_lock,
            ): idx
            for idx, entry in enumerate(items)
        }
        for future in as_completed(future_to_pos):
            ordered[future_to_pos[future]] = future.result()

    return "|".join(ordered)


def _run_gsheets_batch(
    sheet_id: str,
    ops: list[dict[str, Any]],
    runner: Callable[[list[str]], str] = run_plugin_cli,
) -> None:
    if not ops:
        return
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as handle:
        json.dump(ops, handle, ensure_ascii=False)
        tmp_path = Path(handle.name)
    try:
        runner(["gsheets", "mutate", "batch", sheet_id, "-f", str(tmp_path)])
    finally:
        tmp_path.unlink(missing_ok=True)


def _soft_run(
    cmd: list[str],
    label: str,
    runner: Callable[[list[str]], str] = run_plugin_cli,
) -> None:
    try:
        runner(cmd)
    except GoogleAuthRequiredError:
        raise
    except RuntimeError as exc:
        print(f"⚠️ Bỏ qua bước '{label}' (không ảnh hưởng dữ liệu): {exc}")


def run_setup(
    args: argparse.Namespace,
    runner: Callable[[list[str]], str] = run_plugin_cli,
) -> int:
    """Create Facebook_Content_Hub on Drive and 00_Content_Calendar on Sheets, then save IDs to .env."""
    env_path = Path(args.env_file)
    month_name = datetime.datetime.now().strftime("%Y-%m")
    tab_name = (args.tab or CALENDAR_TAB_NAME).strip()

    print(f"⏳ [1/6] Đang tạo/kiểm tra thư mục '{HUB_FOLDER_NAME}' và thư mục tháng '{month_name}' trên Google Drive...")
    existing_hub = runner(["gdrive", "readonly", "search", "--name-exact", HUB_FOLDER_NAME, "--type", "folder", "--json"])
    hub_folder_id = _extract_id_from_output(existing_hub)
    if not hub_folder_id:
        hub_out = runner(["gdrive", "mutate", "mkdir", HUB_FOLDER_NAME, "--json"])
        hub_folder_id = _extract_id_from_output(hub_out)
        if not hub_folder_id:
            search_out = runner(["gdrive", "readonly", "search", "--name-exact", HUB_FOLDER_NAME, "--type", "folder", "--json"])
            hub_folder_id = _extract_id_from_output(search_out)
        if not hub_folder_id:
            raise RuntimeError(f"Không lấy được Folder ID của '{HUB_FOLDER_NAME}' từ: {hub_out}")

    existing_month = runner(
        ["gdrive", "readonly", "search", "--name-exact", month_name, "--parent-id", hub_folder_id, "--type", "folder", "--json"]
    )
    if not _extract_id_from_output(existing_month):
        runner(["gdrive", "mutate", "mkdir", month_name, "--parent", hub_folder_id, "--json"])

    print(f"⏳ [2/6] Đang tạo bảng tính '{CALENDAR_TITLE}' trên Google Sheets...")
    existing_sheet = runner(
        ["gdrive", "readonly", "search", "--name-exact", CALENDAR_TITLE, "--parent-id", hub_folder_id, "--type", "spreadsheet", "--json"]
    )
    sheet_id = _extract_id_from_output(existing_sheet)
    created_new_sheet = False
    if not sheet_id:
        sheet_out = runner(["gsheets", "mutate", "create", "--title", CALENDAR_TITLE, "--json"])
        sheet_id = _extract_id_from_output(sheet_out)
        if not sheet_id:
            list_out = runner(["gsheets", "readonly", "list", CALENDAR_TITLE, "--json"])
            sheet_id = _extract_id_from_output(list_out)
        if not sheet_id:
            raise RuntimeError(f"Không lấy được Spreadsheet ID của '{CALENDAR_TITLE}' từ: {sheet_out}")
        created_new_sheet = True

    if created_new_sheet:
        print(f"⏳ [3/6] Đang di chuyển '{CALENDAR_TITLE}' vào thư mục '{HUB_FOLDER_NAME}'...")
        runner(["gdrive", "mutate", "mv", sheet_id, hub_folder_id])
    else:
        print(f"ℹ️ Bảng tính '{CALENDAR_TITLE}' đã tồn tại trong '{HUB_FOLDER_NAME}' (ID: {sheet_id}).")

    print(f"⏳ [4/6] Đang cấu hình tab '{tab_name}', múi giờ Asia/Ho_Chi_Minh và nạp mẫu 11 cột...")
    _soft_run(
        ["gsheets", "mutate", "rename-sheet", sheet_id, "--sheet-id", "0", "--title", tab_name],
        label="đổi tên tab",
        runner=runner,
    )
    _soft_run(
        [
            "gsheets",
            "mutate",
            "change-settings",
            sheet_id,
            "--locale",
            "vi_VN",
            "--timezone",
            "Asia/Ho_Chi_Minh",
        ],
        label="cài đặt locale/timezone",
        runner=runner,
    )

    sample_day = (datetime.datetime.now() + datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    tab_ref = _format_a1_tab(tab_name)
    initial_rows = [
        CANONICAL_HEADERS,
        [
            f"{sample_day.replace('-', '')}_01",
            "photo",
            f"{sample_day} 09:00",
            "",
            "Bài mẫu dạng ảnh nhiều tấm (đang ở trạng thái draft — bot sẽ bỏ qua cho đến khi chuyển thành ready).",
            "sample_01.jpg|sample_02.jpg",
            "",
            "Auto Bot Test",
            "draft",
            "",
            "",
        ],
        [
            f"{sample_day.replace('-', '')}_02",
            "reel",
            f"{sample_day} 18:00",
            "Reel dọc 9:16 mẫu",
            "Reel dọc 9:16 dưới 90 giây mẫu (hãy thay media_links bằng link Drive video .mp4 rồi đổi status sang ready).",
            "sample_reel_9x16.mp4",
            "",
            "Auto Bot Test",
            "draft",
            "",
            "",
        ],
    ]
    _run_gsheets_batch(
        sheet_id,
        [{"op": "write", "range": f"{tab_ref}!A1:K3", "data": initial_rows}],
        runner=runner,
    )

    print("⏳ [5/6] Đang định dạng bảng, đóng băng tiêu đề và tạo dropdown...")
    _soft_run(
        [
            "gsheets",
            "mutate",
            "format",
            sheet_id,
            "--sheet-id",
            "0",
            "--start-row",
            "0",
            "--end-row",
            "1",
            "--start-col",
            "0",
            "--end-col",
            "11",
            "--bold",
            "--align",
            "CENTER",
            "--bg-color",
            "#1E3A5F",
            "--fg-color",
            "#FFFFFF",
            "--wrap",
        ],
        label="định dạng hàng tiêu đề",
        runner=runner,
    )
    _soft_run(
        ["gsheets", "mutate", "freeze", sheet_id, "--sheet-id", "0", "--rows", "1", "--cols", "1"],
        label="đóng băng hàng 1",
        runner=runner,
    )
    for col_idx, px in ((0, 130), (1, 100), (2, 160), (3, 180), (4, 360), (5, 240), (8, 110), (10, 260)):
        _soft_run(
            [
                "gsheets",
                "mutate",
                "set-col-width",
                sheet_id,
                "--sheet-id",
                "0",
                "--start-col",
                str(col_idx),
                "--end-col",
                str(col_idx + 1),
                "--pixels",
                str(px),
            ],
            label=f"độ rộng cột {col_idx}",
            runner=runner,
        )
    _soft_run(
        [
            "gsheets",
            "mutate",
            "data-validation",
            sheet_id,
            "--range",
            f"{tab_ref}!B2:B1000",
            "--values",
            "text,photo,video,reel",
        ],
        label="dropdown post_type",
        runner=runner,
    )
    _soft_run(
        [
            "gsheets",
            "mutate",
            "data-validation",
            sheet_id,
            "--range",
            f"{tab_ref}!I2:I1000",
            "--values",
            "draft,review,ready,scheduled,failed,cancelled",
        ],
        label="dropdown status",
        runner=runner,
    )
    for status_val, hex_color in (
        ("ready", "#D4EDDA"),
        ("scheduled", "#D1ECF1"),
        ("failed", "#F8D7DA"),
        ("review", "#FFF3CD"),
        ("draft", "#E2E3E5"),
    ):
        _soft_run(
            [
                "gsheets",
                "mutate",
                "conditional-format",
                sheet_id,
                "--sheet-id",
                "0",
                "--start-row",
                "1",
                "--end-row",
                "1000",
                "--start-col",
                "8",
                "--end-col",
                "9",
                "--condition",
                "TEXT_EQ",
                "--value",
                status_val,
                "--color",
                hex_color,
            ],
            label=f"màu trạng thái {status_val}",
            runner=runner,
        )

    print(f"⏳ [6/6] Đang lưu GOOGLE_DRIVE_FOLDER_ID & GOOGLE_SHEET_ID vào {env_path}...")
    save_env(
        {
            "GOOGLE_DRIVE_FOLDER_ID": hub_folder_id,
            "GOOGLE_SHEET_ID": sheet_id,
            "GOOGLE_SHEET_TAB": tab_name,
        },
        env_path=env_path,
    )

    print("\n✅ THIẾT LẬP GOOGLE HUB THÀNH CÔNG!")
    print(f"   • Thư mục Drive ({HUB_FOLDER_NAME}): https://drive.google.com/drive/folders/{hub_folder_id}")
    print(f"   • Bảng tính ({CALENDAR_TITLE}): https://docs.google.com/spreadsheets/d/{sheet_id}/edit")
    print(
        "\n👉 Bước tiếp theo: Hãy chia sẻ thư mục Google Drive 'Facebook_Content_Hub' quyền Editor cho email của bạn Creator "
        "(hoặc Service Account của bạn ấy)."
    )
    return 0


def _load_sheet_rows(
    sheet_id: str,
    tab_name: str,
    runner: Callable[[list[str]], str],
    page_size: int = SHEET_PAGE_SIZE,
) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Fetch bounded pages via `read-links` (much faster than `read-all` across 1,000 empty rows)."""
    tab_ref = _format_a1_tab(tab_name)
    all_rows: list[list[Any]] = []
    start_row = 1

    while True:
        end_row = start_row + page_size - 1
        raw = runner(
            ["gsheets", "readonly", "read-links", sheet_id, f"{tab_ref}!A{start_row}:K{end_row}", "--json"]
        )
        payload = _extract_json_payload(raw)
        if payload is None:
            raise ValueError("Google Sheets trả về dữ liệu không phải JSON hợp lệ.")
        chunk = _extract_tab_rows(payload, tab_name=tab_name)
        all_rows.extend(chunk)

        if len(chunk) < page_size:
            break
        tail_rows = chunk[-10:]
        if all(all(cell is None or not str(cell).strip() for cell in row) for row in tail_rows):
            break
        start_row = end_row + 1

    return parse_sheet_table(all_rows)


def _format_marker_url(marker: str) -> str:
    if not marker.startswith("drive://"):
        return marker
    parts = marker.split("/")
    return f"https://drive.google.com/file/d/{parts[2]}/{parts[3]}"


def _prepare_rows_with_media(
    row_pairs: list[tuple[int, dict[str, str]]],
    drive_folder_id: str,
    cache_dir: Path,
    only_ready: bool,
    force: bool,
    download_media: bool,
    runner: Callable[[list[str]], str],
) -> tuple[list[dict[str, str]], list[int], list[str], list[Path]]:
    """Resolve Drive media concurrently for runnable rows while preserving row ordering."""
    prepared_dicts: list[dict[str, str]] = [dict(row_dict) for _, row_dict in row_pairs]
    row_nums: list[int] = [sheet_row_num for sheet_row_num, _ in row_pairs]
    media_errors: list[str] = []
    cached_dirs: list[Path] = []
    search_cache: dict[str, dict[str, Any]] = {}
    search_lock = threading.Lock()

    tasks: list[tuple[int, str, str, str, Path]] = []
    for idx, (sheet_row_num, row_dict) in enumerate(row_pairs):
        status = row_dict.get("status", "").strip().lower()
        should_resolve = force or (
            status == "ready"
            if only_ready
            else status not in {"draft", "review", "scheduled", "skipped", "cancelled"}
        )
        if not should_resolve:
            continue

        row_id = row_dict.get("id", "").strip() or f"row_{sheet_row_num}"
        row_cache = cache_dir / re.sub(r"[^\w.\-]+", "_", row_id)
        if download_media:
            cached_dirs.append(row_cache)

        raw_media = row_dict.get("media_links", "").strip() or row_dict.get("images", "").strip()
        if raw_media:
            tasks.append((idx, row_id, "media_links", raw_media, row_cache))

        raw_thumb = row_dict.get("thumbnail_link", "").strip()
        if raw_thumb:
            tasks.append((idx, row_id, "thumbnail_link", raw_thumb, row_cache / "thumb"))

    if not tasks:
        return prepared_dicts, row_nums, media_errors, cached_dirs

    def _run_task(task: tuple[int, str, str, str, Path]) -> str:
        _, _, _, raw_val, target_cache = task
        resolved = resolve_hub_media(
            raw_val,
            drive_folder_id=drive_folder_id,
            cache_dir=target_cache,
            base_dir=PROJECT_DIR,
            runner=runner,
            download=download_media,
            search_cache=search_cache,
            search_lock=search_lock,
        )
        if not download_media and "drive://" in resolved:
            resolved = "|".join(_format_marker_url(p) for p in resolved.split("|"))
        return resolved

    if len(tasks) == 1:
        row_pos, row_id, field_name, _, _ = tasks[0]
        try:
            prepared_dicts[row_pos][field_name] = _run_task(tasks[0])
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            media_errors.append(f"[{row_id}] Lỗi kiểm tra/tải {field_name}: {exc}")
        return prepared_dicts, row_nums, media_errors, cached_dirs

    ordered_errors: list[tuple[int, str]] = []
    with ThreadPoolExecutor(max_workers=min(4, len(tasks))) as pool:
        future_to_task = {pool.submit(_run_task, task): task for task in tasks}
        for future in as_completed(future_to_task):
            row_pos, row_id, field_name, _, _ = future_to_task[future]
            try:
                prepared_dicts[row_pos][field_name] = future.result()
            except (FileNotFoundError, RuntimeError, ValueError) as exc:
                ordered_errors.append((row_pos, f"[{row_id}] Lỗi kiểm tra/tải {field_name}: {exc}"))

    ordered_errors.sort(key=lambda pair: pair[0])
    media_errors.extend(msg for _, msg in ordered_errors)
    return prepared_dicts, row_nums, media_errors, cached_dirs


def run_sync(
    args: argparse.Namespace,
    runner: Callable[[list[str]], str] = run_plugin_cli,
) -> int:
    """Read Content Calendar from Google Sheets, validate ready rows, schedule on Meta, and update Sheet."""
    t_total_start = time.perf_counter()
    env = load_env(Path(args.env_file))
    sheet_id = (args.sheet_id or env.get("GOOGLE_SHEET_ID") or "").strip()
    drive_folder_id = (args.folder_id or env.get("GOOGLE_DRIVE_FOLDER_ID") or "").strip()
    tab_name = (args.tab or env.get("GOOGLE_SHEET_TAB") or CALENDAR_TAB_NAME).strip()

    if not sheet_id:
        print("❌ Chưa có GOOGLE_SHEET_ID trong .env.")
        print("👉 Hãy chạy trước: .venv/bin/python sync_google_hub.py --setup")
        return 1

    page_id = env.get("META_PAGE_ID", "").strip() or DEFAULT_PAGE_ID
    page_token = env.get("META_PAGE_ACCESS_TOKEN", "").strip()
    api_version = env.get("META_API_VERSION", "").strip() or DEFAULT_API_VERSION
    should_verify_token = bool(page_token) and not (args.dry_run and args.skip_token_check)

    # Stage 1: Parallel Sheet read + Meta token verification
    t_stage1_start = time.perf_counter()
    print(f"🔍 Đang đọc Google Sheet ({sheet_id}, tab '{tab_name}')...")
    page_info: dict[str, Any] | None = None
    token_error: MetaAPIError | None = None

    if should_verify_token:
        with ThreadPoolExecutor(max_workers=2) as pool:
            sheet_future = pool.submit(_load_sheet_rows, sheet_id, tab_name, runner)
            token_future = pool.submit(verify_page_token, page_id, page_token, api_version)
            headers, row_pairs = sheet_future.result()
            try:
                page_info = token_future.result()
            except MetaAPIError as exc:
                token_error = exc
    else:
        headers, row_pairs = _load_sheet_rows(sheet_id, tab_name=tab_name, runner=runner)
    t_stage1 = time.perf_counter() - t_stage1_start

    if not headers or "scheduled_time" not in headers:
        print("❌ Google Sheet chưa có dòng tiêu đề chuẩn (thiếu cột 'scheduled_time').")
        return 1

    only_ready = not args.include_all_pending
    download_media = (not args.dry_run) or args.download_for_check

    # Fail fast before downloading large media if live mode already detected an invalid token
    if not args.dry_run and token_error is not None:
        has_candidate = any(
            args.force
            or (
                row.get("status", "").strip().lower() == "ready"
                if only_ready
                else row.get("status", "").strip().lower()
                not in {"draft", "review", "scheduled", "skipped", "cancelled"}
            )
            for _, row in row_pairs
        )
        if has_candidate:
            print(f"❌ Kiểm tra token thất bại: {token_error}")
            return 1

    # Stage 2: Parallel Drive media prep + Pre-flight validation
    t_media_start = time.perf_counter()
    prepared_dicts, row_nums, media_errors, _ = _prepare_rows_with_media(
        row_pairs=row_pairs,
        drive_folder_id=drive_folder_id,
        cache_dir=CACHE_DIR,
        only_ready=only_ready,
        force=args.force,
        download_media=download_media,
        runner=runner,
    )

    now = datetime.datetime.now().astimezone()
    planned, skipped_count = build_plan(
        rows=prepared_dicts,
        base_dir=PROJECT_DIR,
        now=now,
        force=args.force,
        only_ready=only_ready,
        row_numbers=row_nums,
    )
    t_media = time.perf_counter() - t_media_start

    print_plan_summary(planned, skipped_count=skipped_count, total_rows=len(prepared_dicts))

    if media_errors:
        print("\n❌ Lỗi kiểm tra/tải file từ Google Drive:")
        for err in media_errors:
            print(f"   • {err}")
        return 1

    if any(item.errors for item in planned):
        print("\n❌ Phát hiện lỗi dữ liệu đầu vào. Đã hủy trước khi gửi bất kỳ bài nào lên Meta.")
        return 1

    if args.dry_run:
        if args.skip_token_check:
            print("ℹ️ Đã bỏ qua kiểm tra token (--skip-token-check).")
        elif not page_token:
            print("ℹ️ Chưa có META_PAGE_ACCESS_TOKEN trong .env.")
        elif token_error is not None:
            print(f"⚠️ Token Meta chưa dùng được: {token_error}")
        elif page_info is not None:
            print(
                f"✅ Token hợp lệ ({mask_token(page_token)}) — Fanpage: "
                f"{page_info.get('name', '(Không tên)')} (ID: {page_info.get('id', page_id)})"
            )
        t_total = time.perf_counter() - t_total_start
        print(
            f"⏱️ Thời gian: đọc Sheet+Token={t_stage1:.2f}s | chuẩn bị Media={t_media:.2f}s | Tổng={t_total:.2f}s"
        )
        print("🧪 CHẾ ĐỘ DRY-RUN: Không gửi bài lên Meta và không chỉnh sửa Google Sheet.")
        return 0

    if not planned:
        t_total = time.perf_counter() - t_total_start
        print("✅ Không có dòng nào ở trạng thái 'ready' cần lên lịch.")
        print(f"⏱️ Thời gian: đọc Sheet+Token={t_stage1:.2f}s | Tổng={t_total:.2f}s")
        return 0

    if not page_token:
        print("❌ Thiếu META_PAGE_ACCESS_TOKEN trong .env.")
        print("👉 Hãy chạy trước: .venv/bin/python auth_token.py --exchange")
        return 1

    if page_info is not None:
        print(
            f"✅ Kết nối Fanpage: {page_info.get('name', '(Không tên)')} (ID: {page_info.get('id', page_id)})"
        )
    print(f"\n🚀 Bắt đầu lên lịch {len(planned)} bài viết từ Google Sheet...\n")

    scheduled_count = 0
    failed_count = 0
    aborted_token = False
    pending_ops: list[dict[str, Any]] = []
    t_publish = 0.0
    t_writeback = 0.0

    try:
        t_pub_start = time.perf_counter()
        for pos, item in enumerate(planned):
            assert item.scheduled_dt is not None
            print(f"[{pos + 1}/{len(planned)}] Đang xử lý '{item.row_id}' (hàng {item.row_index}, {item.post_type})...")
            row_cache = CACHE_DIR / re.sub(r"[^\w.\-]+", "_", item.row_id)

            try:
                post_id = execute_planned_item(
                    item=item,
                    default_page_id=page_id,
                    page_token=page_token,
                    base_dir=PROJECT_DIR,
                    api_version=api_version,
                )
                pending_ops.extend(
                    build_status_batch_ops(
                        tab_name=tab_name,
                        headers=headers,
                        sheet_row_num=item.row_index,
                        status="scheduled",
                        post_id=post_id,
                        error="",
                    )
                )
                scheduled_count += 1
                print(
                    f"   ✅ Thành công! Giờ đăng: {item.scheduled_dt.strftime('%Y-%m-%d %H:%M:%S')} | ID: {post_id}"
                )
                if not args.keep_cache and row_cache.exists():
                    shutil.rmtree(row_cache, ignore_errors=True)
            except (MetaAPIError, FileNotFoundError, ValueError, requests.RequestException, RuntimeError) as exc:
                failed_count += 1
                err_text = str(exc)[:300]
                pending_ops.extend(
                    build_status_batch_ops(
                        tab_name=tab_name,
                        headers=headers,
                        sheet_row_num=item.row_index,
                        status="failed",
                        post_id="",
                        error=err_text,
                    )
                )
                print(f"   ❌ Thất bại: {err_text}")
                if isinstance(exc, MetaAPIError) and exc.is_token_expired:
                    aborted_token = True
                    print(
                        "\n🛑 Token đã hết hạn hoặc bị thu hồi (Error 190). Dừng batch ngay.\n"
                        "👉 Chạy `auth_token.py --exchange` rồi chạy lại `sync_google_hub.py`."
                    )
                    break

            if len(pending_ops) >= WRITEBACK_BATCH_SIZE:
                t_wb_start = time.perf_counter()
                try:
                    _run_gsheets_batch(sheet_id, pending_ops, runner=runner)
                except RuntimeError as sheet_err:
                    print(f"   ⚠️ Không ghi được trạng thái lên Sheet: {sheet_err}")
                t_writeback += time.perf_counter() - t_wb_start
                pending_ops.clear()

            if pos < len(planned) - 1 and args.delay > 0:
                time.sleep(args.delay)

        t_publish = time.perf_counter() - t_pub_start - t_writeback
    finally:
        if pending_ops:
            t_wb_start = time.perf_counter()
            try:
                _run_gsheets_batch(sheet_id, pending_ops, runner=runner)
            except RuntimeError as sheet_err:
                print(f"   ⚠️ Không ghi được trạng thái lên Sheet: {sheet_err}")
            t_writeback += time.perf_counter() - t_wb_start

    t_total = time.perf_counter() - t_total_start
    print("\n📊 KẾT QUẢ ĐỒNG BỘ GOOGLE HUB:")
    print(f"   • Thành công (scheduled): {scheduled_count}")
    print(f"   • Bỏ qua sẵn (skipped):   {skipped_count}")
    print(f"   • Thất bại (failed):      {failed_count}")
    print(
        f"⏱️ Thời gian: đọc Sheet+Token={t_stage1:.2f}s | chuẩn bị Media={t_media:.2f}s | "
        f"đăng Meta={t_publish:.2f}s | ghi Sheet={t_writeback:.2f}s | Tổng={t_total:.2f}s"
    )

    return 1 if (failed_count > 0 or aborted_token) else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Đồng bộ lịch nội dung từ Google Sheets + Google Drive lên Facebook Fanpage.",
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Tự động tạo thư mục Facebook_Content_Hub trên Drive và bảng 00_Content_Calendar trên Sheets.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Đọc dữ liệu từ Google Sheets, kiểm tra media trên Drive và kế hoạch đăng nhưng không đăng thật.",
    )
    parser.add_argument(
        "--download-for-check",
        action="store_true",
        help="Khi dùng --dry-run, tải luôn file media từ Drive về cache để kiểm tra kích thước/thời lượng MP4.",
    )
    parser.add_argument(
        "--skip-token-check",
        action="store_true",
        help="Bỏ qua kiểm tra Meta token khi chạy --dry-run.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Chạy lại cả các dòng có status='scheduled' hoặc 'draft'/'review'.",
    )
    parser.add_argument(
        "--include-all-pending",
        action="store_true",
        help="Xử lý cả các dòng trống/failed ngoài 'ready' (mặc định chỉ chạy status='ready').",
    )
    parser.add_argument(
        "--keep-cache",
        action="store_true",
        help="Giữ lại file media tải tạm trong .cache/media sau khi đăng thành công.",
    )
    parser.add_argument("--sheet-id", help="Ghi đè GOOGLE_SHEET_ID trong .env.")
    parser.add_argument("--folder-id", help="Ghi đè GOOGLE_DRIVE_FOLDER_ID trong .env.")
    parser.add_argument("--tab", help=f"Tên tab trên Google Sheet (mặc định: {CALENDAR_TAB_NAME}).")
    parser.add_argument("--delay", type=float, default=0.25, help="Thời gian nghỉ (giây) giữa mỗi bài (mặc định: 0.25).")
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_PATH),
        help=f"Đường dẫn file .env (mặc định: {DEFAULT_ENV_PATH}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.setup:
            return run_setup(args)
        return run_sync(args)
    except GoogleAuthRequiredError as exc:
        print(f"❌ {exc}")
        return 1
    except (RuntimeError, ValueError) as exc:
        print(f"❌ Lỗi đồng bộ Google Hub: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
