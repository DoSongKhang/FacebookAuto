"""Unit tests for fb_client, auth_token, and schedule_posts (offline, mocked HTTP)."""

from __future__ import annotations

import csv
import datetime
import io
import json
import os
import stat
import struct
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import auth_token  # noqa: E402
import fb_client  # noqa: E402
import schedule_posts  # noqa: E402
import sync_google_hub  # noqa: E402


def _make_response(status_code: int, payload: dict) -> mock.MagicMock:
    resp = mock.MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


class TestEnvAndHelpers(unittest.TestCase):
    def test_mask_token(self) -> None:
        self.assertEqual(fb_client.mask_token(""), "")
        self.assertEqual(fb_client.mask_token("short"), "****")
        self.assertEqual(
            fb_client.mask_token("EAA1234567890WXYZ"),
            "EAA123...WXYZ",
        )

    def test_load_and_save_env_preserves_comments_and_sets_0600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "# Comment line\n"
                "META_APP_ID='111'\n"
                'META_PAGE_ID="222"\n'
                "EXISTING_KEY=keep_me\n",
                encoding="utf-8",
            )

            with mock.patch.dict(os.environ, {}, clear=True):
                loaded = fb_client.load_env(env_path)
                self.assertEqual(loaded["META_APP_ID"], "111")
                self.assertEqual(loaded["META_PAGE_ID"], "222")
                self.assertEqual(loaded["EXISTING_KEY"], "keep_me")

                fb_client.save_env(
                    {
                        "META_PAGE_ID": "999",
                        "META_PAGE_ACCESS_TOKEN": "EAATESTTOKEN12345",
                    },
                    env_path=env_path,
                )

                updated_text = env_path.read_text(encoding="utf-8")
                self.assertIn("# Comment line", updated_text)
                self.assertIn("EXISTING_KEY=keep_me", updated_text)
                self.assertIn("META_PAGE_ID=999", updated_text)
                self.assertIn("META_PAGE_ACCESS_TOKEN=EAATESTTOKEN12345", updated_text)

                mode = stat.S_IMODE(env_path.stat().st_mode)
                self.assertEqual(mode, 0o600)


class TestMetaClientAPI(unittest.TestCase):
    def test_exchange_and_fetch_pages_with_pagination(self) -> None:
        with mock.patch("fb_client.requests.get") as mock_get:
            mock_get.return_value = _make_response(
                200,
                {"access_token": "LONG_USER_TOKEN", "token_type": "bearer"},
            )
            res = fb_client.exchange_to_long_lived_user_token("app1", "sec1", "short_tok")
            self.assertEqual(res["access_token"], "LONG_USER_TOKEN")
            called_params = mock_get.call_args.kwargs["params"]
            self.assertEqual(called_params["grant_type"], "fb_exchange_token")
            self.assertEqual(called_params["fb_exchange_token"], "short_tok")

        with mock.patch("fb_client.requests.get") as mock_get:
            mock_get.side_effect = [
                _make_response(
                    200,
                    {
                        "data": [{"id": "p1", "name": "Page 1", "access_token": "tok1"}],
                        "paging": {"next": "https://graph.facebook.com/v27.0/me/accounts?after=abc"},
                    },
                ),
                _make_response(
                    200,
                    {
                        "data": [{"id": "p2", "name": "Page 2", "access_token": "tok2"}],
                    },
                ),
            ]
            pages = fb_client.fetch_managed_pages("LONG_USER_TOKEN")
            self.assertEqual(len(pages), 2)
            self.assertEqual([p["id"] for p in pages], ["p1", "p2"])
            self.assertIsNone(mock_get.call_args_list[1].kwargs["params"])

    def test_debug_token_and_error_190(self) -> None:
        with mock.patch("fb_client.requests.get") as mock_get:
            mock_get.return_value = _make_response(
                200,
                {
                    "data": {
                        "is_valid": True,
                        "expires_at": 0,
                        "scopes": ["pages_show_list", "pages_manage_posts"],
                    }
                },
            )
            info = fb_client.debug_token("page_tok", "app1", "sec1")
            self.assertTrue(info["is_valid"])
            self.assertEqual(info["expires_at"], 0)

        with mock.patch("fb_client.requests.get") as mock_get:
            mock_get.return_value = _make_response(
                400,
                {
                    "error": {
                        "message": "Session has expired",
                        "type": "OAuthException",
                        "code": 190,
                        "error_subcode": 463,
                    }
                },
            )
            with self.assertRaises(fb_client.MetaAPIError) as ctx:
                fb_client.verify_page_token("1431210013415131", "expired_tok")
            self.assertTrue(ctx.exception.is_token_expired)
            self.assertEqual(ctx.exception.code, 190)


class TestAuthTokenCLI(unittest.TestCase):
    def test_exchange_cli_saves_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "auth_token.exchange_to_long_lived_user_token",
                    return_value={"access_token": "LONG_USER_123"},
                ),
                mock.patch(
                    "auth_token.fetch_managed_pages",
                    return_value=[
                        {
                            "id": "1431210013415131",
                            "name": "Auto Bot Test",
                            "access_token": "PERMANENT_PAGE_TOKEN_XYZ_9999",
                        }
                    ],
                ),
                mock.patch(
                    "auth_token.debug_token",
                    return_value={
                        "is_valid": True,
                        "expires_at": 0,
                        "data_access_expires_at": 0,
                        "scopes": [
                            "pages_show_list",
                            "pages_read_engagement",
                            "pages_manage_posts",
                        ],
                    },
                ),
                mock.patch(
                    "auth_token.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = auth_token.main(
                        [
                            "--exchange",
                            "--app-id",
                            "4533835583534625",
                            "--app-secret",
                            "SECRET_ABC",
                            "--page-id",
                            "1431210013415131",
                            "--short-token",
                            "SHORT_USER_TOK",
                            "--env-file",
                            str(env_path),
                        ]
                    )
                self.assertEqual(rc, 0)
                output = buf.getvalue()
                self.assertIn("PERMAN...9999", output)
                self.assertNotIn("PERMANENT_PAGE_TOKEN_XYZ_9999", output)
                saved = fb_client.load_env(env_path)
                self.assertEqual(saved["META_PAGE_ACCESS_TOKEN"], "PERMANENT_PAGE_TOKEN_XYZ_9999")
                self.assertEqual(saved["META_APP_SECRET"], "SECRET_ABC")

    def test_exchange_cli_detects_pasted_page_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "auth_token.exchange_to_long_lived_user_token",
                    return_value={"access_token": "SOME_TOKEN"},
                ),
                mock.patch("auth_token.fetch_managed_pages", return_value=[]),
                mock.patch(
                    "auth_token.debug_token",
                    return_value={"type": "PAGE", "is_valid": True},
                ),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = auth_token.main(
                        [
                            "--exchange",
                            "--app-id",
                            "4533835583534625",
                            "--app-secret",
                            "SECRET_ABC",
                            "--short-token",
                            "SHORT_PAGE_TOK",
                            "--env-file",
                            str(env_path),
                        ]
                    )
                self.assertEqual(rc, 1)
                self.assertIn("Page Access Token", buf.getvalue())

    def test_check_cli_reports_valid_and_expired(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            fb_client.save_env(
                {
                    "META_APP_ID": "4533835583534625",
                    "META_APP_SECRET": "SECRET_ABC",
                    "META_PAGE_ID": "1431210013415131",
                    "META_PAGE_ACCESS_TOKEN": "EAALONG_VALID_TOKEN_1234",
                },
                env_path=env_path,
            )

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "auth_token.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch(
                    "auth_token.debug_token",
                    return_value={
                        "is_valid": True,
                        "expires_at": 0,
                        "data_access_expires_at": 0,
                        "scopes": ["pages_show_list", "pages_read_engagement", "pages_manage_posts"],
                    },
                ),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = auth_token.main(["--check", "--env-file", str(env_path)])
                self.assertEqual(rc, 0)
                self.assertIn("expires_at=0", buf.getvalue())

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "auth_token.verify_page_token",
                    side_effect=fb_client.MetaAPIError("Expired", status_code=400, code=190),
                ),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = auth_token.main(["--check", "--env-file", str(env_path)])
                self.assertEqual(rc, 1)
                self.assertIn("Error 190", buf.getvalue())


class TestSchedulePosts(unittest.TestCase):
    def test_parse_scheduled_time(self) -> None:
        now = datetime.datetime(2026, 11, 28, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))

        dt_m, warns_m = schedule_posts.parse_scheduled_time("+15m", now=now)
        self.assertEqual(dt_m, now + datetime.timedelta(minutes=15))
        self.assertEqual(warns_m, [])

        dt_h, _ = schedule_posts.parse_scheduled_time("+2h", now=now)
        self.assertEqual(dt_h, now + datetime.timedelta(hours=2))

        dt_d, _ = schedule_posts.parse_scheduled_time("+1d", now=now)
        self.assertEqual(dt_d, now + datetime.timedelta(days=1))

        dt_abs, _ = schedule_posts.parse_scheduled_time("2026-11-28 12:30", now=now)
        self.assertEqual(dt_abs.hour, 12)
        self.assertEqual(dt_abs.minute, 30)

        dt_iso, _ = schedule_posts.parse_scheduled_time("2026-11-29T09:00:00+07:00", now=now)
        self.assertEqual(dt_iso.day, 29)

        _, boundary_warns = schedule_posts.parse_scheduled_time("+10m", now=now)
        self.assertEqual(len(boundary_warns), 1)

        with self.assertRaises(ValueError):
            schedule_posts.parse_scheduled_time("+5m", now=now)

        with self.assertRaises(ValueError):
            schedule_posts.parse_scheduled_time("+76d", now=now)

        with self.assertRaises(ValueError):
            schedule_posts.parse_scheduled_time("not-a-date", now=now)

    def test_validate_images(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            valid_img = base / "pic.png"
            valid_img.write_bytes(b"\x89PNG\r\n\x1a\n1234")
            empty_img = base / "empty.jpg"
            empty_img.write_bytes(b"")
            bad_ext = base / "doc.txt"
            bad_ext.write_text("hello", encoding="utf-8")

            errs, label = schedule_posts.validate_images(
                ["https://example.com/a.jpg", "pic.png"], base_dir=base
            )
            self.assertEqual(errs, [])
            self.assertEqual(label, "Ảnh URL+Local (2)")

            errs_missing, _ = schedule_posts.validate_images(["missing.png"], base_dir=base)
            self.assertEqual(len(errs_missing), 1)

            errs_empty, _ = schedule_posts.validate_images(["empty.jpg"], base_dir=base)
            self.assertEqual(len(errs_empty), 1)

            errs_ext, _ = schedule_posts.validate_images(["doc.txt"], base_dir=base)
            self.assertEqual(len(errs_ext), 1)

    def test_dry_run_does_not_post_or_modify_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            img = base / "test.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n123")
            csv_path = base / "plan.csv"
            with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["id", "scheduled_time", "message", "images", "status", "post_id", "error"],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "id": "p1",
                        "scheduled_time": "+15m",
                        "message": "Dry run text",
                        "images": "test.png|https://example.com/img.png",
                        "status": "",
                        "post_id": "",
                        "error": "",
                    }
                )
            before_bytes = csv_path.read_bytes()

            with mock.patch("fb_client.requests.post") as mock_post:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = schedule_posts.main(
                        [str(csv_path), "--dry-run", "--skip-token-check"]
                    )
                self.assertEqual(rc, 0)
                mock_post.assert_not_called()
            self.assertEqual(csv_path.read_bytes(), before_bytes)

    def test_live_mode_text_multiphoto_skip_and_error_190(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_path = base / ".env"
            fb_client.save_env(
                {
                    "META_PAGE_ID": "1431210013415131",
                    "META_PAGE_ACCESS_TOKEN": "EAATOKEN_GOOD_1234",
                    "META_API_VERSION": "v27.0",
                },
                env_path=env_path,
            )
            local_img = base / "local.png"
            local_img.write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNG")

            csv_path = base / "batch.csv"
            rows = [
                {
                    "id": "already_done",
                    "scheduled_time": "+15m",
                    "message": "Already scheduled",
                    "images": "",
                    "status": "scheduled",
                    "post_id": "old_1",
                    "error": "",
                },
                {
                    "id": "text_only",
                    "scheduled_time": "+20m",
                    "message": "Text post",
                    "images": "",
                    "status": "",
                    "post_id": "",
                    "error": "",
                },
                {
                    "id": "multi_photo",
                    "scheduled_time": "+25m",
                    "message": "Multi photo post",
                    "images": "local.png|https://example.com/remote.jpg",
                    "status": "",
                    "post_id": "",
                    "error": "",
                },
            ]
            with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(
                    f,
                    fieldnames=["id", "scheduled_time", "message", "images", "status", "post_id", "error"],
                )
                writer.writeheader()
                writer.writerows(rows)

            post_calls: list[tuple[str, dict, object]] = []

            def fake_post(url: str, data=None, files=None, timeout=None):
                post_calls.append((url, dict(data or {}), files))
                if url.endswith("/photos"):
                    idx = sum(1 for u, _, _ in post_calls if u.endswith("/photos"))
                    return _make_response(200, {"id": f"photo_id_{idx}"})
                if url.endswith("/feed"):
                    idx = sum(1 for u, _, _ in post_calls if u.endswith("/feed"))
                    return _make_response(200, {"id": f"1431210013415131_post_{idx}"})
                raise AssertionError(f"Unexpected URL: {url}")

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "schedule_posts.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch("fb_client.requests.post", side_effect=fake_post),
                mock.patch("schedule_posts.time.sleep"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = schedule_posts.main(
                        [str(csv_path), "--env-file", str(env_path), "--delay", "0"]
                    )
                self.assertEqual(rc, 0)

            # Verify HTTP calls: 1 /feed for text_only, 2 /photos + 1 /feed for multi_photo
            self.assertEqual(len(post_calls), 4)
            # Call 0: text_only -> /feed
            self.assertTrue(post_calls[0][0].endswith("/1431210013415131/feed"))
            self.assertEqual(post_calls[0][1]["published"], "false")
            self.assertEqual(post_calls[0][1]["message"], "Text post")
            self.assertNotIn("attached_media[0]", post_calls[0][1])

            # Call 1: local.png -> /photos multipart
            self.assertTrue(post_calls[1][0].endswith("/1431210013415131/photos"))
            self.assertEqual(post_calls[1][1]["published"], "false")
            self.assertIn("source", post_calls[1][2])

            # Call 2: URL -> /photos url param
            self.assertTrue(post_calls[2][0].endswith("/1431210013415131/photos"))
            self.assertEqual(post_calls[2][1]["url"], "https://example.com/remote.jpg")
            self.assertEqual(post_calls[2][1]["published"], "false")

            # Call 3: multi_photo -> /feed with attached_media
            self.assertTrue(post_calls[3][0].endswith("/1431210013415131/feed"))
            self.assertEqual(
                json.loads(post_calls[3][1]["attached_media[0]"]),
                {"media_fbid": "photo_id_1"},
            )
            self.assertEqual(
                json.loads(post_calls[3][1]["attached_media[1]"]),
                {"media_fbid": "photo_id_2"},
            )

            # Check CSV persisted states
            _, updated_rows = schedule_posts.read_csv_rows(csv_path)
            self.assertEqual(updated_rows[0]["post_id"], "old_1")
            self.assertEqual(updated_rows[1]["status"], "scheduled")
            self.assertEqual(updated_rows[1]["post_id"], "1431210013415131_post_1")
            self.assertEqual(updated_rows[2]["status"], "scheduled")
            self.assertEqual(updated_rows[2]["post_id"], "1431210013415131_post_2")

            # Verify --force re-schedules rows and Error 190 aborts batch immediately
            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "schedule_posts.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch(
                    "fb_client.requests.post",
                    return_value=_make_response(
                        400,
                        {"error": {"message": "Token revoked", "code": 190}},
                    ),
                ) as mock_post_err,
                mock.patch("schedule_posts.time.sleep"),
            ):
                buf_err = io.StringIO()
                with redirect_stdout(buf_err):
                    rc_err = schedule_posts.main(
                        [str(csv_path), "--env-file", str(env_path), "--force", "--delay", "0"]
                    )
                self.assertEqual(rc_err, 1)
                # Aborts after first Error 190 without trying rows 2 and 3
                self.assertEqual(mock_post_err.call_count, 1)
                _, err_rows = schedule_posts.read_csv_rows(csv_path)
                self.assertEqual(err_rows[0]["status"], "failed")
                self.assertIn("190", err_rows[0]["error"])


def _mp4_box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _build_synthetic_mp4(
    duration_sec: float,
    width: int,
    height: int,
    rotated_90: bool = False,
) -> bytes:
    ftyp = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    mvhd_payload = (
        struct.pack(">4sIIII", b"\x00\x00\x00\x00", 0, 0, 1000, int(duration_sec * 1000))
        + b"\x00" * 80
    )
    mvhd = _mp4_box(b"mvhd", mvhd_payload)

    if rotated_90:
        matrix = (0, 0x00010000, 0, -0x00010000, 0, 0, 0, 0, 0x40000000)
    else:
        matrix = (0x00010000, 0, 0, 0, 0x00010000, 0, 0, 0, 0x40000000)

    tkhd_payload = (
        b"\x00" * 40
        + struct.pack(">9i", *matrix)
        + struct.pack(">II", width << 16, height << 16)
    )
    trak = _mp4_box(b"trak", _mp4_box(b"tkhd", tkhd_payload))
    moov = _mp4_box(b"moov", mvhd + trak)
    return ftyp + moov


class TestMP4MetadataAndVideoReels(unittest.TestCase):
    def test_inspect_mp4_metadata_vertical_rotated_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vertical_mp4 = base / "vertical.mp4"
            vertical_mp4.write_bytes(_build_synthetic_mp4(30.5, 1080, 1920))
            meta_v = fb_client.inspect_mp4_metadata(vertical_mp4)
            self.assertAlmostEqual(meta_v["duration"], 30.5, places=2)
            self.assertEqual((meta_v["width"], meta_v["height"]), (1080, 1920))

            rotated_mp4 = base / "rotated.mp4"
            rotated_mp4.write_bytes(_build_synthetic_mp4(15.0, 1920, 1080, rotated_90=True))
            meta_r = fb_client.inspect_mp4_metadata(rotated_mp4)
            self.assertAlmostEqual(meta_r["duration"], 15.0, places=2)
            self.assertEqual((meta_r["width"], meta_r["height"]), (1080, 1920))

            bad_file = base / "not_mp4.mp4"
            bad_file.write_bytes(b"not a valid mp4 file")
            meta_bad = fb_client.inspect_mp4_metadata(bad_file)
            self.assertIsNone(meta_bad["duration"])
            self.assertIsNone(meta_bad["width"])
            self.assertIsNone(meta_bad["height"])

    def test_schedule_page_video_local_with_thumb_and_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            vid = base / "clip.mp4"
            vid.write_bytes(b"FAKE_VIDEO_DATA")
            thumb = base / "thumb.jpg"
            thumb.write_bytes(b"FAKE_THUMB_DATA")

            captured: list[dict] = []

            def fake_post(url: str, data=None, files=None, timeout=None):
                captured.append(
                    {
                        "url": url,
                        "data": dict(data or {}),
                        "files_keys": sorted((files or {}).keys()),
                    }
                )
                return _make_response(200, {"id": f"vid_{len(captured)}"})

            with mock.patch("fb_client.requests.post", side_effect=fake_post):
                vid_id_1 = fb_client.schedule_page_video(
                    page_id="1431210013415131",
                    page_access_token="TOK_123",
                    video_ref="clip.mp4",
                    scheduled_unix=1800000000,
                    base_dir=base,
                    title="Tiêu đề video",
                    description="Mô tả video",
                    thumbnail_ref="thumb.jpg",
                )
                vid_id_2 = fb_client.schedule_page_video(
                    page_id="1431210013415131",
                    page_access_token="TOK_123",
                    video_ref="https://cdn.example.com/clip.mp4",
                    scheduled_unix=1800000600,
                    base_dir=base,
                )

            self.assertEqual(vid_id_1, "vid_1")
            self.assertEqual(
                captured[0]["url"],
                "https://graph-video.facebook.com/v27.0/1431210013415131/videos",
            )
            self.assertEqual(captured[0]["data"]["published"], "false")
            self.assertEqual(captured[0]["data"]["title"], "Tiêu đề video")
            self.assertEqual(captured[0]["data"]["description"], "Mô tả video")
            self.assertEqual(captured[0]["files_keys"], ["source", "thumb"])

            self.assertEqual(vid_id_2, "vid_2")
            self.assertEqual(captured[1]["data"]["file_url"], "https://cdn.example.com/clip.mp4")
            self.assertEqual(captured[1]["files_keys"], [])

    def test_schedule_page_reel_3step_rupload_oauth_header(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            reel = base / "reel.mp4"
            reel_bytes = _build_synthetic_mp4(25.0, 1080, 1920)
            reel.write_bytes(reel_bytes)

            calls: list[dict] = []

            def fake_post(url: str, data=None, headers=None, timeout=None):
                calls.append(
                    {
                        "url": url,
                        "data_is_dict": isinstance(data, dict),
                        "data": dict(data) if isinstance(data, dict) else "<stream>",
                        "headers": dict(headers or {}),
                    }
                )
                if len(calls) == 1:
                    return _make_response(
                        200,
                        {
                            "video_id": "reel_vid_999",
                            "upload_url": "https://rupload.facebook.com/video-upload/v27.0/reel_vid_999",
                        },
                    )
                return _make_response(200, {"success": True})

            with mock.patch("fb_client.requests.post", side_effect=fake_post):
                vid_id = fb_client.schedule_page_reel(
                    page_id="1431210013415131",
                    page_access_token="PAGE_TOK_SECRET",
                    video_ref="reel.mp4",
                    scheduled_unix=1800001200,
                    base_dir=base,
                    title="Reel Hải Sản",
                    description="Caption #reels",
                )

            self.assertEqual(vid_id, "reel_vid_999")
            self.assertEqual(len(calls), 3)

            # Step 1: start
            self.assertTrue(calls[0]["url"].endswith("/1431210013415131/video_reels"))
            self.assertEqual(calls[0]["data"]["upload_phase"], "start")

            # Step 2: rupload MUST use Authorization: OAuth <token>
            self.assertEqual(
                calls[1]["url"],
                "https://rupload.facebook.com/video-upload/v27.0/reel_vid_999",
            )
            self.assertEqual(calls[1]["headers"]["Authorization"], "OAuth PAGE_TOK_SECRET")
            self.assertEqual(calls[1]["headers"]["offset"], "0")
            self.assertEqual(calls[1]["headers"]["file_size"], str(len(reel_bytes)))

            # Step 3: finish with SCHEDULED
            self.assertTrue(calls[2]["url"].endswith("/1431210013415131/video_reels"))
            self.assertEqual(calls[2]["data"]["upload_phase"], "finish")
            self.assertEqual(calls[2]["data"]["video_id"], "reel_vid_999")
            self.assertEqual(calls[2]["data"]["video_state"], "SCHEDULED")
            self.assertEqual(calls[2]["data"]["scheduled_publish_time"], "1800001200")
            self.assertEqual(calls[2]["data"]["description"], "Caption #reels")


class TestElevenColumnContractAndApprovalGate(unittest.TestCase):
    def test_only_ready_gate_and_video_reel_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            good_reel = base / "good_reel.mp4"
            good_reel.write_bytes(_build_synthetic_mp4(30.0, 1080, 1920))
            long_reel = base / "long_reel.mp4"
            long_reel.write_bytes(_build_synthetic_mp4(120.0, 1080, 1920))
            horiz_reel = base / "horiz_reel.mp4"
            horiz_reel.write_bytes(_build_synthetic_mp4(20.0, 1920, 1080))
            good_vid = base / "good_vid.mov"
            good_vid.write_bytes(b"MOV_DATA")

            now = datetime.datetime(2026, 11, 28, 10, 0, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
            rows = [
                {"id": "d1", "post_type": "text", "scheduled_time": "+20m", "message": "Draft", "status": "draft"},
                {"id": "r1", "post_type": "text", "scheduled_time": "+20m", "message": "Review", "status": "review"},
                {"id": "c1", "post_type": "text", "scheduled_time": "+20m", "message": "Cancelled", "status": "cancelled"},
                {"id": "b1", "post_type": "text", "scheduled_time": "+20m", "message": "Blank", "status": ""},
                {
                    "id": "ok_reel",
                    "post_type": "reel",
                    "scheduled_time": "+2d",
                    "title": "Reel OK",
                    "message": "Caption",
                    "media_links": "good_reel.mp4",
                    "status": "ready",
                },
                {
                    "id": "bad_long",
                    "post_type": "reel",
                    "scheduled_time": "+2d",
                    "message": "Too long",
                    "media_links": "long_reel.mp4",
                    "status": "ready",
                },
                {
                    "id": "bad_horiz",
                    "post_type": "reel",
                    "scheduled_time": "+2d",
                    "message": "Horizontal",
                    "media_links": "horiz_reel.mp4",
                    "status": "ready",
                },
                {
                    "id": "bad_vid_window",
                    "post_type": "video",
                    "scheduled_time": "+35d",
                    "message": "Too far ahead",
                    "media_links": "good_vid.mov",
                    "status": "ready",
                },
            ]

            planned, skipped = schedule_posts.build_plan(rows, base_dir=base, now=now, only_ready=True)
            self.assertEqual(skipped, 4)
            self.assertEqual([p.row_id for p in planned], ["ok_reel", "bad_long", "bad_horiz", "bad_vid_window"])
            self.assertEqual(planned[0].errors, [])
            self.assertTrue(any("90" in e for e in planned[1].errors))
            self.assertTrue(any("9:16" in e for e in planned[2].errors))
            self.assertTrue(any("29 ngày" in e for e in planned[3].errors))

    def test_live_dispatch_video_and_reel_updates_csv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_path = base / ".env"
            fb_client.save_env(
                {
                    "META_PAGE_ID": "1431210013415131",
                    "META_PAGE_ACCESS_TOKEN": "EAATOK_GOOD_5678",
                },
                env_path=env_path,
            )
            vid = base / "clip.mp4"
            vid.write_bytes(_build_synthetic_mp4(45.0, 1280, 720))
            reel = base / "reel.mp4"
            reel.write_bytes(_build_synthetic_mp4(20.0, 1080, 1920))

            csv_path = base / "hub.csv"
            headers = sync_google_hub.CANONICAL_HEADERS
            rows = [
                {
                    "id": "skip_draft",
                    "post_type": "text",
                    "scheduled_time": "+20m",
                    "title": "",
                    "message": "Ignore me",
                    "media_links": "",
                    "thumbnail_link": "",
                    "target_page": "",
                    "status": "draft",
                    "post_id": "",
                    "error": "",
                },
                {
                    "id": "vid_1",
                    "post_type": "video",
                    "scheduled_time": "+25m",
                    "title": "Video test",
                    "message": "Video desc",
                    "media_links": "clip.mp4",
                    "thumbnail_link": "",
                    "target_page": "",
                    "status": "ready",
                    "post_id": "",
                    "error": "",
                },
                {
                    "id": "reel_1",
                    "post_type": "reel",
                    "scheduled_time": "+30m",
                    "title": "Reel test",
                    "message": "Reel desc",
                    "media_links": "reel.mp4",
                    "thumbnail_link": "",
                    "target_page": "999888777",
                    "status": "ready",
                    "post_id": "",
                    "error": "",
                },
            ]
            with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=headers)
                writer.writeheader()
                writer.writerows(rows)

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "schedule_posts.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch("schedule_posts.schedule_page_video", return_value="fb_vid_111") as mock_vid,
                mock.patch("schedule_posts.schedule_page_reel", return_value="fb_reel_222") as mock_reel,
                mock.patch("schedule_posts.time.sleep"),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = schedule_posts.main(
                        [str(csv_path), "--only-ready", "--env-file", str(env_path), "--delay", "0"]
                    )
                self.assertEqual(rc, 0)
                mock_vid.assert_called_once()
                mock_reel.assert_called_once()
                self.assertEqual(mock_reel.call_args.kwargs["page_id"], "999888777")

            _, out_rows = schedule_posts.read_csv_rows(csv_path)
            self.assertEqual(out_rows[0]["status"], "draft")
            self.assertEqual(out_rows[1]["status"], "scheduled")
            self.assertEqual(out_rows[1]["post_id"], "fb_vid_111")
            self.assertEqual(out_rows[2]["status"], "scheduled")
            self.assertEqual(out_rows[2]["post_id"], "fb_reel_222")


class TestSyncGoogleHub(unittest.TestCase):
    def test_extract_drive_file_id_and_markdown_links(self) -> None:
        self.assertEqual(
            sync_google_hub.extract_drive_file_id("https://drive.google.com/file/d/1AbC_dEf-12345/view?usp=sharing"),
            "1AbC_dEf-12345",
        )
        self.assertEqual(
            sync_google_hub.extract_drive_file_id("https://drive.google.com/open?id=9ZyX_wVu-67890"),
            "9ZyX_wVu-67890",
        )
        self.assertEqual(
            sync_google_hub.extract_drive_file_id(
                "[tom_nuong.jpg](https://drive.google.com/uc?export=download&id=FileIdViaMdLink_99)"
            ),
            "FileIdViaMdLink_99",
        )
        self.assertIsNone(sync_google_hub.extract_drive_file_id("just_a_filename.jpg"))

    def test_parse_sheet_table_and_build_status_batch_ops(self) -> None:
        rows_2d = [
            sync_google_hub.CANONICAL_HEADERS,
            [
                "20261201_01",
                "photo",
                "2026-12-01 10:00",
                "",
                "Caption",
                "[img1.jpg](https://drive.google.com/file/d/FILE_ID_1/view)|[img2.jpg](https://drive.google.com/file/d/FILE_ID_2/view)",
                "",
                "",
                "ready",
                "",
                "",
            ],
            ["", "", ""],  # blank row should be skipped
        ]
        headers, parsed = sync_google_hub.parse_sheet_table(rows_2d)
        self.assertEqual(headers, sync_google_hub.CANONICAL_HEADERS)
        self.assertEqual(len(parsed), 1)
        sheet_row_num, row_dict = parsed[0]
        self.assertEqual(sheet_row_num, 2)
        self.assertEqual(
            row_dict["media_links"],
            "https://drive.google.com/file/d/FILE_ID_1/view|https://drive.google.com/file/d/FILE_ID_2/view",
        )

        ops = sync_google_hub.build_status_batch_ops(
            tab_name="Content_Calendar",
            headers=headers,
            sheet_row_num=2,
            status="scheduled",
            post_id="143121_999",
            error="",
        )
        self.assertEqual(len(ops), 1)
        self.assertEqual(ops[0]["op"], "write")
        self.assertEqual(ops[0]["range"], "Content_Calendar!I2:K2")
        self.assertEqual(ops[0]["data"], [["scheduled", "143121_999", ""]])
        self.assertNotIn("values", ops[0])

    def test_end_to_end_live_sync_only_ready_and_cleans_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_path = base / ".env"
            cache_dir = base / ".cache" / "media"
            fb_client.save_env(
                {
                    "META_PAGE_ID": "1431210013415131",
                    "META_PAGE_ACCESS_TOKEN": "EAATOK_HUB_9999",
                    "GOOGLE_DRIVE_FOLDER_ID": "HUB_FOLDER_1",
                    "GOOGLE_SHEET_ID": "SHEET_ID_1",
                    "GOOGLE_SHEET_TAB": "Content_Calendar",
                },
                env_path=env_path,
            )

            sheet_rows = [
                sync_google_hub.CANONICAL_HEADERS,
                [
                    "20261201_01",
                    "text",
                    "+20m",
                    "",
                    "Still draft",
                    "",
                    "",
                    "",
                    "draft",
                    "",
                    "",
                ],
                [
                    "20261201_02",
                    "reel",
                    "+25m",
                    "Reel Hai San",
                    "Caption reel",
                    "[reel.mp4](https://drive.google.com/file/d/DRIVE_REEL_1/view)",
                    "",
                    "",
                    "ready",
                    "",
                    "",
                ],
            ]

            batch_payloads: list[list[dict]] = []

            def fake_runner(cmd: list[str]) -> str:
                if cmd[:3] == ["gsheets", "readonly", "read-links"]:
                    return json.dumps(sheet_rows)
                if cmd[:3] == ["gdrive", "readonly", "info"]:
                    raise AssertionError("gdrive readonly info should be skipped when magic bytes identify MP4!")
                if cmd[:3] == ["gdrive", "readonly", "download"]:
                    out_idx = cmd.index("--out") + 1
                    dest = Path(cmd[out_idx])
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(_build_synthetic_mp4(25.0, 1080, 1920))
                    return "downloaded"
                if cmd[:3] == ["gsheets", "mutate", "batch"]:
                    f_idx = cmd.index("-f") + 1
                    batch_payloads.append(json.loads(Path(cmd[f_idx]).read_text(encoding="utf-8")))
                    return "ok"
                raise AssertionError(f"Unexpected CLI call: {cmd}")

            args = sync_google_hub.build_parser().parse_args(
                ["--env-file", str(env_path), "--delay", "0"]
            )

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch("sync_google_hub.CACHE_DIR", cache_dir),
                mock.patch(
                    "sync_google_hub.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch("schedule_posts.schedule_page_reel", return_value="reel_post_777") as mock_reel,
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = sync_google_hub.run_sync(args, runner=fake_runner)

            self.assertEqual(rc, 0)
            mock_reel.assert_called_once()
            self.assertEqual(len(batch_payloads), 1)
            self.assertEqual(batch_payloads[0][0]["range"], "Content_Calendar!I3:K3")
            self.assertEqual(batch_payloads[0][0]["data"], [["scheduled", "reel_post_777", ""]])
            self.assertIn("Thời gian:", buf.getvalue())
            # Cache cleaned up after successful publish
            self.assertFalse((cache_dir / "20261201_02").exists())


class TestPerformanceOptimizations(unittest.TestCase):
    def test_detect_media_extension_magic_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases = [
                ("a.bin", b"\xff\xd8\xff\xe0rest", ".jpg"),
                ("b.bin", b"\x89PNG\r\n\x1a\nrest", ".png"),
                ("c.bin", b"GIF89arest", ".gif"),
                ("d.bin", b"RIFF1234WEBPrest", ".webp"),
                ("e.bin", b"\x00\x00\x00\x18ftypisom", ".mp4"),
                ("f.bin", b"\x00\x00\x00\x14ftypqt  ", ".mov"),
                ("g.bin", b"unknown-bytes-0000", None),
            ]
            for name, content, expected in cases:
                p = base / name
                p.write_bytes(content)
                self.assertEqual(fb_client.detect_media_extension(p), expected)

    def test_http_keepalive_session_and_mock_fallback(self) -> None:
        fake_session = mock.MagicMock()
        fake_session.post.return_value = _make_response(200, {"id": "post_via_session"})
        with mock.patch("fb_client._get_http_session", return_value=fake_session):
            post_id = fb_client.schedule_page_post("123", "tok", "hi", 1800000000)
        self.assertEqual(post_id, "post_via_session")
        fake_session.post.assert_called_once()

        with mock.patch("fb_client.requests.post", return_value=_make_response(200, {"id": "post_via_patch"})):
            post_id_patched = fb_client.schedule_page_post("123", "tok", "hi", 1800000000)
        self.assertEqual(post_id_patched, "post_via_patch")

    def test_parallel_multi_photo_preserves_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            imgs = []
            for idx in range(3):
                p = base / f"img_{idx}.jpg"
                p.write_bytes(b"\xff\xd8\xff\xe0IMG")
                imgs.append(p.name)

            now = datetime.datetime(2026, 11, 29, 12, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=7)))
            item = schedule_posts.PlannedRow(
                row_index=1,
                row_id="multi_1",
                raw_row={},
                scheduled_dt=now + datetime.timedelta(minutes=20),
                scheduled_unix=1800000000,
                message="Multi photo order test",
                images=imgs,
                post_type="Ảnh local (3)",
                warnings=[],
                errors=[],
                post_kind="photo",
            )

            def fake_upload(page_id, page_access_token, image_ref, base_dir, api_version="v27.0"):
                # Deliberately make img_0 slowest and img_2 fastest
                idx = int(image_ref.split("_")[1].split(".")[0])
                time.sleep(0.03 * (2 - idx))
                return f"fbid_{idx}"

            with (
                mock.patch("schedule_posts.upload_unpublished_photo", side_effect=fake_upload),
                mock.patch("schedule_posts.schedule_page_post", return_value="final_post_id") as mock_feed,
            ):
                res = schedule_posts.execute_planned_item(item, "123", "tok", base)

            self.assertEqual(res, "final_post_id")
            self.assertEqual(
                mock_feed.call_args.kwargs["media_fbids"],
                ["fbid_0", "fbid_1", "fbid_2"],
            )

    def test_load_sheet_rows_pagination(self) -> None:
        # Case 1: stops in 1 call when chunk < page_size (or trailing rows blank)
        calls_single: list[str] = []

        def runner_single(cmd: list[str]) -> str:
            calls_single.append(cmd[4])
            return json.dumps(
                [
                    sync_google_hub.CANONICAL_HEADERS,
                    ["20261201_01", "text", "+20m", "", "Row 1", "", "", "", "ready"],
                ]
            )

        headers, rows = sync_google_hub._load_sheet_rows("S1", "Content_Calendar", runner_single, page_size=50)
        self.assertEqual(headers, sync_google_hub.CANONICAL_HEADERS)
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls_single, ["Content_Calendar!A1:K50"])

        # Case 2: fetches page 2 when page 1 is completely full (len == page_size with non-empty tail)
        calls_multi: list[str] = []

        def runner_multi(cmd: list[str]) -> str:
            calls_multi.append(cmd[4])
            if cmd[4] == "Content_Calendar!A1:K3":
                return json.dumps(
                    [
                        sync_google_hub.CANONICAL_HEADERS,
                        ["r1", "text", "+20m", "", "M1", "", "", "", "ready"],
                        ["r2", "text", "+25m", "", "M2", "", "", "", "ready"],
                    ]
                )
            return json.dumps([["r3", "text", "+30m", "", "M3", "", "", "", "ready"]])

        _, rows_multi = sync_google_hub._load_sheet_rows("S1", "Content_Calendar", runner_multi, page_size=3)
        self.assertEqual(calls_multi, ["Content_Calendar!A1:K3", "Content_Calendar!A4:K6"])
        self.assertEqual([r[1]["id"] for r in rows_multi], ["r1", "r2", "r3"])

    def test_numeric_post_id_prefix_and_batched_writeback_on_error_190(self) -> None:
        ops_num = sync_google_hub.build_status_batch_ops(
            tab_name="Content_Calendar",
            headers=sync_google_hub.CANONICAL_HEADERS,
            sheet_row_num=6,
            status="scheduled",
            post_id="1556088463240310",
            error="",
        )
        self.assertEqual(ops_num[0]["data"], [["scheduled", "'1556088463240310", ""]])

        ops_str = sync_google_hub.build_status_batch_ops(
            tab_name="Content_Calendar",
            headers=sync_google_hub.CANONICAL_HEADERS,
            sheet_row_num=4,
            status="scheduled",
            post_id="143121_999",
            error="",
        )
        self.assertEqual(ops_str[0]["data"], [["scheduled", "143121_999", ""]])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            env_path = base / ".env"
            fb_client.save_env(
                {
                    "META_PAGE_ID": "1431210013415131",
                    "META_PAGE_ACCESS_TOKEN": "EAATOK_BATCH_1234",
                    "GOOGLE_DRIVE_FOLDER_ID": "HUB_1",
                    "GOOGLE_SHEET_ID": "SHEET_1",
                    "GOOGLE_SHEET_TAB": "Content_Calendar",
                },
                env_path=env_path,
            )

            sheet_rows = [
                sync_google_hub.CANONICAL_HEADERS,
                ["p1", "text", "+20m", "", "Post 1", "", "", "", "ready", "", ""],
                ["p2", "text", "+25m", "", "Post 2", "", "", "", "ready", "", ""],
                ["p3", "text", "+30m", "", "Post 3", "", "", "", "ready", "", ""],
            ]
            batch_calls: list[list[dict]] = []

            def fake_runner(cmd: list[str]) -> str:
                if cmd[:3] == ["gsheets", "readonly", "read-links"]:
                    return json.dumps(sheet_rows)
                if cmd[:3] == ["gsheets", "mutate", "batch"]:
                    f_idx = cmd.index("-f") + 1
                    batch_calls.append(json.loads(Path(cmd[f_idx]).read_text(encoding="utf-8")))
                    return "ok"
                raise AssertionError(f"Unexpected cmd: {cmd}")

            args = sync_google_hub.build_parser().parse_args(["--env-file", str(env_path), "--delay", "0"])
            exec_effects = [
                "1556088463240310",
                fb_client.MetaAPIError("Expired mid-batch", status_code=400, code=190),
            ]

            with (
                mock.patch.dict(os.environ, {}, clear=True),
                mock.patch(
                    "sync_google_hub.verify_page_token",
                    return_value={"id": "1431210013415131", "name": "Auto Bot Test"},
                ),
                mock.patch("sync_google_hub.execute_planned_item", side_effect=exec_effects),
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = sync_google_hub.run_sync(args, runner=fake_runner)

            self.assertEqual(rc, 1)
            # Flushed BOTH row 2 (scheduled) and row 3 (Error 190 failed) in ONE batch call; row 4 skipped
            self.assertEqual(len(batch_calls), 1)
            self.assertEqual(len(batch_calls[0]), 2)
            self.assertEqual(batch_calls[0][0]["range"], "Content_Calendar!I2:K2")
            self.assertEqual(batch_calls[0][0]["data"], [["scheduled", "'1556088463240310", ""]])
            self.assertEqual(batch_calls[0][1]["range"], "Content_Calendar!I3:K3")
            self.assertEqual(batch_calls[0][1]["data"][0][0], "failed")
            self.assertIn("190", batch_calls[0][1]["data"][0][2])


if __name__ == "__main__":
    unittest.main()
