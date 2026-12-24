# Security Policy

## Supported versions

| Version | Supported |
| --- | --- |
| `v5.1.x` | Yes |
| < `v5.1.0` | No |

## Reporting a vulnerability

Please report security issues privately through the repository's **Security → Report a vulnerability** (GitHub Security Advisories) tab. Do not open a public issue for credential leaks or auth bypasses.

Never include real credentials in reports: redact access tokens, SMB passwords, Baidu cookies, hostnames, public IP addresses and personal paths. A minimal reproduction with placeholder values is enough.

Useful report details:

- affected version (`/api/health` → `version` / `app_version`);
- deployment shape (Termux, Linux, reverse proxy, etc.);
- request/response pair or code path involved;
- impact and any preconditions.

## Deployment hardening checklist

This project is designed for a trusted LAN or private network, not direct Internet exposure.

- **Bind address**: set `BAIDU_HOST=127.0.0.1` when a reverse proxy runs on the same host; otherwise allow only trusted subnets at the firewall.
- **Remote access**: use a VPN (WireGuard / Tailscale) or a TLS reverse proxy with its own authentication layer. Never port-forward the service or SMB (445) to the public Internet.
- **Access token**: inject `BAIDU_SHELL_TOKEN` via a protected environment file, or protect the auto-generated `auth_token.txt` (`chmod 600`). Rotate it if exposed and restart the service.
- **Secrets on disk**:
  - `smb-credentials.json` — plaintext SMB password; `chmod 600`, use a dedicated account with write access only to the target directory.
  - `config/` — after QR login, contains the Baidu Netdisk session cookies and QR artifacts. Keep private, back up carefully, never commit.
  - `jobs.json`, `log/`, `auth_token.txt` — runtime state and logs; excluded by `.gitignore`.
- **Reverse proxy limits**: if exposed through Nginx/Caddy, restrict `/` and `/api/login/qr.png` to trusted networks, add request-size limits and rate limiting on `/api/auth/login`, and keep `/api/health` reachable only where needed.
- **File permissions**: run the service as an unprivileged user; do not run it as `root`.
- **Updates**: rebuild `pant` from source with `CGO_ENABLED=0 go build -trimpath -ldflags "-s -w"` and review upstream changes before updating.

## Known design boundaries

- Single shared access token; there are no per-user accounts or audit trails.
- The web shell intentionally exposes only a whitelist of `pant` subcommands, but any authenticated user can read/write files that the logged-in Baidu account and SMB account can access.
- The SMB relay constructs file paths from Netdisk names using path cleaning; still restrict the SMB share to a dedicated download directory.
- Downloaded content is not scanned for malware. Treat files from third-party shares accordingly.