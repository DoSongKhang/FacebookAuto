"""Shared Meta Graph API client, environment helpers, and publishing utilities."""

from __future__ import annotations

import contextlib
import json
import mimetypes
import os
import struct
import tempfile
import threading
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

_ORIG_REQUESTS_GET = requests.get
_ORIG_REQUESTS_POST = requests.post
_SESSION_LOCK = threading.Lock()
_HTTP_SESSION: requests.Session | None = None


def _get_http_session() -> requests.Session:
    """Return a thread-safe persistent requests.Session for HTTP Keep-Alive connection pooling."""
    global _HTTP_SESSION
    with _SESSION_LOCK:
        if _HTTP_SESSION is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=8)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            _HTTP_SESSION = session
        return _HTTP_SESSION


def _http_get(url: str, **kwargs: Any) -> requests.Response:
    if requests.get is not _ORIG_REQUESTS_GET:
        return requests.get(url, **kwargs)
    return _get_http_session().get(url, **kwargs)


def _http_post(url: str, **kwargs: Any) -> requests.Response:
    if requests.post is not _ORIG_REQUESTS_POST:
        return requests.post(url, **kwargs)
    return _get_http_session().post(url, **kwargs)

PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_PATH = PROJECT_DIR / ".env"
DEFAULT_API_VERSION = "v27.0"
DEFAULT_APP_ID = "4533835583534625"
DEFAULT_PAGE_ID = "1431210013415131"

MIN_SCHEDULE_SECONDS = 600  # 10 minutes
MAX_SCHEDULE_SECONDS = 75 * 86400  # 75 days
MAX_VIDEO_SCHEDULE_SECONDS = 29 * 86400  # 29 days for video / reel
MIN_REEL_DURATION_SECONDS = 3.0
MAX_REEL_DURATION_SECONDS = 90.0
MAX_RECOMMENDED_VIDEO_BYTES = 1024 * 1024 * 1024  # 1 GB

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
SUPPORTED_VIDEO_EXTENSIONS = {".mp4", ".mov"}
SUPPORTED_REEL_EXTENSIONS = {".mp4"}
VALID_POST_TYPES = ("text", "photo", "video", "reel")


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
        if (key.startswith("META_") or key.startswith("GOOGLE_")) and val:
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
    response = _http_get(url, params=params, timeout=30)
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
    response = _http_get(url, params=params, timeout=30)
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
        response = _http_get(next_url, params=params, timeout=30)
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
    response = _http_get(url, params=params, timeout=30)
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
    response = _http_get(url, params=params, timeout=30)
    return _parse_meta_response(response)


def detect_media_extension(file_path: Path) -> str | None:
    """Detect common image/video extension from the first 16 magic bytes of a file."""
    path = Path(file_path)
    if not path.is_file():
        return None
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return None

    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if len(head) >= 8 and head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if len(head) >= 6 and head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if len(head) >= 2 and head[:2] == b"BM":
        return ".bmp"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if len(head) >= 4 and head[:4] in (b"II*\x00", b"MM\x00*"):
        return ".tiff"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        if head[8:12] == b"qt  ":
            return ".mov"
        return ".mp4"
    return None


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
        response = _http_post(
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
            response = _http_post(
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

    response = _http_post(url, data=payload, timeout=30)
    data = _parse_meta_response(response)
    post_id = data.get("id")
    if not post_id:
        raise MetaAPIError("Meta /feed response did not return a post id.", raw=data)
    return str(post_id)


def _iter_mp4_boxes(handle: BinaryIO, start: int, end: int):
    """Yield (box_type, payload_start, box_end) for ISO BMFF boxes within [start, end)."""
    pos = start
    while pos + 8 <= end:
        handle.seek(pos)
        header = handle.read(8)
        if len(header) < 8:
            break
        size32, box_type_bytes = struct.unpack(">I4s", header)
        header_size = 8
        box_size = size32
        if size32 == 1:
            ext = handle.read(8)
            if len(ext) < 8:
                break
            box_size = struct.unpack(">Q", ext)[0]
            header_size = 16
        elif size32 == 0:
            box_size = end - pos

        if box_size < header_size:
            break
        box_end = min(pos + box_size, end)
        try:
            box_type = box_type_bytes.decode("ascii")
        except UnicodeDecodeError:
            box_type = ""
        yield box_type, pos + header_size, box_end
        if box_end <= pos:
            break
        pos = box_end


def _parse_mvhd(payload: bytes) -> float | None:
    if len(payload) < 4:
        return None
    version = payload[0]
    if version == 0 and len(payload) >= 20:
        timescale, raw_duration = struct.unpack(">II", payload[12:20])
    elif version == 1 and len(payload) >= 32:
        timescale, raw_duration = struct.unpack(">IQ", payload[20:32])
    else:
        return None
    if timescale <= 0:
        return None
    return round(raw_duration / timescale, 3)


def _parse_tkhd_dimensions(payload: bytes) -> tuple[int, int] | None:
    if len(payload) < 4:
        return None
    version = payload[0]
    if version == 0 and len(payload) >= 84:
        matrix_offset = 40
        dim_offset = 76
    elif version == 1 and len(payload) >= 96:
        matrix_offset = 52
        dim_offset = 88
    else:
        return None

    matrix = struct.unpack(">9i", payload[matrix_offset : matrix_offset + 36])
    raw_w, raw_h = struct.unpack(">II", payload[dim_offset : dim_offset + 8])
    width = raw_w >> 16
    height = raw_h >> 16
    if width <= 0 or height <= 0:
        return None

    # Handle 90 / 270 degree rotation matrix stored by mobile cameras
    a, b, c, d = matrix[0], matrix[1], matrix[3], matrix[4]
    if a == 0 and d == 0 and b != 0 and c != 0:
        width, height = height, width
    return width, height


def inspect_mp4_metadata(video_path: Path) -> dict[str, Any]:
    """Read duration (seconds) and oriented display width/height from an MP4 file using stdlib."""
    result: dict[str, Any] = {"duration": None, "width": None, "height": None}
    path = Path(video_path)
    if not path.is_file():
        return result

    try:
        file_size = path.stat().st_size
        if file_size < 16:
            return result
        with path.open("rb") as handle:
            for box_type, moov_start, moov_end in _iter_mp4_boxes(handle, 0, file_size):
                if box_type != "moov":
                    continue
                for sub_type, sub_start, sub_end in _iter_mp4_boxes(handle, moov_start, moov_end):
                    if sub_type == "mvhd" and result["duration"] is None:
                        handle.seek(sub_start)
                        result["duration"] = _parse_mvhd(handle.read(min(sub_end - sub_start, 64)))
                    elif sub_type == "trak" and result["width"] is None:
                        for t_type, t_start, t_end in _iter_mp4_boxes(handle, sub_start, sub_end):
                            if t_type == "tkhd":
                                handle.seek(t_start)
                                dims = _parse_tkhd_dimensions(handle.read(min(t_end - t_start, 128)))
                                if dims:
                                    result["width"], result["height"] = dims
                                    break
                break
    except OSError:
        return result

    return result


def schedule_page_video(
    page_id: str,
    page_access_token: str,
    video_ref: str,
    scheduled_unix: int,
    base_dir: Path,
    title: str = "",
    description: str = "",
    thumbnail_ref: str = "",
    api_version: str = DEFAULT_API_VERSION,
) -> str:
    """Schedule a classic feed video via POST graph-video.facebook.com/{api_version}/{page_id}/videos."""
    version = (api_version or DEFAULT_API_VERSION).strip()
    url = f"https://graph-video.facebook.com/{version}/{page_id}/videos"
    ref = video_ref.strip()
    data: dict[str, str] = {
        "published": "false",
        "scheduled_publish_time": str(int(scheduled_unix)),
        "access_token": page_access_token,
    }
    if title:
        data["title"] = title
    if description:
        data["description"] = description

    with contextlib.ExitStack() as stack:
        files: dict[str, Any] = {}
        if is_http_url(ref):
            data["file_url"] = ref
        else:
            video_path = resolve_local_image(ref, base_dir)
            if not video_path.is_file():
                raise FileNotFoundError(f"Không tìm thấy file video: {video_path}")
            if video_path.stat().st_size <= 0:
                raise ValueError(f"File video bị rỗng (0 byte): {video_path}")
            mime_type, _ = mimetypes.guess_type(video_path.name)
            mime_type = mime_type or "video/mp4"
            vh = stack.enter_context(video_path.open("rb"))
            files["source"] = (video_path.name, vh, mime_type)

        thumb_clean = (thumbnail_ref or "").strip()
        if thumb_clean and not is_http_url(thumb_clean):
            thumb_path = resolve_local_image(thumb_clean, base_dir)
            if not thumb_path.is_file():
                raise FileNotFoundError(f"Không tìm thấy file ảnh thumbnail: {thumb_path}")
            if thumb_path.stat().st_size <= 0:
                raise ValueError(f"File ảnh thumbnail bị rỗng (0 byte): {thumb_path}")
            thumb_mime, _ = mimetypes.guess_type(thumb_path.name)
            thumb_mime = thumb_mime or "image/jpeg"
            th = stack.enter_context(thumb_path.open("rb"))
            files["thumb"] = (thumb_path.name, th, thumb_mime)

        response = _http_post(url, data=data, files=files or None, timeout=300)

    payload = _parse_meta_response(response)
    video_id = payload.get("id")
    if not video_id:
        raise MetaAPIError("Meta /videos response did not return a video id.", raw=payload)
    return str(video_id)


def schedule_page_reel(
    page_id: str,
    page_access_token: str,
    video_ref: str,
    scheduled_unix: int,
    base_dir: Path,
    title: str = "",
    description: str = "",
    api_version: str = DEFAULT_API_VERSION,
) -> str:
    """Schedule a Facebook Reel using Meta's 3-step video_reels + rupload.facebook.com workflow."""
    version = (api_version or DEFAULT_API_VERSION).strip()
    reels_url = f"{_graph_base(version)}/{page_id}/video_reels"
    ref = video_ref.strip()

    # Step 1: Initialize upload session
    start_resp = _http_post(
        reels_url,
        data={
            "upload_phase": "start",
            "access_token": page_access_token,
        },
        timeout=30,
    )
    start_data = _parse_meta_response(start_resp)
    video_id = str(start_data.get("video_id") or "").strip()
    if not video_id:
        raise MetaAPIError("Meta /video_reels start response did not return video_id.", raw=start_data)
    upload_url = str(
        start_data.get("upload_url") or f"https://rupload.facebook.com/video-upload/{version}/{video_id}"
    )

    # Step 2: Upload binary or URL via rupload (requires exact OAuth header scheme)
    if is_http_url(ref):
        upload_resp = _http_post(
            upload_url,
            headers={
                "Authorization": f"OAuth {page_access_token}",
                "file_url": ref,
            },
            timeout=180,
        )
    else:
        video_path = resolve_local_image(ref, base_dir)
        if not video_path.is_file():
            raise FileNotFoundError(f"Không tìm thấy file Reel: {video_path}")
        file_size = video_path.stat().st_size
        if file_size <= 0:
            raise ValueError(f"File Reel bị rỗng (0 byte): {video_path}")
        with video_path.open("rb") as handle:
            upload_resp = _http_post(
                upload_url,
                headers={
                    "Authorization": f"OAuth {page_access_token}",
                    "offset": "0",
                    "file_size": str(file_size),
                },
                data=handle,
                timeout=300,
            )
    _parse_meta_response(upload_resp)

    # Step 3: Finalize and schedule Reel
    finish_data: dict[str, str] = {
        "upload_phase": "finish",
        "video_id": video_id,
        "video_state": "SCHEDULED",
        "scheduled_publish_time": str(int(scheduled_unix)),
        "access_token": page_access_token,
    }
    if title:
        finish_data["title"] = title
    if description:
        finish_data["description"] = description

    finish_resp = _http_post(reels_url, data=finish_data, timeout=60)
    _parse_meta_response(finish_resp)
    return video_id
