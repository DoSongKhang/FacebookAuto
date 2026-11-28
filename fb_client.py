"""Shared Meta Graph API client, environment helpers, and publishing utilities."""

from __future__ import annotations

import json
import mimetypes
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"
DEFAULT_API_VERSION = "v27.0"
DEFAULT_APP_ID = "4533835583534625"
DEFAULT_PAGE_ID = "1431210013415131"

MIN_SCHEDULE_SECONDS = 600  # 10 minutes
MAX_SCHEDULE_SECONDS = 75 * 86400  # 75 days
SUPPORTED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".webp",
    ".tiff",
    ".tif",
}


class MetaAPIError(Exception):
    """Structured error raised when Meta Graph API returns an error payload."""

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        code: int | None = None,
        subcode: int | None = None,
        raw: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.subcode = subcode
        self.raw = raw

    @property
    def is_token_expired(self) -> bool:
        """Return True when Meta rejects the access token (OAuth error code 190)."""
        return self.code == 190

    def __str__(self) -> str:
        parts = []
        if self.code is not None:
            parts.append(f"code={self.code}")
        if self.subcode is not None:
            parts.append(f"subcode={self.subcode}")
        if self.status_code is not None:
            parts.append(f"http={self.status_code}")
        prefix = f"[{', '.join(parts)}] " if parts else ""
        return f"{prefix}{self.message}"


def mask_token(token: str) -> str:
    """Return a masked representation of a secret token for safe logging."""
    cleaned = (token or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 10:
        return "****"
    return f"{cleaned[:6]}...{cleaned[-4:]}"


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def load_env(env_path: Path = DEFAULT_ENV_PATH) -> dict[str, str]:
    """Load key=value pairs from .env and overlay non-empty META_* process env vars."""
    env: dict[str, str] = {}
    path = Path(env_path)
    if path.is_file():
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            if not key:
                continue
            env[key] = _strip_matching_quotes(val.strip())

    for key, val in os.environ.items():
        if key.startswith("META_") and val:
            env[key] = val

    return env


def save_env(updates: dict[str, str], env_path: Path = DEFAULT_ENV_PATH) -> None:
    """Update or append keys in .env while preserving comments and enforcing 0600 permissions."""
    path = Path(env_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    existing_lines: list[str] = []
    if path.is_file():
        existing_lines = path.read_text(encoding="utf-8").splitlines()

    remaining = {k: str(v) for k, v in updates.items()}
    new_lines: list[str] = []

    for line in existing_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue

        check_line = stripped[len("export ") :].strip() if stripped.startswith("export ") else stripped
        key, _, _ = check_line.partition("=")
        key = key.strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip():
            new_lines.append("")
        for key, val in remaining.items():
            new_lines.append(f"{key}={val}")

    content = "\n".join(new_lines) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _graph_base(api_version: str) -> str:
    version = (api_version or DEFAULT_API_VERSION).strip()
    return f"https://graph.facebook.com/{version}"


def _parse_meta_response(response: requests.Response) -> dict[str, Any]:
    """Decode Graph API JSON and raise MetaAPIError on HTTP or API-level failures."""
    try:
        payload = response.json()
    except ValueError as exc:
        if response.status_code >= 400:
            raise MetaAPIError(
                message=f"HTTP {response.status_code}: {response.text[:300]}",
                status_code=response.status_code,
                raw=response.text,
            ) from exc
        raise MetaAPIError(
            message="Meta API returned invalid JSON.",
            status_code=response.status_code,
            raw=response.text,
        ) from exc

    if not isinstance(payload, dict):
        raise MetaAPIError(
            message=f"Unexpected Meta API response shape: {type(payload).__name__}",
            status_code=response.status_code,
            raw=payload,
        )

    if "error" in payload and isinstance(payload["error"], dict):
        err = payload["error"]
        raise MetaAPIError(
            message=str(err.get("message") or "Unknown Meta API error"),
            status_code=response.status_code,
            code=err.get("code"),
            subcode=err.get("error_subcode"),
            raw=payload,
        )

    if response.status_code >= 400:
        raise MetaAPIError(
            message=f"HTTP {response.status_code} from Meta API",
            status_code=response.status_code,
            raw=payload,
        )

    return payload


def exchange_code_for_user_token(
    app_id: str,
    app_secret: str,
    redirect_uri: str,
    code: str,
    api_version: str = DEFAULT_API_VERSION,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code for a short-lived User Access Token."""
    url = f"{_graph_base(api_version)}/oauth/access_token"
    params = {
        "client_id": app_id,
        "redirect_uri": redirect_uri,
        "client_secret": app_secret,
        "code": code,
    }
    response = requests.get(url, params=params, timeout=30)
    return _parse_meta_response(response)


def exchange_to_long_lived_user_token(
    app_id: str,
    app_secret: str,
    short_lived_token: str,
    api_version: str = DEFAULT_API_VERSION,
) -> dict[str, Any]:
    """Exchange a short-lived User Access Token for a long-lived (~60-day) User Token."""
    url = f"{_graph_base(api_version)}/oauth/access_token"
    params = {
        "grant_type": "fb_exchange_token",
        "client_id": app_id,
        "client_secret": app_secret,
        "fb_exchange_token": short_lived_token,
    }
    response = requests.get(url, params=params, timeout=30)
    return _parse_meta_response(response)


def fetch_managed_pages(
    user_access_token: str,
    api_version: str = DEFAULT_API_VERSION,
) -> list[dict[str, Any]]:
    """Fetch all Pages managed by the authenticated User Access Token, following pagination."""
    url = f"{_graph_base(api_version)}/me/accounts"
    params: dict[str, str] | None = {
        "fields": "id,name,access_token,tasks",
        "access_token": user_access_token,
    }
    pages: list[dict[str, Any]] = []
    next_url: str | None = url

    while next_url:
        response = requests.get(next_url, params=params, timeout=30)
        payload = _parse_meta_response(response)
        data = payload.get("data")
        if isinstance(data, list):
            pages.extend(data)
        paging = payload.get("paging")
        next_url = paging.get("next") if isinstance(paging, dict) else None
        params = None  # paging.next already includes query string & token

    return pages


def debug_token(
    input_token: str,
    app_id: str,
    app_secret: str,
    api_version: str = DEFAULT_API_VERSION,
) -> dict[str, Any]:
    """Inspect token validity, scopes, and expiration via Meta /debug_token."""
    url = f"{_graph_base(api_version)}/debug_token"
    params = {
        "input_token": input_token,
        "access_token": f"{app_id}|{app_secret}",
    }
    response = requests.get(url, params=params, timeout=30)
    payload = _parse_meta_response(response)
    data = payload.get("data")
    return data if isinstance(data, dict) else {}


def verify_page_token(
    page_id: str,
    page_access_token: str,
    api_version: str = DEFAULT_API_VERSION,
) -> dict[str, Any]:
    """Verify that a Page Access Token can read the target Page."""
    url = f"{_graph_base(api_version)}/{page_id}"
    params = {
        "fields": "id,name",
        "access_token": page_access_token,
    }
    response = requests.get(url, params=params, timeout=30)
    return _parse_meta_response(response)


def is_http_url(value: str) -> bool:
    """Return True if value is a valid HTTP or HTTPS URL with a host."""
    parsed = urlparse((value or "").strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def resolve_local_image(image_ref: str, base_dir: Path) -> Path:
    """Resolve an image path relative to the CSV directory first, then the working directory."""
    candidate = Path(image_ref)
    if candidate.is_absolute():
        return candidate
    rel_to_base = base_dir / candidate
    if rel_to_base.exists():
        return rel_to_base
    if candidate.exists():
        return candidate
    return rel_to_base


def upload_unpublished_photo(
    page_id: str,
    page_access_token: str,
    image_ref: str,
    base_dir: Path,
    api_version: str = DEFAULT_API_VERSION,
) -> str:
    """Upload a photo with published=false to /{page_id}/photos and return its media_fbid."""
    url = f"{_graph_base(api_version)}/{page_id}/photos"
    ref = image_ref.strip()

    if is_http_url(ref):
        response = requests.post(
            url,
            data={
                "url": ref,
                "published": "false",
                "access_token": page_access_token,
            },
            timeout=60,
        )
    else:
        img_path = resolve_local_image(ref, base_dir)
        if not img_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy file ảnh: {img_path}")
        if img_path.stat().st_size <= 0:
            raise ValueError(f"File ảnh bị rỗng (0 byte): {img_path}")
        mime_type, _ = mimetypes.guess_type(img_path.name)
        mime_type = mime_type or "application/octet-stream"
        with img_path.open("rb") as handle:
            response = requests.post(
                url,
                data={
                    "published": "false",
                    "access_token": page_access_token,
                },
                files={"source": (img_path.name, handle, mime_type)},
                timeout=60,
            )

    payload = _parse_meta_response(response)
    photo_id = payload.get("id")
    if not photo_id:
        raise MetaAPIError("Meta /photos response did not return an image id.", raw=payload)
    return str(photo_id)


def schedule_page_post(
    page_id: str,
    page_access_token: str,
    message: str,
    scheduled_unix: int,
    media_fbids: list[str] | None = None,
    api_version: str = DEFAULT_API_VERSION,
) -> str:
    """Schedule a text or multi-photo post on /{page_id}/feed and return the created post_id."""
    url = f"{_graph_base(api_version)}/{page_id}/feed"
    payload: dict[str, str] = {
        "published": "false",
        "scheduled_publish_time": str(int(scheduled_unix)),
        "access_token": page_access_token,
    }
    if message:
        payload["message"] = message

    if media_fbids:
        for idx, fbid in enumerate(media_fbids):
            payload[f"attached_media[{idx}]"] = json.dumps({"media_fbid": str(fbid)})

    response = requests.post(url, data=payload, timeout=30)
    data = _parse_meta_response(response)
    post_id = data.get("id")
    if not post_id:
        raise MetaAPIError("Meta /feed response did not return a post id.", raw=data)
    return str(post_id)
