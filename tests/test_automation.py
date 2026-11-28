"""Unit tests for fb_client, auth_token, and schedule_posts (offline, mocked HTTP)."""

from __future__ import annotations

import csv
import datetime
import io
import json
import os
import stat
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
