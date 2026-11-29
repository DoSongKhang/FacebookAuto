#!/usr/bin/env python3
"""Tự động đổi, xác thực OAuth và kiểm tra Long-Lived Page Access Token cho Meta Graph API."""

from __future__ import annotations

import argparse
import datetime
import getpass
import html
import http.server
import secrets
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

from fb_client import (
    DEFAULT_API_VERSION,
    DEFAULT_APP_ID,
    DEFAULT_ENV_PATH,
    DEFAULT_PAGE_ID,
    MetaAPIError,
    debug_token,
    exchange_code_for_user_token,
    exchange_to_long_lived_user_token,
    fetch_managed_pages,
    load_env,
    mask_token,
    save_env,
    verify_page_token,
)

REQUIRED_SCOPES = ("pages_show_list", "pages_read_engagement", "pages_manage_posts")
PLACEHOLDER_APP_SECRET = "YOUR_APP_SECRET_HERE"


def _format_unix_local(ts: int | float | None) -> str:
    if not ts or ts <= 0:
        return "Không giới hạn"
    dt = datetime.datetime.fromtimestamp(int(ts)).astimezone()
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def _resolve_value(
    cli_val: str | None,
    env: dict[str, str],
    env_key: str,
    default: str = "",
) -> str:
    val = (cli_val or env.get(env_key) or default).strip()
    if env_key == "META_APP_SECRET" and val == PLACEHOLDER_APP_SECRET:
        return ""
    return val


def _prompt_if_missing(current: str, prompt_text: str, secret: bool = False) -> str:
    if current:
        return current
    if secret:
        val = getpass.getpass(prompt_text).strip()
    else:
        val = input(prompt_text).strip()
    return val


def _print_short_token_guide(app_id: str) -> None:
    print("\n--- Hướng dẫn lấy User Token ngắn hạn (chỉ cần 1 lần duy nhất) ---")
    print("1. Mở: https://developers.facebook.com/tools/explorer/")
    print(f"2. Ở mục Meta App: chọn 'My Auto Bot' (App ID: {app_id})")
    print("3. Ở mục User or Page: chọn 'User Token' (KHÔNG chọn Page Access Token)")
    print(f"4. Ở mục Permissions: tick đủ 3 quyền: {', '.join(REQUIRED_SCOPES)}")
    print("5. Nhấn 'Generate Access Token', xác nhận và dán token vào đây.\n")


def _select_target_page(pages: list[dict[str, Any]], target_page_id: str) -> dict[str, Any] | None:
    for page in pages:
        if str(page.get("id", "")).strip() == target_page_id:
            return page

    print(f"\n⚠️ Không tìm thấy Page ID '{target_page_id}' trong danh sách Fanpage bạn quản lý.")
    print("Các Fanpage hiện có:")
    for idx, page in enumerate(pages, start=1):
        print(f"  [{idx}] {page.get('name', '(Không tên)')} — ID: {page.get('id')}")

    if not sys.stdin.isatty():
        return None

    choice = input("\nNhập số thứ tự Fanpage muốn chọn (hoặc Enter để hủy): ").strip()
    if not choice:
        return None
    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < len(pages):
            return pages[idx]
    print("❌ Lựa chọn không hợp lệ.")
    return None


def _complete_token_exchange_and_save(
    app_id: str,
    app_secret: str,
    page_id: str,
    short_lived_user_token: str,
    api_version: str,
    env_path: Path,
) -> int:
    print("⏳ [1/4] Đang đổi User Token ngắn hạn sang Long-Lived User Token (~60 ngày)...")
    try:
        user_token_res = exchange_to_long_lived_user_token(
            app_id=app_id,
            app_secret=app_secret,
            short_lived_token=short_lived_user_token,
            api_version=api_version,
        )
    except MetaAPIError as exc:
        print(f"❌ Đổi Long-Lived User Token thất bại: {exc}")
        return 1

    long_user_token = str(user_token_res.get("access_token") or "").strip()
    if not long_user_token:
        print("❌ Meta không trả về access_token sau khi đổi Long-Lived User Token.")
        return 1

    print("⏳ [2/4] Đang lấy danh sách Fanpage từ /me/accounts...")
    try:
        pages = fetch_managed_pages(long_user_token, api_version=api_version)
    except MetaAPIError as exc:
        print(f"❌ Không thể lấy danh sách Fanpage: {exc}")
        return 1

    if not pages:
        try:
            input_debug = debug_token(
                short_lived_user_token,
                app_id=app_id,
                app_secret=app_secret,
                api_version=api_version,
            )
        except MetaAPIError:
            input_debug = {}

        if str(input_debug.get("type", "")).upper() == "PAGE":
            print(
                "❌ Bạn vừa dán nhầm Page Access Token ngắn hạn thay vì User Token!\n"
                "   👉 Hãy quay lại Graph API Explorer, đổi dropdown 'User or Page' sang "
                "'User Token', tạo lại token rồi chạy lại lệnh này."
            )
        else:
            print(
                "❌ Không tìm thấy Fanpage nào trong /me/accounts.\n"
                f"   👉 Hãy kiểm tra lại 3 quyền ({', '.join(REQUIRED_SCOPES)}) và đảm bảo tài khoản "
                "của bạn có quyền quản lý Fanpage."
            )
        return 1

    selected = _select_target_page(pages, page_id)
    if not selected:
        return 1

    selected_page_id = str(selected.get("id", "")).strip()
    page_name = str(selected.get("name", "")).strip()
    page_token = str(selected.get("access_token") or "").strip()
    if not page_token:
        print(f"❌ Fanpage '{page_name}' ({selected_page_id}) không trả về access_token.")
        return 1

    print("⏳ [3/4] Đang kiểm tra sức khỏe & thời hạn Page Access Token...")
    try:
        token_info = debug_token(
            page_token,
            app_id=app_id,
            app_secret=app_secret,
            api_version=api_version,
        )
        page_info = verify_page_token(selected_page_id, page_token, api_version=api_version)
    except MetaAPIError as exc:
        print(f"❌ Kiểm tra Page Access Token thất bại: {exc}")
        return 1

    if not token_info.get("is_valid", False):
        print("❌ Page Access Token mới không hợp lệ (is_valid=False).")
        return 1

    expires_at = token_info.get("expires_at", 0)
    expiry_desc = (
        "Không hết hạn theo thời gian (expires_at=0)"
        if expires_at == 0
        else _format_unix_local(expires_at)
    )
    data_access_desc = _format_unix_local(token_info.get("data_access_expires_at"))
    scopes = token_info.get("scopes") or []
    missing_scopes = [s for s in REQUIRED_SCOPES if s not in scopes]

    print(f"⏳ [4/4] Đang lưu cấu hình an toàn vào {env_path} (quyền 0600)...")
    save_env(
        {
            "META_APP_ID": app_id,
            "META_APP_SECRET": app_secret,
            "META_PAGE_ID": selected_page_id,
            "META_PAGE_ACCESS_TOKEN": page_token,
            "META_API_VERSION": api_version,
        },
        env_path=env_path,
    )

    print("\n✅ HOÀN TẤT THIẾT LẬP LONG-LIVED PAGE ACCESS TOKEN!")
    print(f"   • Fanpage: {page_info.get('name', page_name)} (ID: {selected_page_id})")
    print(f"   • Token (đã che): {mask_token(page_token)}")
    print(f"   • Thời hạn token: {expiry_desc}")
    print(f"   • Hạn truy cập dữ liệu (data_access_expires_at): {data_access_desc}")
    print(f"   • Quyền (scopes): {', '.join(scopes) if scopes else '(không rõ)'}")
    if missing_scopes:
        print(f"   ⚠️ Cảnh báo: thiếu quyền {', '.join(missing_scopes)}")
    print(
        "\n👉 Bước tiếp theo: chạy thử kiểm tra lịch đăng từ Google Hub bằng:\n"
        "   .venv/bin/python sync_google_hub.py --dry-run"
    )
    return 0


def run_check(args: argparse.Namespace) -> int:
    """Verify current META_PAGE_ACCESS_TOKEN health and expiration details."""
    env_path = Path(args.env_file)
    env = load_env(env_path)

    page_id = _resolve_value(args.page_id, env, "META_PAGE_ID", DEFAULT_PAGE_ID)
    page_token = _resolve_value(None, env, "META_PAGE_ACCESS_TOKEN", "")
    app_id = _resolve_value(args.app_id, env, "META_APP_ID", DEFAULT_APP_ID)
    app_secret = _resolve_value(args.app_secret, env, "META_APP_SECRET", "")
    api_version = _resolve_value(args.api_version, env, "META_API_VERSION", DEFAULT_API_VERSION)

    if not page_token:
        print(f"❌ Chưa có META_PAGE_ACCESS_TOKEN trong {env_path}.")
        print("👉 Hãy chạy: python auth_token.py --exchange")
        return 1

    print(f"🔍 Đang kiểm tra Page Access Token ({mask_token(page_token)}) cho Page ID {page_id}...")
    try:
        page_info = verify_page_token(page_id, page_token, api_version=api_version)
    except MetaAPIError as exc:
        print(f"❌ Token không sử dụng được: {exc}")
        if exc.is_token_expired:
            print("👉 Token đã hết hạn hoặc bị thu hồi (Error 190). Hãy chạy lại:")
            print("   python auth_token.py --exchange")
        return 1

    print(f"✅ Kết nối Fanpage thành công: {page_info.get('name', '(Không tên)')} (ID: {page_info.get('id', page_id)})")

    if app_id and app_secret:
        try:
            info = debug_token(page_token, app_id=app_id, app_secret=app_secret, api_version=api_version)
        except MetaAPIError as exc:
            print(f"⚠️ Không gọi được /debug_token: {exc}")
            return 0

        is_valid = bool(info.get("is_valid", False))
        expires_at = info.get("expires_at", 0)
        expiry_desc = (
            "Không hết hạn theo thời gian (expires_at=0)"
            if expires_at == 0
            else _format_unix_local(expires_at)
        )
        scopes = info.get("scopes") or []
        missing_scopes = [s for s in REQUIRED_SCOPES if s not in scopes]

        print(f"   • Trạng thái (is_valid): {'Hợp lệ' if is_valid else 'KHÔNG hợp lệ'}")
        print(f"   • Thời hạn token: {expiry_desc}")
        print(f"   • Hạn data access: {_format_unix_local(info.get('data_access_expires_at'))}")
        print(f"   • Quyền (scopes): {', '.join(scopes) if scopes else '(không có thông tin)'}")
        if missing_scopes:
            print(f"   ⚠️ Cảnh báo: thiếu quyền quan trọng: {', '.join(missing_scopes)}")
        if not is_valid:
            print("👉 Hãy chạy lại: python auth_token.py --exchange")
            return 1
    else:
        print("ℹ️ Chưa có META_APP_SECRET trong .env nên bỏ qua chi tiết /debug_token.")

    return 0


def run_exchange(args: argparse.Namespace) -> int:
    """Interactive or CLI-flag token exchange from short-lived user token to permanent Page token."""
    env_path = Path(args.env_file)
    env = load_env(env_path)

    app_id = _resolve_value(args.app_id, env, "META_APP_ID", DEFAULT_APP_ID)
    app_secret = _resolve_value(args.app_secret, env, "META_APP_SECRET", "")
    page_id = _resolve_value(args.page_id, env, "META_PAGE_ID", DEFAULT_PAGE_ID)
    api_version = _resolve_value(args.api_version, env, "META_API_VERSION", DEFAULT_API_VERSION)
    short_token = (args.short_token or "").strip()

    app_id = _prompt_if_missing(app_id, f"Nhập META_APP_ID [{DEFAULT_APP_ID}]: ")
    app_secret = _prompt_if_missing(
        app_secret,
        "Nhập META_APP_SECRET (lấy trong Meta App -> App settings -> Basic): ",
        secret=True,
    )
    if not app_secret:
        print("❌ Thiếu META_APP_SECRET.")
        return 1

    if not short_token:
        _print_short_token_guide(app_id)
        short_token = _prompt_if_missing(
            short_token,
            "Dán Short-Lived User Token vào đây: ",
            secret=True,
        )

    if not short_token:
        print("❌ Thiếu Short-Lived User Token.")
        return 1

    return _complete_token_exchange_and_save(
        app_id=app_id,
        app_secret=app_secret,
        page_id=page_id,
        short_lived_user_token=short_token,
        api_version=api_version,
        env_path=env_path,
    )


def run_oauth(args: argparse.Namespace) -> int:
    """Run local localhost OAuth callback server to capture authorization code automatically."""
    env_path = Path(args.env_file)
    env = load_env(env_path)

    app_id = _resolve_value(args.app_id, env, "META_APP_ID", DEFAULT_APP_ID)
    app_secret = _resolve_value(args.app_secret, env, "META_APP_SECRET", "")
    page_id = _resolve_value(args.page_id, env, "META_PAGE_ID", DEFAULT_PAGE_ID)
    api_version = _resolve_value(args.api_version, env, "META_API_VERSION", DEFAULT_API_VERSION)

    app_secret = _prompt_if_missing(
        app_secret,
        "Nhập META_APP_SECRET (lấy trong Meta App -> App settings -> Basic): ",
        secret=True,
    )
    if not app_secret:
        print("❌ Thiếu META_APP_SECRET.")
        return 1

    port = int(args.port)
    redirect_uri = f"http://localhost:{port}/callback"
    expected_state = secrets.token_urlsafe(24)
    result: dict[str, Any] = {"done": False, "code": None, "error": None}

    class _OAuthCallbackHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *msg_args: Any) -> None:  # noqa: A002
            return

        def _send_html(self, status_code: int, title: str, body: str) -> None:
            payload = (
                "<!DOCTYPE html><html lang='vi'><head><meta charset='utf-8'>"
                f"<title>{html.escape(title)}</title></head>"
                "<body style='font-family:sans-serif;max-width:600px;margin:40px auto;line-height:1.6'>"
                f"<h2>{html.escape(title)}</h2><p>{html.escape(body)}</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/callback":
                self.send_response(204)
                self.end_headers()
                return

            query = parse_qs(parsed.query)
            state_vals = query.get("state", [])
            if not state_vals or state_vals[0] != expected_state:
                result["error"] = "Tham số state OAuth không khớp (nghi ngờ CSRF)."
                result["done"] = True
                self._send_html(400, "Xác thực thất bại", str(result["error"]))
                return

            if "error" in query:
                desc = query.get("error_description", query["error"])[0]
                result["error"] = f"Meta từ chối cấp quyền: {desc}"
                result["done"] = True
                self._send_html(400, "Xác thực bị từ chối", str(result["error"]))
                return

            codes = query.get("code", [])
            if not codes:
                result["error"] = "Callback không chứa authorization code."
                result["done"] = True
                self._send_html(400, "Thiếu mã xác thực", str(result["error"]))
                return

            result["code"] = codes[0]
            result["done"] = True
            self._send_html(
                200,
                "Xác thực Meta OAuth thành công!",
                "Bạn có thể đóng tab trình duyệt này và quay lại terminal.",
            )

    oauth_params = urlencode(
        {
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "state": expected_state,
            "scope": ",".join(REQUIRED_SCOPES),
            "response_type": "code",
        }
    )
    auth_url = f"https://www.facebook.com/{api_version}/dialog/oauth?{oauth_params}"

    print("\n--- Đăng nhập OAuth qua Localhost ---")
    print(f"Đảm bảo Valid OAuth Redirect URIs trên Meta App đã thêm: {redirect_uri}")
    print(f"Đang mở trình duyệt tới:\n{auth_url}\n")

    server = http.server.HTTPServer(("127.0.0.1", port), _OAuthCallbackHandler)
    server.timeout = 5
    try:
        if not args.no_browser:
            webbrowser.open(auth_url)

        deadline = time.monotonic() + 180
        print("⏳ Đang chờ Meta gọi về callback (tối đa 180 giây)...")
        while not result["done"] and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if not result["done"]:
        print("❌ Hết thời gian chờ (180s) mà chưa nhận được OAuth callback.")
        return 1
    if result["error"]:
        print(f"❌ {result['error']}")
        return 1

    print("⏳ Đang đổi OAuth code lấy User Access Token...")
    try:
        short_res = exchange_code_for_user_token(
            app_id=app_id,
            app_secret=app_secret,
            redirect_uri=redirect_uri,
            code=str(result["code"]),
            api_version=api_version,
        )
    except MetaAPIError as exc:
        print(f"❌ Đổi OAuth code thất bại: {exc}")
        return 1

    short_user_token = str(short_res.get("access_token") or "").strip()
    if not short_user_token:
        print("❌ Meta không trả về access_token từ OAuth code.")
        return 1

    return _complete_token_exchange_and_save(
        app_id=app_id,
        app_secret=app_secret,
        page_id=page_id,
        short_lived_user_token=short_user_token,
        api_version=api_version,
        env_path=env_path,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Tự động lấy, đổi sang Long-Lived Page Access Token và kiểm tra token Meta.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--exchange",
        action="store_true",
        help="Đổi Short-Lived User Token thành Long-Lived Page Access Token và lưu vào .env (mặc định).",
    )
    mode.add_argument(
        "--oauth",
        action="store_true",
        help="Mở luồng Facebook OAuth trên trình duyệt với callback http://localhost:<port>/callback.",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="Kiểm tra hiệu lực và thời hạn của META_PAGE_ACCESS_TOKEN trong .env.",
    )

    parser.add_argument("--app-id", help=f"Meta App ID (mặc định đọc .env hoặc {DEFAULT_APP_ID}).")
    parser.add_argument("--app-secret", help="Meta App Secret (mặc định đọc .env hoặc hỏi nhập).")
    parser.add_argument("--page-id", help=f"Facebook Page ID (mặc định đọc .env hoặc {DEFAULT_PAGE_ID}).")
    parser.add_argument("--short-token", help="Short-Lived User Token từ Graph API Explorer (chỉ dùng với --exchange).")
    parser.add_argument("--api-version", help=f"Phiên bản Graph API (mặc định {DEFAULT_API_VERSION}).")
    parser.add_argument(
        "--env-file",
        default=str(DEFAULT_ENV_PATH),
        help=f"Đường dẫn file .env (mặc định {DEFAULT_ENV_PATH}).",
    )
    parser.add_argument("--port", type=int, default=8765, help="Cổng localhost cho --oauth (mặc định 8765).")
    parser.add_argument("--no-browser", action="store_true", help="Không tự mở trình duyệt khi chạy --oauth.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.check:
        return run_check(args)
    if args.oauth:
        return run_oauth(args)
    return run_exchange(args)


if __name__ == "__main__":
    raise SystemExit(main())
