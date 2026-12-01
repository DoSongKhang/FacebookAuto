---
name: facebook-content-scheduler
description: Validate, sync, and schedule Facebook Page posts (text, photos, videos, Reels) from the shared Google Sheets + Google Drive Creator Hub or local CSV files via Meta Graph API, including token health checks, dry-run validation, and status write-back.
---

# Facebook Content Scheduler (Publisher Runbook)

Use this skill whenever the user asks to check, sync, validate, or schedule Facebook Page posts (`text`, `photo`, `video`, `reel`) onto Fanpage `Auto Bot Test` (`1431210013415131`) from the shared Google Hub or local CSV files.

* **Workspace Root:** `/home/kane/Documents/TestFacebook`
* **Python Interpreter:** `/home/kane/Documents/TestFacebook/.venv/bin/python`
* **Shared Calendar Sheet ID:** `1Wnx2hUlbREcTLI3xtk-gCf4iFJnGGzbhhrTWmEpsQb8` (tab `Content_Calendar`)
* **Shared Drive Hub Folder ID:** `1rU45HtyRn4cV1sj-yLpNNgHnCfHzKxpt` (`Facebook_Content_Hub`)

---

## Workflow 1 — Sync from Creator Google Hub (Default)

Use when syncing posts prepared by the Creator (or Codex) in `00_Content_Calendar`.

1. **Preview-only vs One-Pass Check & Publish:**
   - **If the user asks to preview/check only**, run:
     ```bash
     /home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/sync_google_hub.py --dry-run
     ```
     *(Add `--download-for-check` if any `ready` row is `video` or `reel` to inspect MP4 duration `3–90s` and `9:16` ratio).*
   - **If the user explicitly asks to check and publish/sync now**, run `sync_google_hub.py` directly in **1 pass** (it already reads bounded Sheet ranges + checks Meta token in parallel, downloads Drive media via magic-byte detection, enforces fail-fast pre-flight validation before any Meta write call, and flushes status write-back in one batch):
     ```bash
     /home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/sync_google_hub.py
     ```
2. **Handle Auth Blocks cleanly:**
   - If `gdrive` or `gsheets` reports missing authentication, show the exact `<plugin-card catalog-id="..."></plugin-card>` card on its own line and wait for the user to sign in.
   - If Meta returns `Error 190`, stop immediately and instruct the user to run `/home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/auth_token.py --exchange`.
3. **Report Output:**
   - Summarize every scheduled row (`id`, `post_type`, `scheduled_time`, `post_id`) and any `failed` rows (`error`) directly from `sync_google_hub.py` output (run an extra `gsheets readonly read` only when you need to double-check raw Sheet formatting).

---

## Workflow 2 — Schedule from Local CSV or Natural-Language Request

Use when the user asks to write new posts directly on this machine or schedule from a local CSV.

1. Create a dedicated campaign CSV (e.g. `posts_<topic>_YYYYMMDD.csv`) with UTF-8 BOM (`utf-8-sig`) and any generated local images under `assets/`.
2. Run pre-flight dry-run:
   ```bash
   /home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/schedule_posts.py /home/kane/Documents/TestFacebook/<csv_file> --dry-run
   ```
   *(Pass `--only-ready` when the CSV uses the 11-column `draft`/`review`/`ready` lifecycle).*
3. Run live scheduling:
   ```bash
   /home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/schedule_posts.py /home/kane/Documents/TestFacebook/<csv_file>
   ```
4. Read back the CSV to confirm `status=scheduled` and populated `post_id` values.

---

## Workflow 3 — Meta Token Health & Refresh

* **Check token status:**
  ```bash
  /home/kane/Documents/TestFacebook/.venv/bin/python /home/kane/Documents/TestFacebook/auth_token.py --check
  ```
* **Refresh long-lived Page token (never-expiring `expires_at=0`):**
  Guide the user to run `--exchange` (or `--oauth`) interactively in their terminal so secrets are never pasted into chat.

---

## Non-Negotiable Guardrails
1. **Never** read or print raw secret values from `.env` (`META_APP_SECRET`, `META_PAGE_ACCESS_TOKEN`).
2. **Never** pass `--force` without explicit instruction from the user (prevents duplicate posts).
3. **Never** modify Creator columns `A:H` or rows in `draft` / `review` / `cancelled` on Google Sheets; `sync_google_hub.py` only writes `I:K` (`status`, `post_id`, `error`) for `ready` rows.
4. Always run `--dry-run` before live scheduling when handling a new batch.
