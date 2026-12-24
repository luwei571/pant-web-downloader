# Changelog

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