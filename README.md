# Cloudrift

English · [简体中文](README.zh-CN.md)

**A self-hosted Douyin media library.** Save individual posts or an author's work, choose which creators to check for updates, and play the videos, galleries, and Live Photos you've saved.

[Quick start](#quick-start) · [Install Sender](#install-sender) · [Version tree](docs/VERSIONS.md)

## What you can do

- **Save and play media.** Search and bookmark your library, browse a continuous video feed, and play originals or compatible copies when available.
- **Follow authors on your terms.** Set an update schedule or check manually. A one-time download does not start a subscription.
- **Manage the download queue.** See progress, open the exact task from its receipt, and pause, resume, or retry. Deleting task records does not delete saved media.
- **Keep a local archive.** With the companion script, record browsing history. Save comments and replies for selected works and export the saved snapshots as JSON, CSV, or ZIP.
- **Reuse an existing collection.** Attach a legacy media directory read-only without moving or renaming its files.

Real downloads depend on Douyin access, the work's permissions, and platform changes. Saved comments are local snapshots, not a live mirror.

## CR-5 web preview

On a phone, swipe through the feed and use the five-tab navigation and three-column cover wall. On desktop, the wide theater has a collapsible details panel. Downloads are grouped by status, and receipts still open the exact task. The in-page player is distinct from browser fullscreen.

These captures show synthetic works and tasks at 390 px on mobile and 1440 px on desktop. CR-5 is a source preview, not a published image or release.

**Mobile feed (dark)**

![Mobile feed (dark)](docs/screenshots/cr5-mobile-feed.png)

**Mobile subscription wall (dark)**

![Mobile subscription wall (dark)](docs/screenshots/cr5-mobile-gallery.png)

**Mobile downloads (dark)**

![Mobile downloads (dark)](docs/screenshots/cr5-mobile-downloads.png)

**Desktop theater and details (light)**

![Desktop theater and details (light)](docs/screenshots/cr5-desktop-theater.png)

**Desktop library (light)**

![Desktop library (light)](docs/screenshots/cr5-desktop-gallery.png)

## Quick start

Run the commands from the root of a fresh checkout or an extracted source tree. In both cases, open `http://localhost:8090` and create an administrator key at first launch. To queue a download, configure your own Douyin session in Settings if needed, then paste a share link in **Downloads → Download Queue**. Finished works appear in the library.

### Docker Compose

Use Docker with Compose v2 and a Linux amd64 runtime. The first uncached build needs internet access for the base images and dependencies. Build this checkout from source. The historical v1.3.6 image is not the CR-5 preview.

```sh
test -e .env || cp .env.example .env
docker compose up -d --build
docker compose ps
```

Compose binds to loopback by default and keeps app data in `./data` and downloads in `./media`. Once startup completes, `curl --fail --silent --show-error http://localhost:8090/health` should report `status: ok` in the JSON response. Stop with `docker compose down` without deleting data. For an upgrade, back up your configuration and data, keep the existing mounts, and read the [migration notes](docs/migration.md).

### Local run without Docker

Use a Linux shell with Python 3.12, Node.js 24 with npm, and FFmpeg/ffprobe on `PATH` for media processing. A fresh install needs internet access for dependencies. Build the frontend first so the API serves the current UI.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
npm ci --prefix frontend
npm run build --prefix frontend
APP_DATA=./data APP_MEDIA=./media python -m uvicorn app.main:make_app --factory --host localhost --port 8090 --no-access-log --no-proxy-headers
```

Use a separate data directory for each instance. Stop the local server with Ctrl+C. Keep it on loopback for local use. For remote access, use a trusted HTTPS reverse proxy and don't expose an uninitialized instance.

## Install Sender

1. Install a trusted userscript manager such as ScriptCat. In Cloudrift, open **Settings → Security & Browser Helper → Install or update the browser helper** and open the script served by your own instance. The source is [`userscripts/douyin-send.user.js`](userscripts/douyin-send.user.js).
2. In the same Settings group, issue a dedicated **Sender token**. In Sender's connection settings, enter your instance's origin (scheme, host, and port if needed, without a path) and the new token. Do not use the administrator key as the Sender token.
3. Approve connections only to the instance you trust. Keep keys and session cookies out of source files, screenshots, and issue reports. If a Sender token is exposed, revoke or rotate it in Settings and pair again.
4. Open a Douyin work or author page and use Sender to submit a one-time download or explicitly enable updates.

**Settings → About** shows the script version your instance serves. Check the userscript manager for the version actually installed in your browser.

## Architecture

| Component | Role |
| --- | --- |
| [`frontend/`](frontend/) | React and Vite web UI. The built assets are served by the backend. |
| [`app/`](app/) | FastAPI service, download and subscription workers, local SQLite state, and media delivery. |
| [`userscripts/`](userscripts/) | Optional Sender integration from Douyin pages to your instance. |
| [`vendor/TikTokDownloader/`](vendor/TikTokDownloader/) | Bundled upstream download core and local adaptations. No separate checkout is needed. |

Cloudrift is an independent GPL-3.0 project. See the [license](LICENSE), [third-party notices](THIRD_PARTY_NOTICES.md), [packaging notes](tools/README.md), and [changelog](CHANGELOG.md).
