# Changelog

## v5.2.0 (2027-01-01)

### Security

- Upgraded vulnerable Go dependencies: `golang.org/x/crypto` to `v0.53.0`,
  `golang.org/x/net` to `v0.56.0`, `golang.org/x/text` to `v0.39.0`,
  `golang.org/x/sync` to `v0.21.0`, `golang.org/x/sys` to `v0.46.0`, and
  `golang.org/x/term` to `v0.44.0`.

### Added

- Direct-link download jobs (`type: "direct"`): probe file name and size via
  HTTP Range/HEAD, then reuse `pant relay` for chunked Range downloads written
  directly to SMB2 with resume support, disk-free preflight, and automatic
  single-part fallback when the server does not support Range.
- Magnet download jobs (`type: "magnet"`): download to local staging with
  `aria2c` JSON-RPC (automatic staging-directory selection, disk-space checks,
  progress/speed reporting), then transfer to the target share with
  `pant smb-put` using a resumable manifest and local MD5 verification.
- New `pant smb-put` subcommand for resumable batch transfer of locally staged
  files to an SMB2 share with offset writes, truncation, flush, atomic rename,
  and JSON progress events.
- Web UI tabs for Baidu Netdisk, direct-link, and magnet jobs, with
  multi-line input support for direct links and magnet URIs.
- `/api/health` reports `aria2_available`, `aria2_bin`, and spool free space.

### Changed

- Updated embedded web UI to `v5.2.0` (Baidu-style file manager, direct-link
  and magnet task forms, progress display, and responsive layout).
- Added `PANT_MAGNET_DIR`, `PANT_MAGNET_IDLE_TIMEOUT`, and
  `PANT_MAGNET_RESERVE_MB` configuration variables.
- Retained the sanitized public defaults and `BAIDU_WORKDIR_ROOT` /
  `BAIDU_SPOOL_DIR` configuration variables from `v5.1.0`.
- Added `aria2c` as an optional runtime dependency for magnet jobs.

## v5.1.0 (2026-12-24)

### Added

- Embedded web UI redesigned in the style of a modern cloud-drive file manager:
  left sidebar with category filters and quick actions, file table with
  breadcrumbs/search/checkbox selection/row actions, task cards and modals
  for new downloads and QR login.
- Mobile-responsive layout with no inner scrollbars.
- Version metadata exposed through `/api/health` (`version`, `app_version`)
  and displayed on the login page, sidebar and footer.

### Changed

- Sanitized public distribution defaults: environment-specific device labels,
  host addresses and local paths removed from code, UI copy and comments.
- Configurable Netdisk staging path (`BAIDU_WORKDIR_ROOT`) and local spool path
  (`BAIDU_SPOOL_DIR`).
- Launcher supports `PANT_WEB_DIR` and uses a portable `sh` shebang.

### Maintained

- Chunked SMB2 relay with intra-part resume, SMB reconnect, disk-free probe
  and offline local-cache fallback.
- Ordered job queue with pause/resume/move/retry/cancel and background MD5
  verification.
- Access-token authentication and command whitelist.

## v5.0.1 (2026-12-24)

- Fixed SMB free-space calculation in `pant relay -probe-free` by multiplying
  allocation block count by `BlockSize() * FragmentSize()`.
- Added SMB offline local cache fallback and cache-aware UI/status reporting.

## v5.0.0 (2026-12-21)

- Initial `pant relay` chunked transfer command and Python web shell.
- QR login wrapper, job queue, share/path downloads and MD5 verification.