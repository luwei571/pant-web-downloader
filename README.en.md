[English](README.en.md) | [简体中文](README.md)

# Pant Web Downloader

Project page: [https://pant-web-downloader.chuantu.de/](https://pant-web-downloader.chuantu.de/)

A self-hosted, LAN-only Baidu Netdisk download station: manage Baidu Netdisk files and download queues through a lightweight web interface. A low-power Linux / Termux host fetches files in ranged chunks and writes them directly to a target Windows share over SMB2.

> This project is not affiliated with Baidu. It is intended only for backing up and downloading files you are authorized to access on a trusted local network. Please comply with Baidu Netdisk's terms of service and applicable laws, and do not use it to distribute infringing content. Do not expose this service directly to the public internet.

## Features

- **Chunked relay with direct writes**: `pant relay` fetches files in 16 MiB ranged chunks, writes each chunk by offset to a `.pantmp` file on the SMB2 share, then verifies the final size and atomically renames it. No large temporary file is written on the local host.
- **In-chunk resumable downloads**: after a failure, cancellation, or service restart, downloads resume from the last written byte / next chunk without re-downloading completed chunks.
- **Download queue**: supports share links (automatically transferred into a Netdisk relay folder), Netdisk paths, HTTP/HTTPS direct links, and magnet links; supports queuing, pausing, resuming, moving up/down, cancelling, and resumable retries.
- **Direct-link downloads**: submit one or more HTTP/HTTPS direct links; file name and size are probed automatically, then the transfer reuses `pant relay` chunked direct writes, resume support, and free-space preflight. Servers without Range support fall back to a single part.
- **Magnet downloads**: downloads to local staging with `aria2c` (JSON-RPC), then uploads to the target share through `pant smb-put` using a resumable manifest and local MD5 verification; insufficient staging space stops early and preserves progress.
- **Asynchronous MD5**: after a download completes, the remote file is read back in the background to compute its MD5 without blocking the next queued job.
- **SMB offline cache fallback**: when the target host's SMB share is temporarily unavailable, subsequent data is cached in available local space (for example `/cache`). Once SMB recovers, cached data is written back by offset and cleaned up; if the cache fills up, the job waits for recovery instead of losing progress.
- **Free-space preflight**: before starting, the target share's free space is checked via SMB `Statfs` to avoid failing halfway through a transfer (including handling of `go-smb2` allocation-unit conversion).
- **QR-code login wrapper**: generates a QR code with `pant login -qr`, displays it directly in the web UI, and polls its status.
- **Access-token protection**: listens on `0.0.0.0` by default but requires an access token; the token can be injected via an environment variable or generated automatically on first start, and cookies are HMAC-signed.
- **Single-file web UI**: HTML, CSS, and JavaScript are all embedded in `server.py`, with no frontend build step and no external CDN; the desktop layout resembles a Netdisk file list, and the mobile layout is responsive.

## Architecture

```mermaid
flowchart LR
    subgraph LAN["Trusted LAN / Private Network"]
        B["Browser<br/>File list · Job queue · QR login"]
        W["Target SMB share<br/>(Windows / NAS)"]
    end

    subgraph HOST["Low-power Linux / Termux host"]
        S["server.py<br/>Access token · Queue · Progress · Cache management"]
        P["pant relay<br/>Range fetch · Chunk writes · Resume"]
        A["aria2c (optional)<br/>Local magnet staging"]
        U["pant smb-put<br/>Resumable staged upload"]
        C[("Optional local cache<br/>Fallback when SMB is offline")]
        S -->|"Subprocess + JSON events"| P
        S -->|"JSON-RPC"| A
        S -->|"Subprocess + manifest"| U
        P -.->|"SMB offline"| C
    end

    B -->|"HTTP :8097"| S
    P -->|"SMB2 direct write to .pantmp"| W
    U -->|"SMB2 staged file writes"| W
    C -.->|"Write back after SMB recovers"| W
    P -->|"HTTPS"| BD["Baidu Netdisk / HTTP direct links"]
```

Lifecycle of a download job:

1. The web shell creates a job and writes it to `jobs.json`.
2. If the source is a share link, it first calls `pant transfer` to save the files into the Netdisk relay directory (default `/BaiduDownloads`).
3. Recursively lists the target files and checks free space on the target share.
4. Calls `pant relay` file by file: downloads in chunks and writes directly to `BaiduNetdiskDownloads/.../<file>.pantmp`; progress is updated after each chunk. Direct-link jobs reuse the same pipeline.
5. Once a file is complete, renames it to its final name and computes MD5 in a background thread by reading it back; then moves on to the next file.
6. Magnet jobs first download to local staging with `aria2c`, then call `pant smb-put` with a manifest to transfer to the target share with resume support and local MD5 calculation.
7. After all files finish, cleans up the local cache directory (failed / cancelled jobs keep their cache for resumable retries).

## Repository layout

| Path | Description |
| --- | --- |
| [`server.py`](server.py) | Web shell implemented with the Python standard library: HTTP server, authentication, job queue, chunked relay scheduling, cache fallback, and embedded frontend |
| [`start-baidu.sh`](start-baidu.sh) | Idempotent startup script (Termux / Linux) |
| [`config/smb-credentials.example.json`](config/smb-credentials.example.json) | Template for SMB credentials and remote directory configuration |
| [`pant/`](pant/) | Source copy of `pan-tools` distributed with the repository (Apache-2.0), with added `relay` and `smb-put` subcommands |
| [`SECURITY.md`](SECURITY.md) | Security policy and deployment hardening checklist |
| [`CHANGELOG.md`](CHANGELOG.md) | Version history |
| [`NOTICE`](NOTICE) | Upstream attribution and modification notes |

## Requirements

- Download host: Linux or Termux (armv7 / arm64 / x86_64), at least 256 MB of available memory recommended; Python 3.10+ required.
- Building `pant`: Go 1.25+, pure Go dependencies, cross-compilation works with `CGO_ENABLED=0`.
- Target: an SMB2/3-capable share with read/write permissions granted to the configured account.
- Magnet downloads: `aria2c` must be installed on the download host (`pkg install aria2` on Termux, or your distro package on Linux), and sufficient local staging space is required.
- First login requires a phone with the Baidu Netdisk app installed to scan a QR code.

## Quick start

### 1. Clone the code and build `pant`

```bash
git clone https://github.com/luwei571/pant-web-downloader.git
cd pant-web-downloader

mkdir -p bin
cd pant
CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../bin/pant .
cd ..
```

> Do not use prebuilt binaries or one-line install scripts from upstream `pan-tools`: this project depends on the `relay` and `smb-put` subcommands added in this repository's `pant/` directory (as well as options such as `-probe-free` and `-cache-dir`).

### 2. Install to the runtime directory

The default runtime directory is `~/baidu-pcs` (override with the `PANT_WEB_DIR` environment variable):

```bash
APP_DIR="$HOME/baidu-pcs"
mkdir -p "$APP_DIR/bin" "$APP_DIR/config"
cp server.py start-baidu.sh "$APP_DIR/"
cp config/smb-credentials.example.json "$APP_DIR/smb-credentials.json"
cp bin/pant "$APP_DIR/bin/pant"
chmod +x "$APP_DIR/start-baidu.sh" "$APP_DIR/bin/pant"
chmod 600 "$APP_DIR/smb-credentials.json"
```

### 3. Configure the SMB target

Edit `~/baidu-pcs/smb-credentials.json` and replace the example values with your actual target:

```json
{
  "enabled": true,
  "host": "192.0.2.10",
  "share": "Downloads",
  "user": "smb_user",
  "password": "change-me",
  "domain": "WORKGROUP",
  "remote_dir": "BaiduNetdiskDownloads"
}
```

| Field | Description |
| --- | --- |
| `host` | IP address or hostname of the target host |
| `share` | SMB share name |
| `user` / `password` / `domain` | SMB credentials; in a workgroup environment `domain` can be `WORKGROUP` or left empty; for a local account you may also try `host` as the domain |
| `remote_dir` | Destination subdirectory inside the share; defaults to `BaiduNetdiskDownloads` |
| `enabled` | Set to `false` to temporarily disable writing to the share |

> `smb-credentials.json` is ignored by `.gitignore`; **never commit real credentials**. Restrict the share to a dedicated account with read/write access only to the target directory.

### 4. Start the service

```bash
~/baidu-pcs/start-baidu.sh
```

The startup script launches `server.py` in the background, writes a PID file, and waits for the health check to pass. Check status:

```bash
curl -s http://127.0.0.1:8097/api/health
```

Open `http://<download-host-ip>:8097/` in a browser:

1. Enter the access token. If `BAIDU_SHELL_TOKEN` is not set on first start, a token is generated automatically at `~/baidu-pcs/auth_token.txt` (mode 0600).
2. Click "扫码登录" (QR login) in the lower-left corner, then scan the generated QR code with the Baidu Netdisk app.
3. Browse directories in the file list to download a single file, select files for batch download, or download the current directory. Under "新建下载任务" (New download job), choose Baidu Netdisk, Direct link, or Magnet to create a job.

## Configuration

In addition to `PANT_WEB_DIR` (used by the startup script), the following environment variables are read by `server.py`:

| Environment variable | Default | Description |
| --- | --- | --- |
| `BAIDU_HOST` | `0.0.0.0` | Listen address; use `127.0.0.1` when behind a local reverse proxy |
| `BAIDU_PORT` | `8097` | Listen port |
| `BAIDU_SHELL_TOKEN` | Empty (auto-generated) | Access token; when set, `auth_token.txt` is not read |
| `BAIDU_WORKDIR_ROOT` | `/BaiduDownloads` | Netdisk relay directory used for share-link transfers |
| `BAIDU_SPOOL_DIR` | `$HOME/pant-web/spool` | Local directory for compatibility with the legacy staging workflow |
| `BAIDU_RELAY_PART_SIZE` | `16777216` (16 MiB) | Chunk size in bytes |
| `BAIDU_RELAY_IDLE_TIMEOUT` | `1500` | Per-job no-progress timeout in seconds |
| `BAIDU_RELAY_VERIFY_MD5` | `1` | Enable background MD5 verification (`0` disables it) |
| `BAIDU_VERIFY_TIMEOUT` | `7200` | MD5 read-back timeout per file in seconds |
| `BAIDU_PREFLIGHT_MARGIN_MB` | `256` | Free-space margin reserved by the target-share preflight check (MiB) |
| `BAIDU_RELAY_CACHE` | `1` | Enable the SMB-offline local cache (`0` disables it) |
| `BAIDU_RELAY_CACHE_DIR` | `/cache/termux/pant-cache` | Local cache root directory; subdirectories are keyed by job ID / file hash |
| `BAIDU_RELAY_CACHE_LIMIT_MB` | `512` | Cache limit (MiB) |
| `BAIDU_RELAY_CACHE_RESERVE_MB` | `200` | Minimum free space reserved on the cache partition (MiB) |
| `BAIDU_MAX_PARALLEL` | `1` | Number of parallel workers (1–4); because of Baidu account / IP rate limits, serial is more reliable by default |
| `BAIDU_JOBS_RETENTION_DAYS` | `7` | Default number of days before finished job records are cleaned up |
| `PANT_MAGNET_DIR` | Empty (auto-select) | Local staging root for magnet downloads; when empty, picks the directory with the most free space among `/cache/termux/pant-magnet`, `<app-dir>/tmp/magnet`, and `$HOME/pant-magnet` |
| `PANT_MAGNET_IDLE_TIMEOUT` | `1800` | No-progress timeout for magnet downloads in seconds |
| `PANT_MAGNET_RESERVE_MB` | `64` | Minimum free space reserved on the magnet staging partition (MiB) |

## HTTP API overview

Except for `/api/health` and `/api/auth/*`, all endpoints require a valid access cookie or an `X-Auth-Token` request header.

| Method and path | Description |
| --- | --- |
| `GET /api/health` | Version, login status, chunk size, cache status, aria2 availability, and space information (no authentication required) |
| `POST /api/auth/login` | Submit `{ "password": "..." }`; on success sets the `pant_auth` cookie |
| `POST /api/auth/logout` | Sign out of access verification |
| `GET /api/files?path=/` | List a Netdisk directory |
| `GET /api/jobs` | List jobs (including progress, file-level information, and cache status) |
| `GET /api/jobs/<id>` | Query a single job |
| `POST /api/jobs` | Create a job: `{ "type": "share", "url": "...", "pwd": "...", "verify_md5": true }`, `{ "type": "path", "path": "/xxx" }`, `{ "type": "direct", "url": "https://..." }` (multiple direct links separated by newlines), or `{ "type": "magnet", "url": "magnet:?xt=..." }` |
| `POST /api/jobs/<id>/cancel` | Cancel a queued / running job (already written chunks are kept) |
| `POST /api/jobs/<id>/retry` | Retry a failed or cancelled job from where it stopped |
| `POST /api/jobs/<id>/pause` | Pause a queued job |
| `POST /api/jobs/<id>/resume` | Resume a paused job |
| `POST /api/jobs/<id>/move` | Reorder pending jobs: `{ "dir": "up" }` or `{ "dir": "down" }` |
| `POST /api/jobs/<id>/verify` | Re-trigger MD5 verification (only effective for completed jobs with unverified files) |
| `POST /api/jobs/cleanup` | Clean up finished job records older than N days: `{ "days": 7 }`; downloaded files are not deleted |
| `POST /api/login/start` / `cancel` | Start / cancel a QR-code login session |
| `GET /api/login/status` / `qr.png` | Query login status / fetch the current QR code |

## Security and privacy

- **Use only on a trusted network.** The service listens on `0.0.0.0` by default; do not map the port directly to the public internet even with an access token. For remote access, place it behind a VPN / WireGuard / Tailscale, or a reverse proxy with TLS and additional access controls, and set `BAIDU_HOST=127.0.0.1`.
- **Access token**: `BAIDU_SHELL_TOKEN` or `auth_token.txt` is the only credential for accessing the download station. Do not share screenshots of it or commit it to Git; if you suspect a leak, replace it and restart immediately.
- **Baidu session state**: after QR login, `config/` stores `pant` login cookies, QR codes, and other sensitive state. `config/`, `smb-credentials.json`, `jobs.json`, and `log/` are all ignored by `.gitignore`; do not commit or package them manually.
- **SMB credentials**: `smb-credentials.json` contains a plaintext password. Use `chmod 600`, create a dedicated low-privilege account, and grant read/write access only to the target share directory.
- **Input boundary**: `server.py` only passes through whitelisted `pant` subcommands and does not expose `run`, `update`, `config`, `login`, `logout`, `su`, `env`, `tool`, `offlinedl`, etc. However, the web shell has no multi-user isolation; use it only from trusted devices.
- **Compliant use**: only download and back up content you have the right to access, and comply with Baidu Netdisk's terms of service and local laws.

For more details, see [`SECURITY.md`](SECURITY.md).

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `/api/health` is unreachable after startup | Check `~/baidu-pcs/log/server.log`; verify `bin/pant` is executable and matches the host architecture |
| The page says you are not logged in / cannot list files | Click "扫码登录" (QR login), verify `config/qrcode.png` was generated, and check `log/login.log` |
| SMB credentials missing error | Verify `~/baidu-pcs/smb-credentials.json` exists, `enabled` is `true`, and all fields are present |
| Target share is out of space | Check free space on the disk containing `remote_dir` and the `BAIDU_PREFLIGHT_MARGIN_MB` reserve |
| SMB disconnection | Jobs retry automatically; when caching is enabled, data is staged locally and written back after recovery, and the page shows cache status |
| Downloads are slow or failing | Baidu account or egress IP rate limiting is likely; keep `BAIDU_MAX_PARALLEL=1`, retry later, and avoid recreating jobs too frequently |
| Magnet job says aria2c is not installed | Install aria2 on the download host (`pkg install aria2` on Termux), make sure `aria2c` is on `PATH`, then retry |
| Magnet job reports insufficient staging space | Free local space, or point `PANT_MAGNET_DIR` to a larger staging directory |
| The page still shows old styles | Force-refresh the browser cache (`Ctrl+F5`) |

## Version

Current version: `v5.2.0`. See [`CHANGELOG.md`](CHANGELOG.md) for the changelog.

## Acknowledgements and license

This project is released under the [Apache License 2.0](LICENSE).

- The web shell, startup script, frontend pages, and documentation are original work.
- The `pant/` directory is a modified copy of [pan-tools](https://github.com/qwerprog/pan-tools), also licensed under Apache-2.0; its upstream is derived from [iikira/BaiduPCS-Go](https://github.com/iikira/BaiduPCS-Go) and [qjfoidnh/BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go). See [`NOTICE`](NOTICE) and [`pant/NOTICE`](pant/NOTICE) for details.

This project is not affiliated with Baidu; Baidu Netdisk is a trademark of its respective owner.