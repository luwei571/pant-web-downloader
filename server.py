#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Pant Web —— pan-tools (pant) relay 的轻量 Web 外壳（面向局域网 / 私有网络）。

架构：
  - 下载与分片传输主体运行在低功耗 Linux / Termux 主机；
    最终通过 SMB2 直接写入目标 Windows 共享目录。
  - 大文件分片中转（主链路）：`pant relay` 按 PART_SIZE 分段 Range 拉取，
    逐块按偏移 SMB2 写入共享上的目标文件（<final>.pantmp），本机不落临时文件；
    每完成一段写回 jobs.json（断点续传）；全部段完成后校验大小并重命名。
  - SMB 不可用时可按配置回退到本机缓存目录；SMB 恢复后按偏移回写并清理缓存。
  - 直链下载：通过 HTTP Range 探测文件名与大小后复用 `pant relay` 分片直写。
  - 磁力下载：由本机 aria2c 暂存，完成后通过 `pant smb-put` 断点搬运到目标共享。
  - 用户提交任务时不需要关心文件大小：多大的文件都走同一条分片流水线。

登录：`pant login -qr` 扫码登录，二维码写入配置目录，由本外壳通过 HTTP 暴露。
仅白名单封装业务命令；run/update/config/login/logout/su/env/tool/offlinedl 等不暴露。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import select
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

# ===== 路径与运行参数 =====
HOME = Path(os.environ.get("HOME", str(Path.home())))
BASE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = BASE_DIR / "config"
BIN = BASE_DIR / "bin" / "pant"
SPOOL_DIR = Path(os.environ.get("BAIDU_SPOOL_DIR", str(HOME / "pant-web" / "spool")))
JOBS_FILE = BASE_DIR / "jobs.json"
CRED_FILE = BASE_DIR / "smb-credentials.json"
LOG_DIR = BASE_DIR / "log"
LOG_DIR.mkdir(parents=True, exist_ok=True)
SPOOL_DIR.mkdir(parents=True, exist_ok=True)
CONFIG_DIR.mkdir(parents=True, exist_ok=True)

CA_BUNDLE = CONFIG_DIR / "ca-bundle.crt"
QR_PNG = CONFIG_DIR / "qrcode.png"
LOGIN_LOG = LOG_DIR / "login.log"

HOST = os.environ.get("BAIDU_HOST", "0.0.0.0")
PORT = int(os.environ.get("BAIDU_PORT", "8097"))
WORKDIR_ROOT = (os.environ.get("BAIDU_WORKDIR_ROOT", "/BaiduDownloads").rstrip("/") or "/BaiduDownloads")  # 网盘内中转目录

# 分片中转参数：默认每段 16MiB（可按需用环境变量覆盖，便于测试）
PART_SIZE = int(os.environ.get("BAIDU_RELAY_PART_SIZE", str(16 * 1024 * 1024)))
PART_RETRIES = 3                      # 单段内部重试次数（pant relay -part-retries）
RELAY_RUN_ATTEMPTS = 3                # 整个 relay 进程失败后的重试次数（每次从首个未完成段续传）
RELAY_IDLE_TIMEOUT = int(os.environ.get("BAIDU_RELAY_IDLE_TIMEOUT", "1500"))  # 无进度最长等待(秒)
VERIFY_MD5 = os.environ.get("BAIDU_RELAY_VERIFY_MD5", "1") != "0"   # 完成后回读远端文件算 MD5（默认开）
APP_VERSION = "v5.2.0"                      # 发布版本
SHELL_VERSION = "pant-%s-shell-relay" % APP_VERSION
# SMB 离线本地缓存：正常仍直写目标 SMB 主机；SMB 断线/离线时回退到本机缓存继续下载，
# SMB 恢复后自动按偏移回写并清理。默认根目录 /cache/termux/pant-cache（Termux 用户可写）。
CACHE_ROOT = Path(os.environ.get("BAIDU_RELAY_CACHE_DIR", "/cache/termux/pant-cache"))
CACHE_ENABLED = os.environ.get("BAIDU_RELAY_CACHE", "1") != "0"
CACHE_LIMIT_MB = int(os.environ.get("BAIDU_RELAY_CACHE_LIMIT_MB", "512"))
CACHE_RESERVE_MB = int(os.environ.get("BAIDU_RELAY_CACHE_RESERVE_MB", "200"))
JOBS_RETENTION_DAYS = int(os.environ.get("BAIDU_JOBS_RETENTION_DAYS", "7"))
try:
    MAX_PARALLEL = max(1, min(4, int(os.environ.get("BAIDU_MAX_PARALLEL", "1"))))
except Exception:
    MAX_PARALLEL = 1
PREFLIGHT_MARGIN = int(os.environ.get("BAIDU_PREFLIGHT_MARGIN_MB", "256")) * 1024 * 1024
VERIFY_RUN_ATTEMPTS = 2
VERIFY_RUN_TIMEOUT = int(os.environ.get("BAIDU_VERIFY_TIMEOUT", "7200"))
# 磁力下载（本机 aria2c 暂存 → pant smb-put 搬到目标共享）
MAGNET_IDLE_TIMEOUT = int(os.environ.get("PANT_MAGNET_IDLE_TIMEOUT", "1800"))  # 无进度最长等待(秒)
MAGNET_RESERVE_MB = int(os.environ.get("PANT_MAGNET_RESERVE_MB", "64"))        # 本机暂存安全余量
MAGNET_DIR_ENV = os.environ.get("PANT_MAGNET_DIR", "").strip()
AUTH_FILE = BASE_DIR / "auth_token.txt"
AUTH_COOKIE = "pant_auth"
AUTH_TOKEN = ""
VERIFY_QUEUE = queue.Queue()
VERIFY_LOCK = threading.Lock()
VERIFY_PENDING = set()

# pant 子命令白名单：外壳只允许这些命令透传后端。
WHITELIST = {
    "who", "ls", "tree", "meta", "quota", "locate", "search",
    "transfer", "download", "mkdir", "cd", "relay",
}

# 任务状态
STATUS_PENDING = "pending"
STATUS_TRANSFERRING = "transferring"
STATUS_DOWNLOADING = "downloading"
STATUS_PUSHING = "pushing"
STATUS_RELAYING = "relaying"       # 分片中转（主链路）
STATUS_STAGED = "staged"           # 旧版兼容：暂存待拉取
STATUS_PAUSED = "paused"           # 排队中暂停（仅待下载任务）
STATUS_FINISHED = "finished"
STATUS_FAILED = "failed"
STATUS_CANCELED = "canceled"

# ===== 持久化任务表 =====
JOBS_LOCK = threading.RLock()
JOBS = {}


def save_jobs() -> None:
    with JOBS_LOCK:
        tmp = JOBS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(list(JOBS.values()), ensure_ascii=False, indent=2))
        os.replace(tmp, JOBS_FILE)


def load_jobs() -> None:
    global JOBS
    if JOBS_FILE.exists():
        try:
            JOBS = {j["id"]: j for j in json.loads(JOBS_FILE.read_text())}
        except Exception:
            JOBS = {}


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def human_size(n: int) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.2f %s" % (n, unit))
        n /= 1024.0
    return "?"


def pcs_env() -> dict:
    env = dict(os.environ)
    env["HOME"] = str(HOME)
    env["PANT_CONFIG_DIR"] = str(CONFIG_DIR)
    if CA_BUNDLE.exists():
        env["SSL_CERT_FILE"] = str(CA_BUNDLE)
        env["SSL_CERT_DIR"] = str(CONFIG_DIR)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def run_pcs(args: list[str], timeout: int = 1800) -> tuple[int, str, str]:
    """执行白名单内的 pant 命令，返回 (rc, stdout, stderr)。"""
    if not args or args[0] not in WHITELIST:
        return 127, "", "command not allowed: %r" % (args[0] if args else None)
    proc = subprocess.run(
        [str(BIN), *args],
        capture_output=True, text=True, env=pcs_env(), cwd=str(BASE_DIR),
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), (proc.stderr or "").strip()


def read_smb_credentials() -> dict | None:
    if not CRED_FILE.exists():
        return None
    try:
        cred = json.loads(CRED_FILE.read_text())
        if not cred.get("enabled", True):
            return None
        return cred
    except Exception:
        return None


# ===== SMB 离线本地缓存辅助（ui5） =====
def cache_root_usable() -> bool:
    if not CACHE_ENABLED:
        return False
    try:
        if not CACHE_ROOT.parent.exists():
            return False
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        return os.access(str(CACHE_ROOT), os.W_OK)
    except Exception:
        return False


def cache_job_dir(job_id: str) -> Path:
    return CACHE_ROOT / job_id


def cache_file_dir(job_id: str, final_rel: str) -> Path:
    sig = hashlib.md5(final_rel.encode("utf-8")).hexdigest()[:12]
    return cache_job_dir(job_id) / sig


def remove_job_cache(job_id: str) -> None:
    try:
        p = cache_job_dir(job_id)
        if p.exists():
            shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass


def cleanup_orphan_cache() -> None:
    """清理不属于现有任务（或已完成任务）的缓存目录；失败/取消/进行中的任务保留以便续传。"""
    try:
        if not CACHE_ROOT.exists():
            return
        with JOBS_LOCK:
            ids = set(JOBS.keys())
            finished = {jid for jid, j in JOBS.items() if j.get("status") == STATUS_FINISHED}
        for child in list(CACHE_ROOT.iterdir()):
            if not child.is_dir():
                continue
            jid = child.name
            if jid not in ids or jid in finished:
                shutil.rmtree(child, ignore_errors=True)
    except Exception:
        pass


def cache_disk_free_gb() -> float:
    try:
        p = CACHE_ROOT if CACHE_ROOT.exists() else CACHE_ROOT.parent
        if not p.exists():
            return 0.0
        return round(shutil.disk_usage(str(p)).free / 1024**3, 2)
    except Exception:
        return 0.0


# ===== 直链 / 磁力下载辅助 =====
_DIRECT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PantWebDownloader/5.2"
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _aria2_bin() -> str:
    return shutil.which("aria2c") or str(HOME.parent / "usr" / "bin" / "aria2c")


def aria2_available() -> bool:
    p = _aria2_bin()
    return bool(p) and os.path.isfile(p) and os.access(p, os.X_OK)


def magnet_root_candidates() -> list[Path]:
    cands: list[Path] = []
    if MAGNET_DIR_ENV:
        cands.append(Path(MAGNET_DIR_ENV))
    cands.extend([
        Path("/cache/termux/pant-magnet"),
        BASE_DIR / "tmp" / "magnet",
        HOME / "pant-magnet",
    ])
    out: list[Path] = []
    for c in cands:
        try:
            ap = os.path.abspath(str(c))
        except Exception:
            continue
        if ap not in [os.path.abspath(str(x)) for x in out]:
            out.append(c)
    return out


def magnet_staging_root() -> Path:
    """选择可用空间最大的本地暂存根目录。"""
    best: Path | None = None
    best_free = -1
    for c in magnet_root_candidates():
        try:
            c.mkdir(parents=True, exist_ok=True)
            if not os.access(str(c), os.W_OK):
                continue
            free = shutil.disk_usage(str(c)).free
            if free > best_free:
                best_free = free
                best = c
        except Exception:
            continue
    if best is None:
        raise RuntimeError("无法创建磁力下载本地暂存目录")
    return best


def magnet_job_dir(job_id: str, job: dict) -> Path:
    existing = str(job.get("staging_dir") or "").strip()
    if existing:
        try:
            p = Path(existing)
            allowed = {os.path.abspath(str(c)) for c in magnet_root_candidates()}
            if p.name == job_id and os.path.abspath(str(p.parent)) in allowed:
                p.mkdir(parents=True, exist_ok=True)
                return p
        except Exception:
            pass
    d = magnet_staging_root() / job_id
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_remove_magnet_dir(job_id: str, path: str | Path) -> None:
    try:
        p = Path(path)
        if p.name != job_id or p.is_symlink():
            return
        allowed = {os.path.abspath(str(c)) for c in magnet_root_candidates()}
        if os.path.abspath(str(p.parent)) not in allowed:
            return
        shutil.rmtree(p, ignore_errors=True)
    except Exception:
        pass


def cleanup_orphan_magnet_staging() -> None:
    """清理不属于当前任务或已完成任务的磁力本地暂存目录；失败/取消/进行中保留续传。"""
    try:
        with JOBS_LOCK:
            jobs = {jid: j for jid, j in JOBS.items()}
        for root in magnet_root_candidates():
            if not root.exists() or not root.is_dir():
                continue
            for child in list(root.iterdir()):
                if not child.is_dir() or child.is_symlink():
                    continue
                j = jobs.get(child.name)
                if j is None or j.get("status") == STATUS_FINISHED:
                    shutil.rmtree(child, ignore_errors=True)
    except Exception:
        pass


def is_direct_url(url: str) -> bool:
    url = (url or "").strip()
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    u = urlparse(url)
    return u.scheme in ("http", "https") and bool(u.netloc)


def is_magnet_link(url: str) -> bool:
    url = (url or "").strip()
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return False
    if not url.lower().startswith("magnet:?"):
        return False
    return bool(re.search(r"xt=urn:(?:btih|btmh):[A-Za-z0-9]+", url, re.I))


def _direct_cd_filename(cd: str) -> str:
    if not cd:
        return ""
    m = re.search(r"filename\*\s*=\s*([^;]+)", cd, re.I)
    if m:
        raw = m.group(1).strip().strip('"')
        if "''" in raw:
            raw = raw.split("''", 1)[1]
        val = unquote(raw).strip()
        if val:
            return val
    m = re.search(r'filename\s*=\s*"([^"]*)"', cd, re.I) or re.search(r"filename\s*=\s*([^;]+)", cd, re.I)
    if m:
        val = unquote(m.group(1).strip().strip('"')).strip()
        if val:
            return val
    return ""


def probe_direct_url(url: str) -> dict:
    """探测直链：返回 {size,name,supports_range,final_url}；失败抛 RuntimeError。"""
    req = urllib.request.Request(url, method="GET", headers={
        "User-Agent": _DIRECT_UA,
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Range": "bytes=0-0",
    })
    size = -1
    supports = False
    name = ""
    final_url = url
    try:
        resp = _NO_PROXY_OPENER.open(req, timeout=25)
    except urllib.error.HTTPError as he:
        code = int(getattr(he, "code", 0) or 0)
        if code == 416:
            cr = str(he.headers.get("Content-Range") or "")
            m = re.search(r"/(\d+)\s*$", cr)
            if m and int(m.group(1)) == 0:
                final_url = str(he.geturl() or url)
                nm = _direct_cd_filename(str(he.headers.get("Content-Disposition") or ""))
                if not nm:
                    nm = unquote(urlparse(final_url).path.rstrip("/").rsplit("/", 1)[-1]) or "direct.bin"
                return {"size": 0, "name": win_safe_segment(nm), "supports_range": True, "final_url": final_url}
            raise RuntimeError("直链返回 HTTP 416（链接可能已失效或不支持 Range）")
        try:
            snippet = he.read(240).decode("utf-8", "replace").strip().replace("\n", " ")[:120]
        except Exception:
            snippet = ""
        raise RuntimeError("直链返回 HTTP %d %s" % (code, snippet))
    except Exception as exc:
        raise RuntimeError("直链探测失败: %s" % exc)

    try:
        with resp:
            code = int(getattr(resp, "status", 200) or 200)
            headers = resp.headers
            final_url = str(resp.geturl() or url)
            if code == 206:
                supports = True
                cr = str(headers.get("Content-Range") or "")
                m = re.search(r"/(\d+)\s*$", cr)
                if m:
                    size = int(m.group(1))
                name = _direct_cd_filename(str(headers.get("Content-Disposition") or ""))
                try:
                    resp.read(1)
                except Exception:
                    pass
            elif code == 200:
                cl = str(headers.get("Content-Length") or "").strip()
                if cl.isdigit():
                    size = int(cl)
                name = _direct_cd_filename(str(headers.get("Content-Disposition") or ""))
            elif code == 416:
                cr = str(headers.get("Content-Range") or "")
                m = re.search(r"/(\d+)\s*$", cr)
                if m and int(m.group(1)) == 0:
                    size = 0
                    supports = True
                else:
                    raise RuntimeError("直链返回 HTTP 416（链接可能已失效或不支持 Range）")
            else:
                try:
                    snippet = resp.read(240).decode("utf-8", "replace").strip().replace("\n", " ")[:120]
                except Exception:
                    snippet = ""
                raise RuntimeError("直链返回 HTTP %d %s" % (code, snippet))
    except urllib.error.HTTPError as he:
        raise RuntimeError("直链探测失败: HTTP %d" % int(getattr(he, "code", 0) or 0))
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("直链探测失败: %s" % exc)

    if not name:
        seg = unquote(urlparse(final_url).path.rstrip("/").rsplit("/", 1)[-1])
        name = seg or "direct.bin"
    if size < 0:
        # 有些服务器不回应 Range，但 HEAD 会返回 Content-Length
        try:
            hreq = urllib.request.Request(final_url, method="HEAD", headers={"User-Agent": _DIRECT_UA, "Accept": "*/*"})
            with _NO_PROXY_OPENER.open(hreq, timeout=20) as hr:
                if int(getattr(hr, "status", 200) or 200) == 200:
                    cl = str(hr.headers.get("Content-Length") or "").strip()
                    if cl.isdigit():
                        size = int(cl)
                    if not name:
                        name = _direct_cd_filename(str(hr.headers.get("Content-Disposition") or ""))
        except Exception:
            pass
    if size < 0:
        raise RuntimeError("无法获取直链文件大小（服务器未返回 Content-Length）")
    return {"size": size, "name": win_safe_segment(name), "supports_range": supports, "final_url": final_url}


def preflight_smb_space(job_id: str, files: list[dict], probe_path: str) -> None:
    remaining = job_remaining_bytes({"files": files})
    if remaining <= 0:
        return
    other_remaining = 0
    with JOBS_LOCK:
        for oj in JOBS.values():
            if oj.get("id") == job_id:
                continue
            if oj.get("status") in (STATUS_TRANSFERRING, STATUS_DOWNLOADING, STATUS_PUSHING, STATUS_RELAYING):
                other_remaining += job_remaining_bytes(oj)
    freeinfo = probe_smb_free(probe_path)
    if freeinfo is None:
        return
    free_b = int(freeinfo.get("free") or 0)
    if remaining + other_remaining + PREFLIGHT_MARGIN > free_b:
        extra = "（含并行任务预留 %s）" % human_size(other_remaining) if other_remaining > 0 else ""
        raise RuntimeError(
            "目标共享目录剩余空间不足：本次还需 %s%s，可用 %s（预留 %s 余量）；请清理共享目录后再点“续传重试”" % (
                human_size(remaining), extra, human_size(free_b), human_size(PREFLIGHT_MARGIN)))


def merge_file_progress(prev: dict | None, cur: dict) -> dict:
    if not isinstance(prev, dict):
        return cur
    if int(prev.get("size") or 0) != int(cur.get("size") or 0):
        return cur
    for k in ("parts_done", "part_offset", "part_size", "total_parts", "done", "final_rel",
              "md5_local", "md5_netdisk", "md5_match", "md5_verified", "md5_state",
              "md5_progress", "md5_error", "md5_source"):
        if prev.get(k) is not None:
            cur[k] = prev[k]
    return cur


def finish_files_job(job_id: str, files: list[dict], cred: dict, set_job, verify_md5: bool,
                     kind_label: str = "分片中转", remote_target: str = "") -> None:
    total_size = sum(int(f.get("size") or 0) for f in files)
    if not remote_target:
        remote_target = "\\\\%s\\%s\\%s" % (
            cred["host"], cred["share"], (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/"),
        )
    pending_md5 = [f for f in files if f.get("done") and not f.get("md5_verified")]
    want_verify = bool(verify_md5) and bool(pending_md5)
    if want_verify:
        for f in pending_md5:
            f["md5_state"] = "pending"
            f["md5_progress"] = 0
        base_msg = "已落盘目标共享目录（%s %d 个文件，共 %s，后台MD5校验中）" % (
            kind_label, len(files), human_size(total_size))
        verify_state = "pending"
    else:
        note = md5_summary_note(files)
        base_msg = "已落盘目标共享目录（%s %d 个文件，共 %s%s）" % (
            kind_label, len(files), human_size(total_size), note)
        verify_state = "done" if verify_md5 else "disabled"
    set_job(
        status=STATUS_FINISHED,
        message=base_msg,
        remote_target=remote_target,
        base_message=base_msg,
        verify_md5=verify_md5,
        verify_state=verify_state,
        cache_state="cleared",
        cache_bytes=0,
        cache_waiting=False,
    )
    remove_job_cache(job_id)
    if want_verify:
        enqueue_verify(job_id)


def run_direct_job(job_id: str, job: dict, cred: dict, set_job, verify_md5: bool) -> None:
    url = job.get("url") or ""
    set_job(status=STATUS_RELAYING, message="解析直链信息…")
    if _is_canceled(job_id):
        raise JobCanceled()
    info = probe_direct_url(url)
    name = win_safe_segment(info.get("name") or "direct.bin")
    size = int(info.get("size") or 0)
    rel = ["直链下载", name]
    prev = None
    for old in (job.get("files") or []):
        if isinstance(old, dict) and old.get("path") == url:
            prev = old
            break
    f = merge_file_progress(prev, {"name": name, "path": url, "size": size, "rel": rel})
    files = [f]
    preflight_smb_space(job_id, files, url)
    set_job(status=STATUS_RELAYING, files=files, message=job_progress_text(files, "准备下载直链…"))
    if not f.get("done"):
        run_relay_file(job_id, f, files, cred, set_job)
        set_job(message=job_progress_text(files, "%s 已落盘" % f["name"]))
    remote_dir = (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/")
    remote_target = "\\\\%s\\%s\\%s\\直链下载" % (cred["host"], cred["share"], remote_dir)
    finish_files_job(job_id, files, cred, set_job, verify_md5, kind_label="直链下载", remote_target=remote_target)


def _local_jsonrpc(port: int, secret: str, method: str, params: list | None = None, timeout: float = 10) -> object:
    payload = json.dumps({
        "jsonrpc": "2.0", "id": "pant", "method": method,
        "params": ["token:" + secret] + list(params or []),
    }).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d/jsonrpc" % port, data=payload,
        headers={"Content-Type": "application/json"},
    )
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read()
    data = json.loads(raw.decode("utf-8"))
    if isinstance(data, dict) and data.get("error"):
        err = data["error"]
        raise RuntimeError(err.get("message") if isinstance(err, dict) else str(err))
    return data.get("result") if isinstance(data, dict) else None


def _choose_free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _tail_file(path: Path, n: int = 600) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:].strip()
    except Exception:
        return ""


def _stop_aria2(proc, port: int, secret: str) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            try:
                _local_jsonrpc(port, secret, "aria2.shutdown", timeout=3)
            except Exception:
                pass
            try:
                proc.wait(timeout=6)
            except Exception:
                try:
                    _local_jsonrpc(port, secret, "aria2.forceShutdown", timeout=2)
                except Exception:
                    pass
                try:
                    proc.wait(timeout=4)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        pass
    except Exception:
        pass


def run_aria2_magnet(job_id: str, job: dict, job_dir: Path, set_job) -> list:
    if not aria2_available():
        raise RuntimeError("下载主机未安装 aria2c（请安装 aria2c 后重试）")
    port = _choose_free_port()
    secret = secrets.token_hex(12)
    log_path = LOG_DIR / ("magnet-%s.log" % job_id)
    try:
        if log_path.exists() and log_path.stat().st_size > 1024 * 1024:
            log_path.write_text("", encoding="utf-8")
    except Exception:
        pass
    logf = None
    proc = None
    try:
        logf = open(log_path, "ab")
        cmd = [
            _aria2_bin(),
            "--enable-rpc=true",
            "--rpc-listen-all=false",
            "--rpc-listen-port=%d" % port,
            "--rpc-secret=%s" % secret,
            "--dir=%s" % str(job_dir),
            "--continue=true",
            "--seed-time=0",
            "--file-allocation=none",
            "--bt-max-peers=64",
            "--enable-dht=true",
            "--enable-dht6=false",
            "--bt-save-metadata=false",
            "--console-log-level=warn",
            "--summary-interval=0",
            "--stop-with-process=%d" % os.getpid(),
        ]
        proc = subprocess.Popen(
            cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=str(BASE_DIR),
        )
        ready = False
        deadline = time.time() + 20
        while time.time() < deadline:
            if _is_canceled(job_id):
                raise JobCanceled()
            if proc.poll() is not None:
                break
            try:
                _local_jsonrpc(port, secret, "aria2.getVersion", timeout=2)
                ready = True
                break
            except Exception:
                time.sleep(0.3)
        if not ready:
            raise RuntimeError("aria2 RPC 启动失败: %s" % (_tail_file(log_path) or ("rc=%s" % proc.poll())))
        gid = _local_jsonrpc(port, secret, "aria2.addUri", [[job["url"]], {
            "dir": str(job_dir), "seed-time": "0", "file-allocation": "none",
        }], timeout=15)
        if not gid:
            raise RuntimeError("aria2 未返回任务 GID")
        last_save = 0.0
        last_completed = -1
        last_change = time.time()
        space_checked = False
        meta_name = str(job.get("name") or "")
        keys = ["gid", "status", "totalLength", "completedLength", "downloadSpeed",
                "errorCode", "errorMessage", "connections", "bittorrent"]
        while True:
            if _is_canceled(job_id):
                raise JobCanceled()
            try:
                st = _local_jsonrpc(port, secret, "aria2.tellStatus", [gid, keys], timeout=10) or {}
            except Exception as rpc_exc:
                if proc.poll() is not None:
                    raise RuntimeError("aria2 已退出（rc=%s）: %s" % (proc.poll(), _tail_file(log_path)))
                if time.time() - last_change > 30:
                    raise RuntimeError("aria2 RPC 无响应: %s" % rpc_exc)
                time.sleep(1)
                continue
            status = str(st.get("status") or "")
            total = int(st.get("totalLength") or 0)
            completed = int(st.get("completedLength") or 0)
            bt = st.get("bittorrent") or {}
            info = bt.get("info") or {}
            nm = str(info.get("name") or "")
            if nm:
                meta_name = nm
            if total > 0 and completed != last_completed:
                last_completed = completed
                last_change = time.time()
            if total > 0 and not space_checked:
                try:
                    free_b = shutil.disk_usage(str(job_dir)).free
                except Exception:
                    free_b = None
                if free_b is not None:
                    remain_b = max(0, total - completed)
                    reserve = max(0, MAGNET_RESERVE_MB) * 1024 * 1024
                    if remain_b + reserve > free_b:
                        raise RuntimeError(
                            "下载主机暂存空间不足：磁力任务还需 %s，本机可用 %s（清理空间后点“续传重试”）" % (
                                human_size(remain_b), human_size(free_b)))
                space_checked = True
            if status == "complete":
                finfo = _local_jsonrpc(port, secret, "aria2.tellStatus", [gid, ["files", "bittorrent"]], timeout=15) or {}
                return finfo.get("files") or []
            if status in ("error", "removed"):
                em = str(st.get("errorMessage") or st.get("errorCode") or status)
                raise RuntimeError("aria2 下载失败: %s" % em[:300])
            if status == "paused":
                try:
                    _local_jsonrpc(port, secret, "aria2.unpause", [gid], timeout=5)
                except Exception:
                    pass
            if time.time() - last_change > MAGNET_IDLE_TIMEOUT:
                raise RuntimeError("磁力下载超过 %d 秒无进度，已终止（可点“续传重试”继续）" % MAGNET_IDLE_TIMEOUT)
            nowts = time.time()
            if nowts - last_save >= 1.0:
                last_save = nowts
                speed = int(st.get("downloadSpeed") or 0)
                if total <= 0:
                    msg = "获取磁力元数据中…" + ((" · " + meta_name) if meta_name else "")
                    pct = 0
                else:
                    pct = int(completed * 100 / total) if total > 0 else 0
                    msg = "磁力下载 %d%%（%s / %s，%s/s）" % (
                        pct, human_size(completed), human_size(total), human_size(speed))
                    if meta_name:
                        msg = "磁力下载：%s · %s" % (meta_name, msg)
                set_job(message=msg[:500], name=meta_name or job.get("name") or "",
                        download_progress=pct, download_bytes=completed, download_total=total,
                        download_speed=speed)
            time.sleep(1.0)
    finally:
        _stop_aria2(proc, port, secret)
        try:
            if logf is not None:
                logf.close()
        except Exception:
            pass


def scan_magnet_files(job_id: str, job: dict, job_dir: Path, raw_files: list) -> list[dict]:
    root = job_dir.resolve()
    paths: list[Path] = []
    seen: set[str] = set()
    for item in (raw_files or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("selected", "true")).lower() == "false":
            continue
        rawp = str(item.get("path") or "")
        if not rawp:
            continue
        try:
            rp = Path(rawp).resolve()
            if os.path.commonpath([str(root), str(rp)]) != str(root):
                continue
        except Exception:
            continue
        if not rp.is_file() or rp.name.endswith(".aria2"):
            continue
        if str(rp) in seen:
            continue
        seen.add(str(rp))
        paths.append(rp)
    if not paths:
        for rp in sorted(root.rglob("*")):
            if rp.is_file() and not rp.name.endswith(".aria2"):
                paths.append(rp)
    old_by_key = {}
    for old in (job.get("files") or []):
        if isinstance(old, dict) and old.get("rel"):
            old_by_key["/".join(str(x) for x in old["rel"])] = old
    result: list[dict] = []
    for rp in paths:
        try:
            rel_raw = rp.relative_to(root).parts
        except Exception:
            continue
        parts = [win_safe_segment(seg) for seg in rel_raw if seg not in ("", ".", "..")]
        if not parts:
            continue
        rel = ["磁力下载"] + parts
        key = "/".join(rel)
        try:
            size = rp.stat().st_size
        except Exception:
            continue
        cur = {
            "name": parts[-1], "rel": rel,
            "path": "magnet:%s/%s" % (job_id, "/".join(parts)),
            "size": size, "local_path": str(rp),
        }
        prev = old_by_key.get(key) or {}
        if int(prev.get("size") or 0) == size:
            for k in ("done", "final_rel", "md5_local", "md5_netdisk", "md5_match",
                      "md5_verified", "md5_state", "md5_progress", "md5_error", "md5_source"):
                if prev.get(k) is not None:
                    cur[k] = prev[k]
        result.append(cur)
    result.sort(key=lambda x: "/".join(x["rel"]))
    return result


def run_smb_put_upload(job_id: str, pending: list[dict], files: list[dict], manifest_path: Path, set_job) -> None:
    args = [str(BIN), "smb-put", "-manifest", str(manifest_path), "-smb-config", str(CRED_FILE)]
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env=pcs_env(), cwd=str(BASE_DIR), bufsize=1,
    )
    err_tail: deque = deque(maxlen=40)

    def _drain_err():
        try:
            for ln in proc.stderr:  # type: ignore[union-attr]
                err_tail.append(ln.rstrip("\n"))
        except Exception:
            pass

    threading.Thread(target=_drain_err, daemon=True).start()
    last_save = 0.0
    canceled = False
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            if _is_canceled(job_id):
                canceled = True
                try:
                    proc.kill()
                except Exception:
                    pass
                break
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            et = ev.get("type")
            try:
                idx = int(ev.get("index") or 0)
            except Exception:
                continue
            if idx < 0 or idx >= len(pending):
                continue
            f = pending[idx]
            if et == "file_start":
                f["upload_bytes"] = 0
                f["upload_size"] = int(ev.get("size") or f.get("size") or 0)
            elif et == "file_resume":
                f["upload_bytes"] = int(ev.get("resume_from") or 0)
            elif et == "progress":
                f["upload_bytes"] = int(ev.get("bytes") or 0)
                f["upload_size"] = int(ev.get("size") or f.get("size") or 0)
                nowts = time.time()
                if nowts - last_save >= 1.0:
                    last_save = nowts
                    us = int(f["upload_size"])
                    ub = int(f.get("upload_bytes") or 0)
                    pct = int(ub * 100 / us) if us > 0 else 100
                    set_job(message=("落盘目标共享目录：%s %d%%（%s / %s）" % (
                        f.get("name", ""), pct, human_size(ub), human_size(us)))[:500])
            elif et == "file_done":
                f["done"] = True
                f["md5_local"] = str(ev.get("md5") or "")
                f["md5_verified"] = bool(f["md5_local"])
                f["md5_netdisk"] = ""
                f["md5_source"] = "local"
                f["md5_state"] = "done"
                f["md5_progress"] = 100
                f.pop("upload_bytes", None)
                f.pop("upload_size", None)
                set_job(files=files, message=("落盘目标共享目录：%s 已完成" % f.get("name", ""))[:500])
        rc = proc.wait()
        if canceled or _is_canceled(job_id):
            raise JobCanceled()
        if rc != 0:
            tail = " | ".join(x for x in list(err_tail)[-4:] if x)
            raise RuntimeError("搬运到目标共享目录失败（rc=%s）: %s（本地暂存保留，可点“续传重试”）" % (rc, tail[-300:]))
    except Exception:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
        raise


def run_magnet_job(job_id: str, job: dict, cred: dict, set_job) -> None:
    job_dir = magnet_job_dir(job_id, job)
    set_job(staging_dir=str(job_dir), status=STATUS_DOWNLOADING, message="准备磁力下载…")
    if _is_canceled(job_id):
        raise JobCanceled()
    files: list[dict] = []
    if job.get("downloaded"):
        old_files = [f for f in (job.get("files") or []) if isinstance(f, dict)]
        ok = bool(old_files)
        for f in old_files:
            lp = str(f.get("local_path") or "")
            if not f.get("done") and (not lp or not os.path.isfile(lp)):
                ok = False
                break
        if ok:
            files = old_files
        else:
            set_job(downloaded=False, files=[])
    if not files:
        set_job(status=STATUS_DOWNLOADING, message="启动 aria2，获取磁力元数据…", files=[], downloaded=False)
        raw_files = run_aria2_magnet(job_id, job, job_dir, set_job)
        files = scan_magnet_files(job_id, job, job_dir, raw_files)
        if not files:
            raise RuntimeError("磁力下载完成，但未在本地暂存目录找到文件")
        set_job(downloaded=True, files=files, message="磁力下载完成，准备落盘目标共享目录…")
    if _is_canceled(job_id):
        raise JobCanceled()
    preflight_smb_space(job_id, files, "/")
    pending = [f for f in files if not f.get("done")]
    remote_dir = (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/")
    if pending:
        set_job(status=STATUS_RELAYING, message="落盘目标共享目录：准备写入 %d 个文件…" % len(pending), files=files)
        manifest_files = []
        for f in pending:
            final_rel = "/".join([remote_dir] + list(f["rel"]))
            f["final_rel"] = final_rel
            manifest_files.append({
                "src": f["local_path"],
                "dest_rel": final_rel + ".pantmp",
                "final_rel": final_rel,
            })
        manifest_path = job_dir.parent / ("%s.manifest.json" % job_id)
        manifest_path.write_text(json.dumps({"files": manifest_files}, ensure_ascii=False), encoding="utf-8")
        try:
            run_smb_put_upload(job_id, pending, files, manifest_path, set_job)
        finally:
            try:
                manifest_path.unlink()
            except Exception:
                pass
    total_size = sum(int(f.get("size") or 0) for f in files)
    vcount = sum(1 for f in files if f.get("md5_verified"))
    note = ("，本地MD5 %d/%d" % (vcount, len(files))) if vcount else ""
    if len(files) == 1 and files[0].get("md5_local"):
        note = "，本地MD5 %s" % files[0]["md5_local"]
    base_msg = "已落盘目标共享目录（磁力下载 %d 个文件，共 %s%s）" % (
        len(files), human_size(total_size), note)
    remote_target = "\\\\%s\\%s\\%s\\磁力下载" % (cred["host"], cred["share"], remote_dir)
    set_job(
        status=STATUS_FINISHED,
        message=base_msg,
        base_message=base_msg,
        remote_target=remote_target,
        files=files,
        verify_md5=False,
        verify_state="done",
        cache_state="cleared",
        cache_bytes=0,
        cache_waiting=False,
        download_progress=100,
        download_bytes=total_size,
        download_total=total_size,
        download_speed=0,
    )
    safe_remove_magnet_dir(job_id, job_dir)


# ===== 扫码登录会话 =====
LOGIN_LOCK = threading.RLock()
login_proc: subprocess.Popen | None = None
login_state = {
    "status": "idle",        # idle|waiting|done|failed|canceled|timeout
    "message": "",
    "started": "",
    "qr_ready": False,
}


def who_uid() -> int:
    """返回当前登录 uid；未登录/失败返回 0。"""
    rc, out, _ = run_pcs(["who", "--json"], timeout=20)
    if rc != 0 or not out:
        return 0
    try:
        return int(json.loads(out).get("uid", 0))
    except Exception:
        return 0


def start_login() -> dict:
    global login_proc
    with LOGIN_LOCK:
        if login_proc is not None and login_proc.poll() is None:
            return dict(login_state)
        LOGIN_LOG.write_text("", encoding="utf-8")
        login_proc = subprocess.Popen(
            [str(BIN), "login", "-qr"],
            env=pcs_env(), cwd=str(BASE_DIR),
            stdout=open(LOGIN_LOG, "ab"), stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        login_state.update({
            "status": "waiting",
            "message": "等待生成二维码…",
            "started": now(),
            "qr_ready": False,
        })
        return dict(login_state)


def reap_login() -> None:
    """后台回收登录子进程并刷新状态。"""
    global login_proc
    with LOGIN_LOCK:
        if login_proc is None or login_proc.poll() is None:
            return
        rc = login_proc.returncode
        login_proc = None
        if rc == 0 and who_uid() > 0:
            login_state.update({"status": "done", "message": "扫码登录成功", "qr_ready": False})
        elif rc in (130, 143):
            login_state.update({"status": "canceled", "message": "已取消扫码", "qr_ready": False})
        else:
            tail = ""
            try:
                tail = LOGIN_LOG.read_text(encoding="utf-8", errors="replace")[-300:]
            except Exception:
                pass
            login_state.update({"status": "failed", "message": "扫码登录失败: " + tail, "qr_ready": False})


def cancel_login() -> None:
    global login_proc
    with LOGIN_LOCK:
        if login_proc is not None and login_proc.poll() is None:
            login_proc.terminate()
            try:
                login_proc.wait(timeout=5)
            except Exception:
                login_proc.kill()
        login_proc = None
        login_state.update({"status": "canceled", "message": "已取消扫码", "qr_ready": False})


def login_status() -> dict:
    reap_login()
    with LOGIN_LOCK:
        state = dict(login_state)
    state["qr_ready"] = QR_PNG.exists()
    state["logged_in"] = who_uid() > 0
    return state


# ===== 分片中转（主链路） =====
class JobCanceled(Exception):
    pass


_WIN_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')


def win_safe_segment(name: str) -> str:
    """把网盘文件名/目录名清理成 Windows 可用的一段路径（不改变常见中文名）。"""
    name = _WIN_BAD.sub("_", str(name)).rstrip(" .")
    return name or "_"


def list_netdisk_json(path: str) -> list[dict]:
    """`pant ls --json <path>` → [ {path,name,size,is_dir,md5,...}, ... ]；失败或空返回 []。"""
    rc, out, err = run_pcs(["ls", "--json", path], timeout=120)
    if rc != 0 or not out:
        return []
    try:
        data = json.loads(out)
    except Exception:
        return []
    return data if isinstance(data, list) else []


def list_netdisk_entries(path: str) -> dict:
    """列出网盘目录（结构化 JSON），供网页「网盘文件」浏览器使用。

    `pant ls --json <path>` 输出字段：fs_id/path/name/size/is_dir/ctime/mtime(/md5)。
    返回 {ok, path, parent, entries:[{name,path,is_dir,size,mtime,md5}], error?, need_login?}。
    """
    p = (path or "/").strip() or "/"
    if not p.startswith("/"):
        p = "/" + p
    if p != "/":
        p = p.rstrip("/") or "/"
    try:
        rc, out, err = run_pcs(["ls", "--json", p], timeout=120)
    except Exception as exc:
        return {"ok": False, "path": p, "error": "调用 pant 失败: %s" % exc, "need_login": False}
    msg = (err or out or "").strip()
    if rc != 0 or not out:
        tail = msg[-300:] if msg else ("pant ls 退出码 %s" % rc)
        if "重新登录" in msg or "login" in msg.lower():
            return {"ok": False, "path": p, "error": "登录已失效：%s" % tail, "need_login": True}
        return {"ok": False, "path": p, "error": tail, "need_login": False}
    try:
        raw = json.loads(out)
    except Exception:
        return {"ok": False, "path": p, "error": "ls 输出无法解析为 JSON", "need_login": False}
    entries = []
    for e in (raw if isinstance(raw, list) else []):
        if not isinstance(e, dict):
            continue
        is_dir = bool(e.get("is_dir"))
        entries.append({
            "name": str(e.get("name") or ""),
            "path": str(e.get("path") or ((p.rstrip("/") + "/" + str(e.get("name") or "")) if p != "/" else "/" + str(e.get("name") or ""))),
            "is_dir": is_dir,
            "size": 0 if is_dir else int(e.get("size") or 0),
            "mtime": int(e.get("mtime") or 0),
            "md5": "" if is_dir else str(e.get("md5") or ""),
        })
    entries.sort(key=lambda x: (0 if x["is_dir"] else 1, x["name"].lower()))
    parent = None if p == "/" else (p.rsplit("/", 1)[0] or "/")
    return {"ok": True, "path": p, "parent": parent, "entries": entries, "time": now()}


def collect_targets(netdisk_path: str, include_dir_name: bool) -> list[dict]:
    """递归列出 netdisk_path 下所有文件。

    include_dir_name=True（用户直接提交网盘目录）时，相对路径带上该目录名；
    False（分享转存到独立 job 目录）时，相对路径从该目录的子项开始。
    返回项：{path, name, size, md5, rel:[路径段,...]}
    """
    base = (netdisk_path or "/").rstrip("/") or "/"
    bname = base.rsplit("/", 1)[-1] if base != "/" else ""
    prefix_root = [win_safe_segment(bname)] if (include_dir_name and bname) else []
    result: list[dict] = []
    entries = list_netdisk_json(base)
    if entries:
        stack = [(e, list(prefix_root)) for e in entries]
        while stack:
            e, prefix = stack.pop()
            if e.get("is_dir"):
                sub = list_netdisk_json(e.get("path") or (base.rstrip("/") + "/" + e.get("name", "")))
                child_prefix = prefix + [win_safe_segment(e.get("name", ""))]
                for se in sub:
                    stack.append((se, list(child_prefix)))
            else:
                result.append({
                    "path": e.get("path"),
                    "name": e.get("name", ""),
                    "size": int(e.get("size") or 0),
                    "md5": e.get("md5", ""),
                    "rel": prefix + [win_safe_segment(e.get("name", ""))],
                })
    else:
        # 不是目录（或为空）：按单个文件处理 —— 列父目录匹配文件名
        parent = base.rsplit("/", 1)[0] or "/"
        fname = base.rsplit("/", 1)[-1]
        for e in list_netdisk_json(parent):
            if e.get("name") == fname and not e.get("is_dir"):
                result.append({
                    "path": e.get("path") or base,
                    "name": e.get("name", fname),
                    "size": int(e.get("size") or 0),
                    "md5": e.get("md5", ""),
                    "rel": [win_safe_segment(e.get("name", fname))],
                })
                break
    result.sort(key=lambda x: "/".join(x["rel"]))
    return result


def job_progress_text(files: list[dict], current: str | None = None) -> str:
    total_size = sum(int(f.get("size") or 0) for f in files)
    done_bytes = 0
    for f in files:
        ps = int(f.get("part_size") or PART_SIZE)
        tp = f.get("total_parts")
        if f.get("done"):
            done_bytes += int(f.get("size") or 0)
        elif tp:
            pd = int(f.get("parts_done") or 0)
            po = int(f.get("part_offset") or 0)
            done_bytes += min(int(f.get("size") or 0), pd * ps + max(0, po))
    pct = int(done_bytes * 100 / total_size) if total_size > 0 else (100 if files and all(f.get("done") for f in files) else 0)
    msg = "分片中转 %d%%（%s / %s）" % (pct, human_size(done_bytes), human_size(total_size))
    if current:
        msg += " · " + current
    return msg


def file_cur_text(f: dict) -> str:
    """当前文件的段进度文案，含段内百分比（ui4）。"""
    name = f.get("name", "")
    tp = max(int(f.get("total_parts") or 0), 1)
    pd = int(f.get("parts_done") or 0)
    po = max(int(f.get("part_offset") or 0), 0)
    ps = int(f.get("part_size") or PART_SIZE)
    cur_part = min(pd + 1, tp)
    s = "%s 第 %d/%d 段" % (name, cur_part, tp)
    if po > 0 and pd < tp:
        plen = min(ps, max(0, int(f.get("size") or 0) - pd * ps))
        pct = min(100, int(po * 100 / plen)) if plen > 0 else 0
        s += " · 段内 %d%%" % pct
    return s


def _is_canceled(job_id: str) -> bool:
    with JOBS_LOCK:
        j = JOBS.get(job_id)
        return bool(j) and j.get("status") == STATUS_CANCELED


def run_relay_file(job_id: str, f: dict, files: list[dict], cred: dict, set_job) -> None:
    """对单个文件执行分片中转（断点续传）。完成后 f["done"]=True；取消抛 JobCanceled；失败抛 RuntimeError。"""
    remote_dir = (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/")
    final_rel = "/".join([remote_dir] + list(f["rel"]))
    tmp_rel = final_rel + ".pantmp"
    size = int(f.get("size") or 0)
    part_size = int(f.get("part_size") or PART_SIZE)
    total_parts = (size + part_size - 1) // part_size if size > 0 else 0
    f["size"] = size
    f["part_size"] = part_size
    f["total_parts"] = total_parts
    f["final_rel"] = final_rel
    f.setdefault("parts_done", 0)
    f["parts_done"] = int(f.get("parts_done") or 0)

    # SMB 离线本地缓存参数（正常直写路径不会创建/写入缓存文件）
    cache_dir = None
    cache_limit_bytes = max(0, CACHE_LIMIT_MB) * 1024 * 1024
    cache_reserve_bytes = max(0, CACHE_RESERVE_MB) * 1024 * 1024
    if cache_root_usable():
        cache_dir = cache_file_dir(job_id, final_rel)

    last_err = ""
    for attempt in range(1, RELAY_RUN_ATTEMPTS + 1):
        if _is_canceled(job_id):
            raise JobCanceled()
        start_part = int(f.get("parts_done") or 0) + 1
        start_offset = max(int(f.get("part_offset") or 0), 0)
        if start_part > max(total_parts, 1):
            start_offset = 0
        args = [
            str(BIN), "relay", f["path"],
            "-dest-rel", tmp_rel,
            "-final-rel", final_rel,
            "-part-size", str(part_size),
            "-start-part", str(start_part),
            "-start-offset", str(start_offset),
            "-part-retries", str(PART_RETRIES),
            # 数据阶段只做落盘与大小校验；MD5 回读由后台校验线程异步执行，不阻塞队列
            "-verify-md5=false",
            "-smb-config", str(CRED_FILE),
        ]
        if cache_dir is not None:
            args += [
                "-cache-dir", str(cache_dir),
                "-cache-limit-bytes", str(cache_limit_bytes),
                "-cache-reserve-bytes", str(cache_reserve_bytes),
            ]
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=pcs_env(), cwd=str(BASE_DIR), bufsize=1,
        )
        err_tail: deque = deque(maxlen=30)

        def _drain_err():
            try:
                for line in proc.stderr:  # type: ignore[union-attr]
                    err_tail.append(line.rstrip("\n"))
            except Exception:
                pass

        threading.Thread(target=_drain_err, daemon=True).start()

        completed = False
        canceled = False
        idle_timeout = False
        last_emit = time.time()
        last_prog_save = 0.0
        last_cache_save = 0.0
        last_cache_ev = ""
        try:
            while True:
                if _is_canceled(job_id):
                    canceled = True
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break
                if time.time() - last_emit > RELAY_IDLE_TIMEOUT:
                    idle_timeout = True
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
                try:
                    r, _, _ = select.select([proc.stdout], [], [], 1.0)
                except Exception:
                    r = []
                if not r:
                    if proc.poll() is not None:
                        break
                    continue
                line = proc.stdout.readline()  # type: ignore[union-attr]
                if line == "":
                    break
                line = line.strip()
                if not line:
                    continue
                last_emit = time.time()
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                etype = ev.get("type")
                if etype == "meta":
                    f["size"] = int(ev.get("size", size))
                    f["total_parts"] = int(ev.get("total_parts", total_parts))
                    f["md5"] = f.get("md5") or ev.get("md5", "")
                    if start_offset > 0:
                        cur = file_cur_text(f) + "（段内续传）"
                    else:
                        cur = file_cur_text(f)
                    set_job(message=job_progress_text(files, cur))
                elif etype == "progress":
                    try:
                        f["part_offset"] = max(0, int(ev.get("part_offset") or 0))
                        if ev.get("part"):
                            f["parts_done"] = max(0, int(ev.get("part")) - 1)
                    except Exception:
                        pass
                    nowt = time.time()
                    if ev.get("done") or nowt - last_prog_save >= 1.0:
                        last_prog_save = nowt
                        set_job(message=job_progress_text(files, file_cur_text(f)))
                elif etype == "reconnect":
                    set_job(message=job_progress_text(
                        files, "%s SMB 断线，%d 秒后自动重连…" % (f.get("name", ""), int(ev.get("wait_sec") or 2))))
                elif etype == "reconnected":
                    if ev.get("from_cache"):
                        set_job(message=job_progress_text(
                            files, "%s SMB 已重连，准备回写本地缓存…" % f.get("name", "")))
                    else:
                        set_job(message=job_progress_text(files, file_cur_text(f) + " · SMB 已重连"))
                elif etype == "cache":
                    phase = str(ev.get("phase") or "")
                    active = bool(ev.get("active"))
                    cb = max(0, int(ev.get("cached_bytes") or 0))
                    lim = max(0, int(ev.get("limit_bytes") or cache_limit_bytes))
                    cp = max(0, int(ev.get("cached_parts") or 0))
                    ppart = max(0, int(ev.get("part") or 0))
                    pbase = max(0, int(ev.get("part_base") or 0))
                    pbytes = max(0, int(ev.get("part_bytes") or 0))
                    plen = max(0, int(ev.get("part_len") or 0))
                    pprog = max(0, int(ev.get("part_progress") or (pbase + pbytes)))
                    waiting = bool(ev.get("waiting"))
                    free_disk = max(0, int(ev.get("disk_free_bytes") or 0))
                    f["cache_state"] = phase or ("caching" if active else "cleared")
                    f["cache_part"] = ppart
                    f["cache_part_base"] = pbase
                    f["cache_part_bytes"] = pbytes
                    f["cache_part_len"] = plen
                    f["cache_bytes"] = cb
                    if phase == "cleared" or not active:
                        set_job(
                            message=job_progress_text(files, None),
                            cache_state="cleared", cache_bytes=0, cache_parts=0,
                            cache_waiting=False, cache_limit_bytes=lim, cache_disk_free_bytes=free_disk,
                        )
                    elif waiting or phase == "waiting":
                        pct = min(100, int(pprog * 100 / plen)) if plen > 0 else 0
                        cur = "%s SMB离线，本地缓存已满 %s/%s（第 %d 段缓存 %d%%），等待 SMB 恢复…" % (
                            f.get("name", ""), human_size(cb), human_size(lim), ppart or 1, pct)
                        set_job(
                            message=job_progress_text(files, cur),
                            cache_state="waiting", cache_bytes=cb, cache_parts=cp, cache_waiting=True,
                            cache_limit_bytes=lim, cache_disk_free_bytes=free_disk,
                        )
                    elif phase == "flushing":
                        cur = "%s SMB已恢复，正在回写本地缓存 %s/%s" % (
                            f.get("name", ""), human_size(cb), human_size(lim))
                        set_job(
                            message=job_progress_text(files, cur),
                            cache_state="flushing", cache_bytes=cb, cache_parts=cp, cache_waiting=False,
                            cache_limit_bytes=lim, cache_disk_free_bytes=free_disk,
                        )
                    else:
                        pct = min(100, int(pprog * 100 / plen)) if plen > 0 else 0
                        cur = "%s SMB离线，本地缓存 %s/%s · 第 %d 段已缓存 %d%%" % (
                            f.get("name", ""), human_size(cb), human_size(lim), ppart or 1, pct)
                        nowt = time.time()
                        evkey = "caching"
                        if evkey != last_cache_ev or nowt - last_cache_save >= 1.0:
                            last_cache_ev = evkey
                            last_cache_save = nowt
                            set_job(
                                message=job_progress_text(files, cur),
                                cache_state="caching", cache_bytes=cb, cache_parts=cp, cache_waiting=False,
                                cache_limit_bytes=lim, cache_disk_free_bytes=free_disk,
                            )
                elif etype == "cache_flush":
                    fp = max(0, int(ev.get("flushed") or 0))
                    ft = max(0, int(ev.get("total") or 0))
                    pct = min(100, int(fp * 100 / ft)) if ft > 0 else (100 if ev.get("done") else 0)
                    f["cache_state"] = "flushing"
                    cur = "%s SMB已恢复，回写本地缓存 %d%%（%s / %s）" % (
                        f.get("name", ""), pct, human_size(fp), human_size(ft))
                    set_job(message=job_progress_text(files, cur), cache_state="flushing", cache_waiting=False)
                elif etype == "part":
                    f["parts_done"] = int(ev.get("part", f.get("parts_done", 0)))
                    f["part_offset"] = 0
                    tp = int(f.get("total_parts") or 0)
                    cur = "%s 第 %d/%d 段完成" % (f["name"], f["parts_done"], tp)
                    set_job(message=job_progress_text(files, cur))
                elif etype == "verify":
                    vb = int(ev.get("bytes") or 0)
                    vt = int(ev.get("total") or f.get("size") or 0)
                    vpct = int(vb * 100 / vt) if vt > 0 else (100 if ev.get("done") else 0)
                    cur = "%s 回读MD5校验 %d%%" % (f["name"], vpct)
                    set_job(message=job_progress_text(files, cur))
                elif etype == "complete":
                    f["written_size"] = int(ev.get("size", f.get("size", 0)))
                    f["parts_done"] = int(ev.get("total_parts", f.get("total_parts", 0)))
                    f["part_offset"] = 0
                    f["cache_state"] = "cleared"
                    f["cache_bytes"] = 0
                    f["cache_part"] = 0
                    f["cache_part_base"] = 0
                    f["cache_part_bytes"] = 0
                    if ev.get("verify_md5"):
                        f["md5_local"] = str(ev.get("md5") or "")
                        f["md5_netdisk"] = str(ev.get("md5_netdisk") or f.get("md5") or "")
                        f["md5_match"] = bool(ev.get("md5_match"))
                        f["md5_verified"] = bool(f["md5_local"])
                    completed = True
        finally:
            try:
                rc = proc.wait(timeout=20)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                rc = proc.wait()

        if canceled:
            raise JobCanceled()
        if completed and rc == 0:
            f["done"] = True
            return
        # 失败：整理错误信息，等待后从首个未完成分片续传
        tail_txt = " | ".join(x for x in list(err_tail)[-4:] if x)
        if idle_timeout:
            last_err = "relay 超过 %d 秒无进度，已终止" % RELAY_IDLE_TIMEOUT
        else:
            last_err = "relay rc=%s 起于第 %d 段(段内 offset=%d): %s" % (rc, start_part, int(f.get("part_offset") or 0), tail_txt[-400:])
        if attempt < RELAY_RUN_ATTEMPTS and not _is_canceled(job_id):
            set_job(message="第 %d 次中转失败，%d 秒后从第 %d 段（段内 %s）续传…" % (
                attempt, 5 * attempt, int(f.get("parts_done") or 0) + 1, human_size(int(f.get("part_offset") or 0))))
            time.sleep(5 * attempt)
    raise RuntimeError("分片中转失败（%s）: %s" % (f.get("name"), last_err))


def job_remaining_bytes(job: dict) -> int:
    """估算任务尚未写入目标共享目录的剩余字节数（含已持久化的段内偏移）。"""
    total = 0
    for f in job.get("files") or []:
        if not isinstance(f, dict) or f.get("done"):
            continue
        ps = int(f.get("part_size") or PART_SIZE)
        pd = int(f.get("parts_done") or 0)
        po = max(0, int(f.get("part_offset") or 0))
        rem = int(f.get("size") or 0) - pd * ps - po
        if rem > 0:
            total += rem
    return total


def probe_smb_free(netdisk_path: str) -> dict | None:
    """调用 pant relay -probe-free 查询 SMB 共享剩余空间；失败返回 None（不阻断任务）。"""
    try:
        rc, out, err = run_pcs([
            "relay", netdisk_path, "-probe-free",
            "-dest-rel", "BaiduNetdiskDownloads/.probe",
            "-smb-config", str(CRED_FILE),
        ], timeout=60)
    except Exception:
        return None
    if rc != 0:
        return None
    for line in reversed((out or "").splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        if ev.get("type") == "free":
            return ev
    return None


def md5_summary_note(files: list[dict]) -> str:
    note = ""
    vcount = sum(1 for f in files if f.get("md5_verified"))
    failed = sum(1 for f in files if f.get("md5_state") == "failed")
    if vcount:
        note = "，回读MD5校验 %d/%d" % (vcount, len(files))
        if len(files) == 1 and files[0].get("md5_local"):
            note = "，回读MD5 %s" % files[0]["md5_local"]
            if files[0].get("md5_netdisk"):
                note += "（与网盘MD5%s）" % ("一致" if files[0].get("md5_match") else "不一致，分片上传文件属正常")
        if failed:
            note += "，%d 个校验失败" % failed
    elif failed:
        note = "，后台MD5校验失败（可点“重新校验MD5”）"
    return note


def enqueue_verify(job_id: str) -> bool:
    with VERIFY_LOCK:
        if job_id in VERIFY_PENDING:
            return False
        VERIFY_PENDING.add(job_id)
    VERIFY_QUEUE.put(job_id)
    return True


def run_verify_job(job_id: str) -> None:
    """后台回读最终文件计算 MD5（不占下载 worker，下一个任务可立即开始）。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("status") != STATUS_FINISHED:
            return
        base = job.get("base_message") or job.get("message") or ""
        files = [f for f in (job.get("files") or []) if isinstance(f, dict) and f.get("done")]
        cred = read_smb_credentials()
        if cred is None:
            job["verify_state"] = "failed"
            job["updated"] = now()
            save_jobs()
            return
        targets = [f for f in files if not f.get("md5_verified")]
        job["verify_state"] = "running"
        job["updated"] = now()
        save_jobs()
    if not targets:
        with JOBS_LOCK:
            j = JOBS.get(job_id)
            if j:
                j["verify_state"] = "done"
                j["updated"] = now()
                save_jobs()
        return

    remote_dir = (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/")
    any_failed = False
    for f in targets:
        f["md5_state"] = "running"
        f["md5_progress"] = 0
        f["md5_error"] = ""
        with JOBS_LOCK:
            j = JOBS.get(job_id)
            if j:
                j["message"] = (base + " · 后台MD5校验中：" + f.get("name", ""))[:500]
                j["updated"] = now()
                save_jobs()
        final_rel = f.get("final_rel") or "/".join([remote_dir] + list(f.get("rel") or [f.get("name", "file")]))
        tmp_rel = final_rel + ".pantmp"
        total_parts = int(f.get("total_parts") or 0)
        part_size = int(f.get("part_size") or PART_SIZE)
        args = [
            str(BIN), "relay", f["path"],
            "-dest-rel", tmp_rel,
            "-final-rel", final_rel,
            "-part-size", str(part_size),
            "-start-part", str(total_parts + 1),
            "-start-offset", "0",
            "-part-retries", "1",
            "-verify-md5=true",
            "-smb-config", str(CRED_FILE),
        ]
        ok = False
        last_tail = ""
        for attempt in range(1, VERIFY_RUN_ATTEMPTS + 1):
            if _is_canceled(job_id):
                return
            proc = subprocess.Popen(
                args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                env=pcs_env(), cwd=str(BASE_DIR), bufsize=1,
            )
            err_tail: deque = deque(maxlen=20)

            def _drain_verr():
                try:
                    for ln in proc.stderr:  # type: ignore[union-attr]
                        err_tail.append(ln.rstrip("\n"))
                except Exception:
                    pass

            threading.Thread(target=_drain_verr, daemon=True).start()
            got = False
            rc = -1
            deadline = time.time() + VERIFY_RUN_TIMEOUT
            last_save = 0.0
            try:
                while True:
                    if time.time() > deadline:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        last_tail = "回读MD5超过 %d 秒超时" % VERIFY_RUN_TIMEOUT
                        break
                    try:
                        r, _, _ = select.select([proc.stdout], [], [], 1.0)
                    except Exception:
                        r = []
                    if not r:
                        if proc.poll() is not None:
                            break
                        continue
                    line = proc.stdout.readline()  # type: ignore[union-attr]
                    if line == "":
                        break
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    et = ev.get("type")
                    if et == "verify":
                        vb = int(ev.get("bytes") or 0)
                        vt = int(ev.get("total") or f.get("size") or 0)
                        pct = int(vb * 100 / vt) if vt > 0 else (100 if ev.get("done") else 0)
                        f["md5_progress"] = pct
                        if time.time() - last_save >= 1.0 or ev.get("done"):
                            last_save = time.time()
                            with JOBS_LOCK:
                                j = JOBS.get(job_id)
                                if j:
                                    j["message"] = (base + " · 后台MD5校验 %s %d%%" % (f.get("name", ""), pct))[:500]
                                    j["updated"] = now()
                                    save_jobs()
                    elif et == "complete":
                        f["md5_local"] = str(ev.get("md5") or "")
                        f["md5_netdisk"] = str(ev.get("md5_netdisk") or f.get("md5") or "")
                        f["md5_match"] = bool(ev.get("md5_match"))
                        f["md5_verified"] = bool(f["md5_local"])
                        f["md5_progress"] = 100
                        got = True
            finally:
                try:
                    rc = proc.wait(timeout=30)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        rc = proc.wait(timeout=10)
                    except Exception:
                        rc = -1
            if got and rc == 0:
                f["md5_state"] = "done"
                ok = True
                break
            tail = " | ".join(x for x in list(err_tail)[-3:] if x)
            last_tail = tail or last_tail or ("relay rc=%s" % rc)
            f["md5_error"] = last_tail[-300:]
            if attempt < VERIFY_RUN_ATTEMPTS:
                time.sleep(5 * attempt)
        if not ok:
            f["md5_state"] = "failed"
            f["md5_progress"] = 0
            any_failed = True

    with JOBS_LOCK:
        j = JOBS.get(job_id)
        if j:
            note = md5_summary_note(files)
            total_size = sum(int(x.get("size") or 0) for x in files)
            j["message"] = ("已落盘目标共享目录（分片中转 %d 个文件，共 %s%s）" % (
                len(files), human_size(total_size), note))[:500]
            j["base_message"] = j["message"]
            j["verify_state"] = "failed" if any_failed else "done"
            j["updated"] = now()
            save_jobs()


def verify_loop() -> None:
    while True:
        job_id = VERIFY_QUEUE.get()
        try:
            run_verify_job(job_id)
        except Exception as exc:
            with JOBS_LOCK:
                j = JOBS.get(job_id)
                if j:
                    j["verify_state"] = "failed"
                    for f in j.get("files") or []:
                        if isinstance(f, dict) and f.get("done") and not f.get("md5_verified") and f.get("md5_state") == "running":
                            f["md5_state"] = "failed"
                            f["md5_error"] = str(exc)[-200:]
                    j["message"] = ("已落盘目标共享目录（后台MD5校验异常: %s）" % str(exc)[-150:])[:500]
                    j["updated"] = now()
                    save_jobs()
        finally:
            with VERIFY_LOCK:
                VERIFY_PENDING.discard(job_id)


def move_job(job_id: str, direction: str) -> bool:
    """在待下载（pending）任务之间上移/下移一条任务。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job or job.get("status") != STATUS_PENDING:
            return False
        items = list(JOBS.items())
        idx = next((i for i, (k, _) in enumerate(items) if k == job_id), -1)
        if idx < 0:
            return False
        step = -1 if direction == "up" else 1
        j = idx + step
        while 0 <= j < len(items) and items[j][1].get("status") != STATUS_PENDING:
            j += step
        if j < 0 or j >= len(items):
            return False
        items[idx], items[j] = items[j], items[idx]
        JOBS.clear()
        JOBS.update(items)
        save_jobs()
        return True


def cleanup_old_jobs(days: int | None = None) -> int:
    """清理 N 天前已结束（finished/failed/canceled）的任务记录；不会删目标共享目录中的文件。"""
    if days is None:
        days = JOBS_RETENTION_DAYS
    try:
        days = int(days)
    except Exception:
        days = JOBS_RETENTION_DAYS
    if days < 0:
        days = 0
    cutoff = datetime.now() - timedelta(days=days)
    removed = 0
    removed_ids: list[str] = []
    removed_magnet: list[tuple[str, str]] = []
    with JOBS_LOCK:
        for jid, j in list(JOBS.items()):
            if j.get("status") not in (STATUS_FINISHED, STATUS_FAILED, STATUS_CANCELED):
                continue
            ts = j.get("updated") or j.get("created") or ""
            try:
                dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            except Exception:
                continue
            if dt < cutoff:
                if j.get("type") == "magnet" and j.get("staging_dir"):
                    removed_magnet.append((jid, str(j.get("staging_dir"))))
                JOBS.pop(jid, None)
                removed_ids.append(jid)
                removed += 1
        if removed:
            save_jobs()
    for jid in removed_ids:
        remove_job_cache(jid)
    for jid, sdir in removed_magnet:
        safe_remove_magnet_dir(jid, sdir)
    return removed


def run_job(job_id: str) -> None:
    def set_job(**patch):
        with JOBS_LOCK:
            job = JOBS[job_id]
            job.update(patch)
            job["updated"] = now()
            save_jobs()

    with JOBS_LOCK:
        job = JOBS[job_id]
        if job["status"] == STATUS_CANCELED:
            return
        verify_md5 = bool(job.get("verify_md5", VERIFY_MD5))

    cred = read_smb_credentials()
    try:
        if cred is None:
            raise RuntimeError("未配置 SMB 落盘凭据（smb-credentials.json 缺失或已禁用）")

        # 0) 直链 / 磁力任务：不经过百度网盘，使用独立处理链路
        if job["type"] == "direct":
            run_direct_job(job_id, job, cred, set_job, verify_md5)
            return
        if job["type"] == "magnet":
            # 磁力任务由 smb-put 边搬运边计算本地 MD5，不需要后台回读校验
            job["verify_md5"] = False
            run_magnet_job(job_id, job, cred, set_job)
            return

        # 1) 分享链接：先转存到网盘内独立目录 /BaiduDownloads/<jobid>
        if job["type"] == "share" and not job.get("transferred"):
            set_job(status=STATUS_TRANSFERRING, message="转存到网盘中转目录…")
            job_dir = WORKDIR_ROOT + "/" + job_id
            run_pcs(["mkdir", WORKDIR_ROOT])
            run_pcs(["mkdir", job_dir])
            run_pcs(["cd", job_dir])
            args = ["transfer", job["url"]]
            if job.get("pwd"):
                args.append(job["pwd"])
            rc, out, err = run_pcs(args)
            if rc != 0 or "成功" not in out:
                raise RuntimeError("转存失败: %s %s" % (out[-300:], err[-300:]))
            time.sleep(5)
            set_job(transferred=True, netdisk_path=job_dir)

        netdisk_path = job.get("netdisk_path")
        if not netdisk_path:
            raise RuntimeError("任务缺少网盘路径")

        # 2) 列出待传文件（递归；大文件小文件一视同仁，不要求用户关心大小）
        include_dir_name = job["type"] != "share"
        targets = collect_targets(netdisk_path, include_dir_name)
        if not targets:
            raise RuntimeError("未找到可下载的文件: %s" % netdisk_path)

        # 合并历史进度（重试/断点续传；含段内 offset）
        old_by_path = {}
        for old in (job.get("files") or []):
            if isinstance(old, dict) and old.get("path"):
                old_by_path[old["path"]] = old
        files = []
        for t in targets:
            prev = old_by_path.get(t["path"]) or {}
            if prev.get("size") == t["size"]:
                t["parts_done"] = int(prev.get("parts_done") or 0)
                t["part_offset"] = 0
                if prev.get("part_size"):
                    t["part_size"] = prev["part_size"]
                if prev.get("total_parts") is not None:
                    t["total_parts"] = prev["total_parts"]
                if prev.get("done"):
                    t["done"] = True
                    if prev.get("final_rel"):
                        t["final_rel"] = prev["final_rel"]
                    for _k in ("md5_local", "md5_netdisk", "md5_match", "md5_verified"):
                        if prev.get(_k) is not None:
                            t[_k] = prev[_k]
                else:
                    t["part_offset"] = max(0, int(prev.get("part_offset") or 0))
                    # 防御：段内偏移不能越过当前段尾
                    ps0 = int(t.get("part_size") or PART_SIZE)
                    pd0 = int(t.get("parts_done") or 0)
                    plen0 = min(ps0, max(0, int(t.get("size") or 0) - pd0 * ps0))
                    if t["part_offset"] >= plen0 and plen0 > 0:
                        t["part_offset"] = 0
                    # 保留上次本地缓存展示状态（实际数据以本机缓存清单为准）
                    for _k in ("cache_state", "cache_part", "cache_part_base", "cache_part_bytes",
                               "cache_part_len", "cache_bytes"):
                        if prev.get(_k) is not None:
                            t[_k] = prev[_k]
            files.append(t)

        # 2.5) 开工前空间预检：目标共享可用空间必须覆盖剩余字节 + 并行任务预留 + 安全余量
        remaining = job_remaining_bytes({"files": files})
        set_job(status=STATUS_RELAYING, files=files, message=job_progress_text(files, "预检目标共享剩余空间…"))
        if remaining > 0:
            other_remaining = 0
            with JOBS_LOCK:
                for oj in JOBS.values():
                    if oj.get("id") == job_id:
                        continue
                    if oj.get("status") in (STATUS_TRANSFERRING, STATUS_DOWNLOADING, STATUS_PUSHING, STATUS_RELAYING):
                        other_remaining += job_remaining_bytes(oj)
            freeinfo = probe_smb_free(netdisk_path)
            if freeinfo is not None:
                free_b = int(freeinfo.get("free") or 0)
                if remaining + other_remaining + PREFLIGHT_MARGIN > free_b:
                    extra = "（含并行任务预留 %s）" % human_size(other_remaining) if other_remaining > 0 else ""
                    raise RuntimeError(
                        "目标共享目录剩余空间不足：本次还需 %s%s，可用 %s（预留 %s 余量）；请清理共享目录后再点“续传重试”" % (
                            human_size(remaining), extra, human_size(free_b), human_size(PREFLIGHT_MARGIN)))

        # 3) 逐文件分片中转
        for idx, f in enumerate(files, 1):
            if f.get("done"):
                continue
            if _is_canceled(job_id):
                raise JobCanceled()
            run_relay_file(job_id, f, files, cred, set_job)
            set_job(message=job_progress_text(files, "%s 已落盘" % f["name"]))

        total_size = sum(int(f.get("size") or 0) for f in files)
        remote_target = "\\\\%s\\%s\\%s" % (
            cred["host"], cred["share"], (cred.get("remote_dir") or "BaiduNetdiskDownloads").strip("/"),
        )
        # 后台 MD5 回读校验：不阻塞队列，落盘+大小校验通过即标 finished，校验线程随后更新 MD5
        pending_md5 = [f for f in files if f.get("done") and not f.get("md5_verified")]
        want_verify = verify_md5 and bool(pending_md5)
        if want_verify:
            for f in pending_md5:
                f["md5_state"] = "pending"
                f["md5_progress"] = 0
            base_msg = "已落盘目标共享目录（分片中转 %d 个文件，共 %s，后台MD5校验中）" % (len(files), human_size(total_size))
            verify_state = "pending"
        else:
            note = md5_summary_note(files)
            base_msg = "已落盘目标共享目录（分片中转 %d 个文件，共 %s%s）" % (len(files), human_size(total_size), note)
            verify_state = "done" if verify_md5 else "disabled"
        set_job(
            status=STATUS_FINISHED,
            message=base_msg,
            remote_target=remote_target,
            base_message=base_msg,
            verify_md5=verify_md5,
            verify_state=verify_state,
            cache_state="cleared",
            cache_bytes=0,
            cache_waiting=False,
        )
        remove_job_cache(job_id)
        if want_verify:
            enqueue_verify(job_id)
    except JobCanceled:
        if job.get("type") == "magnet":
            msg = "已取消（本地暂存与已写入目标共享目录的分片保留，可点“续传重试”接着传）"
        else:
            msg = "已取消（已写入目标共享目录的分片保留，可点“续传重试”接着传）"
        set_job(status=STATUS_CANCELED, message=msg)
    except Exception as exc:
        msg = str(exc)[-500:]
        if job.get("type") == "magnet" and job.get("staging_dir"):
            if "暂存空间不足" not in msg and "本地暂存保留" not in msg:
                msg += "（本地暂存保留，可点“续传重试”）"
            msg = msg[-500:]
        set_job(status=STATUS_FAILED, message=msg)


def worker_loop(worker_id: int = 0) -> None:
    last_cleanup = 0.0
    while True:
        time.sleep(0.8 if worker_id == 0 else 1.0)
        if worker_id == 0 and time.time() - last_cleanup > 3600:
            last_cleanup = time.time()
            try:
                cleanup_old_jobs()
            except Exception:
                pass
        with JOBS_LOCK:
            pending = [j for j in JOBS.values() if j["status"] == STATUS_PENDING]
            if not pending:
                continue
            job = pending[0]
            job["status"] = STATUS_TRANSFERRING if job["type"] == "share" else STATUS_RELAYING
            job["message"] = "开始处理…"
            job["updated"] = now()
            save_jobs()
            job_id = job["id"]
        run_job(job_id)


def login_watch_loop() -> None:
    while True:
        reap_login()
        time.sleep(2)


# ===== HTTP 接口 =====
def parse_share(url: str, pwd: str) -> dict:
    """归一化分享链接，提取提取码。"""
    url = url.strip()
    q = parse_qs(urlparse(url).query)
    if not pwd and q.get("pwd"):
        pwd = q["pwd"][0]
    return {"url": url, "pwd": pwd.strip()}


# ===== 访问口令认证（⑦） =====
def ensure_auth_token() -> str:
    global AUTH_TOKEN
    env = os.environ.get("BAIDU_SHELL_TOKEN", "").strip()
    if env:
        AUTH_TOKEN = env
        return AUTH_TOKEN
    try:
        if AUTH_FILE.exists():
            t = AUTH_FILE.read_text(encoding="utf-8").strip()
            if t:
                AUTH_TOKEN = t
                return AUTH_TOKEN
    except Exception:
        pass
    t = secrets.token_urlsafe(9)
    try:
        AUTH_FILE.write_text(t + "\n", encoding="utf-8")
        os.chmod(AUTH_FILE, 0o600)
    except Exception:
        pass
    AUTH_TOKEN = t
    return t


def auth_cookie_value() -> str:
    return hmac.new(AUTH_TOKEN.encode("utf-8"), b"pant-shell-auth-v1", hashlib.sha256).hexdigest()


LOGIN_PAGE = """<!doctype html>
<!-- Pant Web v5.2.0 (2026-12-25) -->
<html lang="zh-CN"><head><meta charset="utf-8"><title>Pant Web v5.2.0 · 登录</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;font-family:"PingFang SC","Microsoft YaHei",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#1f2329;background:linear-gradient(160deg,#f3f8ff 0%,#eaf3ff 45%,#f7f9fc 100%)}
.login-wrap{width:100%;max-width:400px}
.brand{display:flex;align-items:center;justify-content:center;gap:11px;margin-bottom:18px}
.logo{width:42px;height:42px;border-radius:13px;background:linear-gradient(135deg,#37adff,#0a78ff);display:flex;align-items:center;justify-content:center;box-shadow:0 6px 16px rgba(10,120,255,.28);flex:0 0 42px}
.logo svg{width:25px;height:25px;fill:#fff}
h1{font-size:20px;margin:0;line-height:1.2;letter-spacing:.5px}
.sub{font-size:12px;color:#8b93a3;margin-top:3px}
.card{background:#fff;border:1px solid #e6eef9;border-radius:18px;padding:26px 24px;box-shadow:0 16px 44px rgba(20,70,150,.1)}
.card h2{font-size:15px;margin:0 0 6px}
.card p{font-size:12.5px;color:#8b93a3;line-height:1.65;margin:0 0 14px}
input{width:100%;height:44px;border:1px solid #dce6f2;border-radius:10px;padding:0 14px;font-size:14px;outline:none;margin:0 0 12px;color:#1f2329;background:#fff;font-family:inherit}
input:focus{border-color:#8fc8ff;box-shadow:0 0 0 3px rgba(10,132,255,.08)}
button{width:100%;height:44px;background:#0a84ff;color:#fff;border:0;border-radius:10px;font-size:14px;font-weight:600;cursor:pointer;box-shadow:0 6px 16px rgba(10,132,255,.25);font-family:inherit}
button:hover{background:#0077ed}
#msg{color:#d9484d;font-size:12.5px;min-height:18px;margin-top:10px}
.footer{text-align:center;color:#a3abba;font-size:11.5px;margin-top:16px}
</style></head><body>
<div class="login-wrap">
  <div class="brand">
    <div class="logo"><svg viewBox="0 0 24 24"><path d="M7.2 18.5h10.3a4 4 0 0 0 .8-7.92A6 6 0 0 0 6.5 9.8a4.4 4.4 0 0 0 .7 8.7z"/></svg></div>
    <div><h1>Pant Web</h1><div class="sub">局域网 · 百度网盘下载站</div></div>
  </div>
  <div class="card">
    <h2>访问验证</h2>
    <p>请输入访问口令（见下载主机 <code>~/baidu-pcs/auth_token.txt</code>）。</p>
    <input id="pw" type="password" placeholder="访问口令" autocomplete="current-password" onkeydown="if(event.key==='Enter')login()">
    <button onclick="login()">进入下载站</button>
    <div id="msg"></div>
  </div>
  <div class="footer">Pant Web · 局域网访问验证 · v5.2.0</div>
</div>
<script>
async function login(){
  const pw=document.getElementById('pw').value; const msg=document.getElementById('msg'); msg.textContent='';
  try{
    const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({password:pw})});
    const d=await r.json().catch(()=>({}));
    if(r.ok){location.reload();}else{msg.textContent=d.error||'口令错误';}
  }catch(e){msg.textContent='请求失败：'+e;}
}
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = "PantShell/2.4"

    def log_message(self, fmt, *args):
        pass

    # --- 工具 ---
    def _json(self, obj, code: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _query(self, key: str) -> str | None:
        q = parse_qs(urlparse(self.path).query)
        return q.get(key, [None])[0]

    def _cookie_token(self) -> str:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == AUTH_COOKIE:
                return v
        return ""

    def _is_authed(self) -> bool:
        if not AUTH_TOKEN:
            return True
        hdr = (self.headers.get("X-Auth-Token") or "").strip()
        if hdr and hmac.compare_digest(hdr, AUTH_TOKEN):
            return True
        tok = self._cookie_token()
        return bool(tok) and hmac.compare_digest(tok, auth_cookie_value())

    def _unauth_get(self, path: str):
        if path in ("/", "/index.html"):
            self._login_page()
        else:
            self._json({"error": "未登录：请先输入访问口令", "need_auth": True}, 401)

    def _auth_login(self, body: dict):
        pw = str(body.get("password") or "")
        if not AUTH_TOKEN or hmac.compare_digest(pw, AUTH_TOKEN):
            val = auth_cookie_value()
            raw = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Set-Cookie", "%s=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000" % (AUTH_COOKIE, val))
            self.end_headers()
            self.wfile.write(raw)
            return
        time.sleep(0.5)
        self._json({"error": "口令错误"}, 401)

    def _auth_logout(self):
        raw = json.dumps({"ok": True}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Set-Cookie", "%s=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0" % AUTH_COOKIE)
        self.end_headers()
        self.wfile.write(raw)

    # --- 路由 ---
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/api/health":
            self._health()
            return
        if path == "/api/auth/status":
            self._json({"auth_required": bool(AUTH_TOKEN), "authed": self._is_authed()})
            return
        if not self._is_authed():
            self._unauth_get(path)
            return
        if path == "/api/who":
            self._who()
        elif path == "/api/quota":
            self._run_simple(["quota"])
        elif path == "/api/ls":
            self._run_simple(["ls", self._query("path") or "/"])
        elif path == "/api/files":
            self._files()
        elif path == "/api/login/status":
            self._json(login_status())
        elif path == "/api/login/qr.png":
            self._qr_png()
        elif path == "/api/jobs":
            with JOBS_LOCK:
                self._json([public_job(j) for j in JOBS.values()])
        elif path.startswith("/api/jobs/"):
            job_id = path.rsplit("/", 1)[-1]
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            self._json(public_job(job) if job else {"error": "not found"}, 404 if not job else 200)
        elif path in ("/", "/index.html"):
            self._page()
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        body = self._read_body()
        if path == "/api/auth/login":
            self._auth_login(body)
            return
        if path == "/api/auth/logout":
            self._auth_logout()
            return
        if not self._is_authed():
            self._json({"error": "未登录：请先输入访问口令", "need_auth": True}, 401)
            return
        if path == "/api/login/start":
            self._json(start_login())
        elif path == "/api/login/cancel":
            cancel_login()
            self._json(login_status())
        elif path == "/api/jobs":
            self._create_job(body)
        elif path == "/api/jobs/cleanup":
            days = body.get("days", JOBS_RETENTION_DAYS)
            removed = cleanup_old_jobs(days)
            self._json({"ok": True, "removed": removed, "days": days})
        elif path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = path.split("/")[3]
            ok = False
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and job["status"] in (STATUS_PENDING, STATUS_PAUSED, STATUS_TRANSFERRING, STATUS_DOWNLOADING, STATUS_RELAYING):
                    job["status"] = STATUS_CANCELED
                    job["updated"] = now()
                    save_jobs()
                    ok = True
            self._json({"ok": ok})
        elif path.startswith("/api/jobs/") and path.endswith("/retry"):
            job_id = path.split("/")[3]
            ok = False
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and job["status"] in (STATUS_FAILED, STATUS_CANCELED):
                    job["status"] = STATUS_PENDING
                    if job.get("type") == "magnet":
                        job["message"] = "排队续传中（本地暂存与已写入的分片保留）…"
                    else:
                        job["message"] = "排队续传中（已写入的分片保留）…"
                    job["updated"] = now()
                    save_jobs()
                    ok = True
            self._json({"ok": ok})
        elif path.startswith("/api/jobs/") and path.endswith("/pause"):
            job_id = path.split("/")[3]
            ok = False
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and job["status"] == STATUS_PENDING:
                    job["status"] = STATUS_PAUSED
                    job["message"] = "已暂停（排队中，点“继续排队”恢复）"
                    job["updated"] = now()
                    save_jobs()
                    ok = True
            self._json({"ok": ok})
        elif path.startswith("/api/jobs/") and path.endswith("/resume"):
            job_id = path.split("/")[3]
            ok = False
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and job["status"] == STATUS_PAUSED:
                    job["status"] = STATUS_PENDING
                    job["message"] = "排队中（已恢复）"
                    job["updated"] = now()
                    save_jobs()
                    ok = True
            self._json({"ok": ok})
        elif path.startswith("/api/jobs/") and path.endswith("/move"):
            job_id = path.split("/")[3]
            direction = str(body.get("dir") or "up").lower()
            ok = direction in ("up", "down") and move_job(job_id, direction)
            self._json({"ok": ok})
        elif path.startswith("/api/jobs/") and path.endswith("/verify"):
            job_id = path.split("/")[3]
            ok = False
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if job and job["status"] == STATUS_FINISHED and job.get("verify_md5", VERIFY_MD5):
                    pending = False
                    for f in job.get("files") or []:
                        if isinstance(f, dict) and f.get("done") and not f.get("md5_verified"):
                            f["md5_state"] = "pending"
                            f["md5_progress"] = 0
                            f["md5_error"] = ""
                            pending = True
                    if pending:
                        job["verify_state"] = "pending"
                        job["message"] = (job.get("base_message") or job.get("message") or "")[:450] + " · 重新排队MD5校验"
                        job["updated"] = now()
                        save_jobs()
                        ok = enqueue_verify(job_id)
            self._json({"ok": ok})
        else:
            self._json({"error": "not found"}, 404)

    # --- 接口实现 ---
    def _health(self):
        total, used, free = shutil.disk_usage(str(HOME))[:3]
        self._json({
            "status": "ok",
            "version": SHELL_VERSION,
            "app_version": APP_VERSION,
            "port": PORT,
            "logged_in": who_uid() > 0,
            "part_size": PART_SIZE,
            "verify_md5": VERIFY_MD5,
            "auth_required": bool(AUTH_TOKEN),
            "max_parallel": MAX_PARALLEL,
            "relay_cache_enabled": cache_root_usable(),
            "relay_cache_root": str(CACHE_ROOT),
            "relay_cache_limit_mb": CACHE_LIMIT_MB,
            "relay_cache_reserve_mb": CACHE_RESERVE_MB,
            "relay_cache_free_gb": cache_disk_free_gb(),
            "aria2_available": aria2_available(),
            "aria2_bin": _aria2_bin(),
            "spool_free_gb": round(free / 1024**3, 2),
            "spool_files": len([p for p in SPOOL_DIR.rglob("*") if p.is_file()]) if SPOOL_DIR.exists() else 0,
            "time": now(),
        })

    def _files(self):
        self._json(list_netdisk_entries(self._query("path") or "/"))

    def _who(self):
        rc, out, err = run_pcs(["who", "--json"])
        self._json({"rc": rc, "output": out, "error": err})

    def _run_simple(self, args: list[str]):
        rc, out, err = run_pcs(args)
        self._json({"rc": rc, "output": out, "error": err})

    def _qr_png(self):
        if not QR_PNG.exists():
            self._json({"error": "qr not ready"}, 404)
            return
        data = QR_PNG.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _create_job(self, body: dict):
        job_type = str(body.get("type") or "share").strip().lower()
        if job_type not in ("share", "path", "direct", "magnet"):
            self._json({"error": "type must be share|path|direct|magnet"}, 400)
            return
        if job_type in ("share", "path") and not who_uid() > 0:
            self._json({"error": "尚未登录，请先扫码登录（直链/磁力任务无需百度登录）"}, 400)
            return
        verify_md5 = bool(body.get("verify_md5", VERIFY_MD5)) if job_type != "magnet" else False
        job = {
            "id": uuid.uuid4().hex[:12],
            "type": job_type,
            "url": "",
            "pwd": "",
            "name": "",
            "netdisk_path": "",
            "status": STATUS_PENDING,
            "message": "排队中",
            "files": [],
            "remote_target": "",
            "verify_md5": verify_md5,
            "verify_state": "pending" if verify_md5 else "disabled",
            "cache_state": "none",
            "cache_bytes": 0,
            "cache_limit_bytes": max(0, CACHE_LIMIT_MB) * 1024 * 1024,
            "cache_waiting": False,
            "download_progress": 0,
            "download_bytes": 0,
            "download_total": 0,
            "download_speed": 0,
            "created": now(),
            "updated": now(),
        }
        if job_type == "share":
            if not body.get("url"):
                self._json({"error": "url required"}, 400)
                return
            share = parse_share(body["url"], body.get("pwd", ""))
            job.update({"url": share["url"], "pwd": share["pwd"], "transferred": False})
        elif job_type == "path":
            netdisk_path = body.get("path")
            if not netdisk_path:
                self._json({"error": "path required"}, 400)
                return
            job.update({"netdisk_path": netdisk_path})
        elif job_type == "direct":
            url = str(body.get("url") or "").strip()
            if not url:
                self._json({"error": "url required"}, 400)
                return
            if not is_direct_url(url):
                self._json({"error": "请输入有效的 http/https 直链地址（每行一条）"}, 400)
                return
            job.update({"url": url})
        else:  # magnet
            url = str(body.get("url") or body.get("magnet") or "").strip()
            if not url:
                self._json({"error": "magnet required"}, 400)
                return
            if not is_magnet_link(url):
                self._json({"error": "请输入有效的磁力链接（magnet:?xt=urn:btih:...）"}, 400)
                return
            job.update({"url": url, "downloaded": False, "staging_dir": ""})
        with JOBS_LOCK:
            JOBS[job["id"]] = job
            save_jobs()
        self._json(job, 201)

    def _page(self):
        html = PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))

    def _login_page(self):
        html = LOGIN_PAGE
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))


def public_job(job: dict) -> dict:
    return {k: job.get(k) for k in (
        "id", "type", "url", "pwd", "name", "netdisk_path", "status", "message",
        "files", "remote_target", "verify_md5", "verify_state", "created", "updated",
        "cache_state", "cache_bytes", "cache_limit_bytes", "cache_disk_free_bytes",
        "cache_parts", "cache_waiting", "download_progress", "download_bytes",
        "download_total", "download_speed",
    )}


PAGE = """<!doctype html>
<!-- Pant Web v5.2.0 (2026-12-25) 直链 + 磁力 -->
<html lang="zh-CN"><head><meta charset="utf-8"><title>Pant Web v5.2.0 · 下载站</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{
  --blue:#0a84ff; --blue-deep:#0077ed; --blue-soft:#eaf4ff; --blue-line:#cfe7ff;
  --ink:#1f2329; --sub:#5c6675; --muted:#8b93a3; --line:#eef1f6; --bg:#f5f7fb;
  --yellow:#ffc53d; --yellow-deep:#f5a623; --green:#18a058; --red:#e5484d; --amber:#d98b00;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{font-family:"PingFang SC","Microsoft YaHei",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--ink);font-size:14px;-webkit-font-smoothing:antialiased}
button,input,textarea{font-family:inherit}
button{cursor:pointer}
a{color:inherit}
.app{display:flex;min-height:100vh;align-items:stretch}
.sidebar{width:226px;flex:0 0 226px;background:#fff;border-right:1px solid #edf0f5;padding:18px 12px 22px;display:flex;flex-direction:column}
.brand{display:flex;align-items:center;gap:10px;padding:2px 10px 16px}
.brand-logo{width:34px;height:34px;border-radius:10px;background:linear-gradient(135deg,#37adff,#0a78ff);display:flex;align-items:center;justify-content:center;color:#fff;box-shadow:0 4px 12px rgba(10,120,255,.25);flex:0 0 34px}
.brand-logo svg{width:21px;height:21px;fill:#fff}
.brand-name{font-size:17px;font-weight:700;letter-spacing:.5px;line-height:1.2}
.brand-sub{font-size:11px;color:#9aa2b1;margin-top:3px}
.nav-list{display:flex;flex-direction:column;gap:2px}
.nav-pill{display:flex;align-items:center;gap:10px;padding:11px 12px;border-radius:10px;background:var(--blue-soft);color:#0a7cff;font-weight:600;cursor:pointer;font-size:14px;margin-bottom:8px}
.nav-pill:hover{background:#e1f0ff}
.nav-pill .dots{margin-left:auto;color:#62b4ff;font-weight:700;letter-spacing:1px;font-size:13px}
.nav-ico{width:18px;height:18px;flex:0 0 18px;display:inline-flex;align-items:center;justify-content:center;color:currentColor}
.nav-ico svg{width:18px;height:18px;stroke:currentColor;fill:none;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.nav-ico .bt{font-size:12px;font-weight:700;line-height:1;letter-spacing:-.3px}
.side-title{font-size:11px;color:#a0a8b6;padding:8px 12px 4px;font-weight:600;letter-spacing:.3px}
.nav-item{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:9px;color:#4b5563;cursor:pointer;font-size:14px;text-decoration:none;transition:background .15s,color .15s}
.nav-item:hover{background:#f5f9ff;color:var(--ink)}
.nav-item.active{background:var(--blue-soft);color:#0a7cff;font-weight:600}
.nav-badge{margin-left:auto;min-width:20px;height:18px;padding:0 6px;border-radius:9px;background:#eef4ff;color:#0a7cff;font-size:11px;font-weight:600;display:inline-flex;align-items:center;justify-content:center}
.nav-badge.zero{background:#f3f5f8;color:#98a1b0}
.side-sep{height:1px;background:#f0f2f6;margin:10px 6px}
.sidebar-bottom{margin-top:24px;padding:12px 6px 0;border-top:1px solid #f0f2f6}
.account-box{display:flex;align-items:center;gap:10px;padding:8px;border-radius:10px;cursor:pointer}
.account-box:hover{background:#f6f9ff}
.account-dot{width:9px;height:9px;border-radius:50%;background:#f0a020;flex:0 0 9px;box-shadow:0 0 0 4px rgba(240,160,32,.12)}
.account-dot.ok{background:var(--green);box-shadow:0 0 0 4px rgba(24,160,88,.12)}
.account-name{font-size:13px;font-weight:600;color:var(--ink);line-height:1.3}
.account-name.ok{color:var(--green)}
.account-name.warn{color:#9b6a00}
.account-sub{font-size:11px;color:#9aa2b1;margin-top:2px}
.logout-btn{margin-top:8px;width:100%;background:#f5f7fb;border:0;border-radius:8px;padding:8px 10px;color:#667085;font-size:12px}
.logout-btn:hover{background:#eef2f8;color:#334155}
.main{flex:1;min-width:0;padding:20px 28px 30px}
.topbar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:16px}
.btn-primary{background:var(--blue);color:#fff;border:0;border-radius:999px;padding:9px 20px;font-size:14px;font-weight:600;display:inline-flex;align-items:center;gap:7px;box-shadow:0 4px 12px rgba(10,132,255,.22);transition:background .15s,transform .1s}
.btn-primary:hover{background:var(--blue-deep)}
.btn-primary:active{transform:translateY(1px)}
.btn-primary svg{width:17px;height:17px;stroke:#fff;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.btn-primary.small{padding:7px 15px;font-size:13px;box-shadow:none}
.tool-btn{background:transparent;border:0;color:#3c4655;padding:8px 11px;border-radius:8px;font-size:14px;display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.tool-btn:hover{background:#eef5ff;color:#0a7cff}
.tool-btn:disabled{opacity:.38;cursor:not-allowed;background:transparent}
.tool-btn svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.tool-sep{width:1px;height:18px;background:#e2e7ef;margin:0 3px}
.search-box{position:relative;margin-left:auto;width:270px;max-width:100%}
.search-box svg{position:absolute;left:13px;top:50%;transform:translateY(-50%);width:16px;height:16px;stroke:#98a1b0;fill:none;stroke-width:1.9;stroke-linecap:round}
.search-box input{width:100%;height:38px;border-radius:999px;border:1px solid transparent;background:#edf2f9;padding:0 14px 0 36px;font-size:13px;outline:none;color:var(--ink)}
.search-box input::placeholder{color:#9aa4b4}
.search-box input:focus{background:#fff;border-color:#a5d2ff;box-shadow:0 0 0 3px rgba(10,132,255,.08)}
.content-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:10px;flex-wrap:wrap}
.title-wrap{display:flex;align-items:center;gap:12px;min-width:0;flex-wrap:wrap}
.page-title{font-size:17px;font-weight:700;margin:0;letter-spacing:.2px}
.crumbs{display:flex;align-items:center;gap:2px;flex-wrap:wrap;font-size:13px;color:#8b93a3}
.crumbs a{color:#5f6978;text-decoration:none;padding:2px 5px;border-radius:5px;max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.crumbs a:hover{color:#0a7cff;background:#eef6ff}
.crumbs .sep{color:#c2c8d2;padding:0 1px}
.view-icons{display:flex;align-items:center;gap:6px;color:#9aa4b4}
.view-icons svg{width:17px;height:17px;stroke:currentColor;fill:none;stroke-width:1.7}
.browse-msg{font-size:13px;color:var(--muted);min-height:20px;margin:0 2px 8px}
.browse-msg.good{color:var(--green)}
.browse-msg.err{color:var(--red)}
.file-card{background:#fff;border:1px solid #edf0f5;border-radius:14px;box-shadow:0 3px 16px rgba(25,45,90,.045);overflow:hidden}
table.files{width:100%;border-collapse:collapse;table-layout:fixed}
.files th{font-size:12px;font-weight:500;color:#8b93a3;text-align:left;padding:12px 8px;border-bottom:1px solid #f0f2f6;background:#fff;white-space:nowrap}
.files td{padding:10px 8px;border-bottom:1px solid #f4f6f9;vertical-align:middle;font-size:13.5px}
.files tbody tr:last-child td{border-bottom:0}
.files tbody tr:hover{background:#f6faff}
.files tbody tr.selected{background:#edf7ff}
.files .col-check{width:44px;padding-left:16px;padding-right:2px}
.files .col-size{width:118px;text-align:right;color:#596374;font-size:13px;white-space:nowrap}
.files th.col-size{text-align:right}
.files .col-type{width:112px;color:#7a8494;font-size:13px;white-space:nowrap}
.files .col-time{width:156px;color:#8b93a3;font-size:12.5px;white-space:nowrap}
.files input[type=checkbox]{width:15px;height:15px;accent-color:var(--blue);cursor:pointer;vertical-align:middle}
.file-name-cell{display:flex;align-items:center;gap:10px;min-width:0}
.file-ico{width:28px;height:30px;flex:0 0 28px;display:inline-flex;align-items:center;justify-content:center}
.file-ico svg{width:28px;height:28px;display:block}
.doc-ico{width:26px;height:30px;border-radius:6px;display:inline-flex;align-items:center;justify-content:center;font-size:8px;font-weight:700;letter-spacing:-.3px;border:1px solid;background:#fff}
.doc-ico.image{color:#e07a00;background:#fff4e5;border-color:#ffd9a8}
.doc-ico.video{color:#0a7cff;background:#eef6ff;border-color:#c9e4ff}
.doc-ico.doc{color:#4a67d8;background:#f0f3ff;border-color:#d4dcff}
.doc-ico.audio{color:#9b51e0;background:#f7efff;border-color:#e3cbff}
.doc-ico.torrent{color:#18a058;background:#edfaf2;border-color:#bde8ce}
.doc-ico.other{color:#667085;background:#f5f7fa;border-color:#dfe4ec}
.file-main{min-width:0;display:flex;align-items:center;gap:6px;flex-wrap:nowrap;overflow:hidden}
.file-link{display:inline-block;color:#20242b;text-decoration:none;cursor:pointer;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:100%;min-width:0;flex:0 1 auto;border-radius:4px}
.file-link:hover{color:#0a7cff}
.row-actions{display:none;align-items:center;gap:2px;flex:0 0 auto}
tr:hover .row-actions,tr.selected .row-actions{display:inline-flex}
.act-btn{border:0;background:transparent;color:#667085;width:28px;height:28px;border-radius:7px;display:inline-flex;align-items:center;justify-content:center;padding:0}
.act-btn:hover{background:#e3f1ff;color:#0a7cff}
.act-btn svg{width:16px;height:16px;stroke:currentColor;fill:none;stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round}
.row-actions .act-tip{display:none}
.file-foot{padding:12px 16px;border-top:1px solid #f3f5f9;color:#8b93a3;font-size:12px;display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap}
.empty-cell{text-align:center;padding:38px 12px !important;color:#9aa2b1}
.tasks-card{background:#fff;border:1px solid #edf0f5;border-radius:14px;box-shadow:0 3px 16px rgba(25,45,90,.045);padding:16px 18px 8px;margin-top:18px}
.tasks-head{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px}
.tasks-head h3{font-size:15px;margin:0;font-weight:700}
.tasks-head .sub{font-size:12px;color:var(--muted);margin-left:8px;font-weight:400}
table.jobs{width:100%;border-collapse:collapse;table-layout:fixed}
.jobs th{font-size:12px;font-weight:500;color:#8b93a3;text-align:left;padding:10px 8px;border-bottom:1px solid #f0f2f6;white-space:nowrap}
.jobs td{padding:12px 8px;border-bottom:1px solid #f4f6f9;vertical-align:top;font-size:13px;word-break:break-word}
.jobs tbody tr:last-child td{border-bottom:0}
.jobs .j-src{width:22%}.jobs .j-state{width:120px}.jobs .j-ops{width:170px}
.job-type{font-size:11px;color:#0a7cff;background:#eef6ff;border-radius:4px;padding:1px 5px;margin-right:6px;font-weight:600}
.job-id{font-size:11px;color:#a0a8b6;margin-top:4px}
.job-msg{line-height:1.55;color:#2f3744}
.job-files{font-size:12px;color:#7a8494;line-height:1.55;margin-top:4px}
.job-target{font-size:11px;color:#a0a8b6;margin-top:4px}
.status-pill{display:inline-flex;align-items:center;border-radius:999px;padding:3px 9px;font-size:12px;font-weight:600;background:#f1f4f9;color:#5c6675}
.status-pill.st-pending,.status-pill.st-paused{background:#fff6e5;color:#b97700}
.status-pill.st-transferring,.status-pill.st-relaying,.status-pill.st-downloading{background:#eaf4ff;color:#0a7cff}
.status-pill.st-finished{background:#eaf8f0;color:#168a4d}
.status-pill.st-failed,.status-pill.st-canceled{background:#fff0f0;color:#d9484d}
.cache-tag{display:inline-block;margin-top:5px;font-size:11px;color:#9a6a00;background:#fff5e0;border-radius:5px;padding:2px 5px}
.mini-btn{background:#f1f6ff;color:#156fd6;border:0;border-radius:7px;padding:5px 9px;font-size:12px;margin:0 4px 4px 0;white-space:nowrap}
.mini-btn:hover{background:#e1efff}
.mini-btn.ghost{background:#f5f7fa;color:#667085}
.mini-btn.ghost:hover{background:#e9edf3}
.j-ops{white-space:normal}
.modal-mask{display:none;position:fixed;inset:0;background:rgba(18,28,45,.38);backdrop-filter:blur(2px);z-index:60;align-items:center;justify-content:center;padding:20px}
.modal-mask.show{display:flex}
.modal{background:#fff;border-radius:16px;width:520px;max-width:100%;box-shadow:0 22px 70px rgba(12,30,70,.22)}
.modal.small{width:420px}
.modal-head{display:flex;align-items:center;justify-content:space-between;padding:18px 22px 8px}
.modal-head h3{margin:0;font-size:16px;font-weight:700}
.modal-close{border:0;background:transparent;color:#9aa2b1;font-size:24px;line-height:1;padding:0 4px;border-radius:6px}
.modal-close:hover{background:#f2f5fa;color:#4b5563}
.modal-body{padding:4px 22px 20px}
.field-label{display:block;font-size:12px;color:#697386;font-weight:600;margin:10px 0 6px}
.task-tabs{display:flex;gap:8px;margin:4px 0 2px;flex-wrap:wrap}
.task-tab{border:1px solid #e3eaf4;background:#f7f9fc;color:#536071;border-radius:999px;padding:7px 14px;font-size:13px;font-weight:600}
.task-tab:hover{background:#eef5ff;color:#0a7cff}
.task-tab.active{background:var(--blue-soft);border-color:#b7dcff;color:#0a7cff}
.modal textarea,.modal input[type=text],.modal input[type=password],.modal input:not([type]){width:100%;border:1px solid #dde4ee;border-radius:9px;padding:10px 12px;font-size:13.5px;outline:none;color:var(--ink);background:#fff;margin:0}
.modal textarea{resize:vertical;min-height:76px;line-height:1.55}
.modal input:focus,.modal textarea:focus{border-color:#8fc8ff;box-shadow:0 0 0 3px rgba(10,132,255,.08)}
.check-line{display:flex;align-items:center;gap:7px;font-size:12.5px;color:#4d5766;margin-top:12px;cursor:pointer}
.check-line input{width:15px;height:15px;accent-color:var(--blue);margin:0}
.modal-note{font-size:12px;color:#8b93a3;line-height:1.6;background:#f7faff;border:1px solid #edf3fb;border-radius:8px;padding:8px 10px;margin-top:12px}
.modal-foot{display:flex;align-items:center;justify-content:flex-end;gap:10px;margin-top:16px;flex-wrap:wrap}
.modal-foot .msg{font-size:12px;color:var(--red);margin-right:auto}
.ghost-btn{background:#fff;border:1px solid #d9e1ec;color:#4b5563;border-radius:999px;padding:8px 17px;font-size:13px}
.ghost-btn:hover{background:#f5f8fc;color:#1f2329}
.qr-box{display:flex;justify-content:center;padding:14px 0 4px}
#qr{max-width:220px;border:1px solid #eef1f6;border-radius:10px;margin:0;display:none}
.login-actions{display:flex;gap:8px;align-items:center;margin-top:10px}
.muted{color:var(--muted);font-size:12px;line-height:1.6}
.footer{font-size:11.5px;color:#a3abba;margin-top:20px;padding:0 2px}
@media (max-width:860px){
  .app{display:block}
  .sidebar{width:100%;flex:none;border-right:0;border-bottom:1px solid #edf0f5;padding:12px 14px}
  .brand{padding:0 4px 10px}
  .nav-list{flex-direction:row;flex-wrap:wrap;gap:6px}
  .nav-pill{width:auto;margin:0;padding:8px 11px}
  .side-title,.side-sep{display:none}
  .nav-item{padding:8px 10px;font-size:13px}
  .nav-item .nav-badge{margin-left:2px}
  .sidebar-bottom{margin-top:10px;padding:8px 0 0;border-top:1px solid #f0f2f6;display:flex;align-items:center;gap:10px}
  .account-box{padding:4px 6px;flex:1}
  .logout-btn{margin:0;width:auto;flex:0 0 auto}
  .main{padding:14px 12px 24px}
  .search-box{width:100%;margin-left:0;order:8}
  .topbar{gap:4px}
  .tool-btn{padding:7px 8px;font-size:13px}
  .file-card{overflow-x:visible}
  table.files,.jobs{display:block;width:100%}
  .files thead,.jobs thead{display:none}
  .files tbody,.jobs tbody{display:block}
  .files tr,.jobs tr{display:grid;width:100%}
  .files tr{grid-template-columns:38px minmax(0,1fr) 96px 104px;padding:2px 0;border-bottom:1px solid #f4f6f9}
  .files tr:last-child{border-bottom:0}
  .files td{display:block;border-bottom:0;padding:9px 4px}
  .files .col-check{grid-column:1;grid-row:1}
  .files .name{grid-column:2;grid-row:1;min-width:0}
  .files .col-size{grid-column:3;grid-row:1;text-align:right;padding-right:8px}
  .files .col-time{grid-column:4;grid-row:1;font-size:11px;padding-left:4px}
  .files .col-type{display:none}
  .files tr{grid-template-columns:38px minmax(0,1fr) 100px}
  .files td.col-size{grid-column:3;grid-row:1}
  .files .col-time{display:none}
  .row-actions{display:inline-flex}
  .file-main{gap:4px}
  .jobs tr{display:block;border-bottom:1px solid #f4f6f9;padding:8px 0}
  .jobs td{display:block;border:0;padding:4px 2px}
  .jobs .j-src,.jobs .j-state,.jobs .j-ops{width:auto}
  .tasks-card{padding:14px 12px 6px}
  .jobs .j-state{display:inline-block;margin-right:8px}
}
</style></head><body>
<div class="app">
  <aside class="sidebar">
    <div class="brand">
      <div class="brand-logo"><svg viewBox="0 0 24 24"><path d="M7.2 18.5h10.3a4 4 0 0 0 .8-7.92A6 6 0 0 0 6.5 9.8a4.4 4.4 0 0 0 .7 8.7z"/></svg></div>
      <div><div class="brand-name">Pant Web</div><div class="brand-sub">网盘 / 直链 / 磁力下载站 · v5.2.0</div></div>
    </div>
    <div class="nav-list">
      <div class="nav-pill" onclick="goHome()"><span class="nav-ico"><svg viewBox="0 0 24 24"><path d="M3 7.5A2.5 2.5 0 0 1 5.5 5h4.2l2 2.2h6.8A2.5 2.5 0 0 1 21 9.7v7.8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/></svg></span>我的文件<span class="dots">⋮</span></div>
      <div class="side-title">文件分类</div>
      <div class="nav-item active" data-cat="all" onclick="setCategory('all',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><path d="M4 7a2 2 0 0 1 2-2h4l2 2h6a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2z"/></svg></span>全部文件</div>
      <div class="nav-item" data-cat="image" onclick="setCategory('image',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><rect x="3.5" y="5" width="17" height="14" rx="2"/><circle cx="8.5" cy="9.5" r="1.3"/><path d="M4 16.5l4.2-4 3.2 3 2.7-2.4 5.4 4.4"/></svg></span>图片</div>
      <div class="nav-item" data-cat="doc" onclick="setCategory('doc',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><path d="M7 3.5h7l4 4v12a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1v-15a1 1 0 0 1 1-1z"/><path d="M14 3.5v4h4M8.8 12h6.4M8.8 15.5h5"/></svg></span>文档</div>
      <div class="nav-item" data-cat="video" onclick="setCategory('video',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><rect x="3.5" y="5" width="17" height="14" rx="2"/><path d="M10 9l5 3-5 3z"/></svg></span>视频</div>
      <div class="nav-item" data-cat="torrent" onclick="setCategory('torrent',this)"><span class="nav-ico"><span class="bt">Bt</span></span>种子</div>
      <div class="nav-item" data-cat="audio" onclick="setCategory('audio',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><path d="M9 18V6l10-2v12"/><circle cx="6.5" cy="18" r="2.5"/><circle cx="16.5" cy="16" r="2.5"/></svg></span>音频</div>
      <div class="nav-item" data-cat="other" onclick="setCategory('other',this)"><span class="nav-ico"><svg viewBox="0 0 24 24"><circle cx="6" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="12" cy="12" r="1.3" fill="currentColor" stroke="none"/><circle cx="18" cy="12" r="1.3" fill="currentColor" stroke="none"/></svg></span>其它</div>
      <div class="side-sep"></div>
      <div class="side-title">快捷访问</div>
      <div class="nav-item" onclick="scrollToTasks()"><span class="nav-ico"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0l-4-4m4 4l4-4M5 19h14"/></svg></span>下载任务<span class="nav-badge zero" id="activeBadge">0</span></div>
      <div class="nav-item" onclick="openLogin()"><span class="nav-ico"><svg viewBox="0 0 24 24"><circle cx="12" cy="8" r="3.5"/><path d="M5 20c.6-3.3 3.3-5.3 7-5.3s6.4 2 7 5.3"/></svg></span>扫码登录</div>
    </div>
    <div class="sidebar-bottom">
      <div class="account-box" onclick="openLogin()">
        <span class="account-dot" id="loginDot"></span>
        <div><div class="account-name" id="accountStatus">检查登录状态…</div><div class="account-sub">下载主机 · 百度网盘</div></div>
      </div>
      <button class="logout-btn" onclick="logout()">退出登录</button>
    </div>
  </aside>

  <main class="main">
    <div class="topbar">
      <button class="btn-primary" onclick="openTaskModal()"><svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>新建下载任务</button>
      <span class="tool-sep"></span>
      <button class="tool-btn" onclick="reloadDir()"><svg viewBox="0 0 24 24"><path d="M20 11a8 8 0 1 0 .8 4M20 5v6h-6"/></svg>刷新</button>
      <button class="tool-btn" id="upBtn" onclick="goUp()" disabled><svg viewBox="0 0 24 24"><path d="M6 10l6-6 6 6M12 4v16"/></svg>上一级</button>
      <button class="tool-btn" id="curDirBtn" onclick="downloadCurrentDir()"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0l-4-4m4 4l4-4M5 19h14"/></svg>下载当前目录全部</button>
      <button class="tool-btn" id="selBtn" onclick="downloadSelected()" style="display:none"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0l-4-4m4 4l4-4M5 19h14"/></svg>下载所选</button>
      <div class="search-box"><svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="6.5"/><path d="M16 16l4 4"/></svg><input id="searchInput" placeholder="搜索当前目录文件" oninput="onSearch(this.value)"></div>
    </div>
    <div class="content-head">
      <div class="title-wrap"><h2 class="page-title" id="pageTitle">全部文件</h2><div class="crumbs" id="crumbs"></div></div>
      <div class="view-icons" aria-hidden="true"><svg viewBox="0 0 24 24"><rect x="4" y="4" width="6" height="6" rx="1"/><rect x="14" y="4" width="6" height="6" rx="1"/><rect x="4" y="14" width="6" height="6" rx="1"/><rect x="14" y="14" width="6" height="6" rx="1"/></svg><svg viewBox="0 0 24 24"><path d="M5 7h14M5 12h14M5 17h14"/></svg></div>
    </div>
    <div id="browseMsg" class="browse-msg"></div>
    <div class="file-card">
      <table class="files">
        <thead><tr><th class="col-check"><input type="checkbox" id="selAll" onclick="toggleSelectAll(this.checked)"></th><th>文件名</th><th class="col-size">大小</th><th class="col-type">类型</th><th class="col-time">修改时间</th></tr></thead>
        <tbody id="fileRows"><tr><td colspan="5" class="empty-cell">加载中…</td></tr></tbody>
      </table>
      <div class="file-foot" id="browseSum"></div>
    </div>

    <section class="tasks-card" id="tasksCard">
      <div class="tasks-head"><div><h3>下载任务<span class="sub" id="taskSummary"></span></h3></div><div><button class="tool-btn" onclick="cleanupJobs()" style="font-size:12px">清理 7 天前历史</button></div></div>
      <table class="jobs"><thead><tr><th class="j-src">任务来源</th><th class="j-state">状态</th><th>详情</th><th class="j-ops">操作</th></tr></thead><tbody id="rows"><tr><td colspan="4" class="empty-cell">暂无下载任务</td></tr></tbody></table>
    </section>
    <div class="footer">Pant Web v5.2.0 · 网盘 / 直链 / 磁力下载站 · 文件落盘到目标共享目录 BaiduNetdiskDownloads</div>
  </main>
</div>

<div class="modal-mask" id="taskModal" onclick="if(event.target===this)closeModal('taskModal')">
  <div class="modal">
    <div class="modal-head"><h3>新建下载任务</h3><button class="modal-close" onclick="closeModal('taskModal')" aria-label="关闭">×</button></div>
    <div class="modal-body">
      <div class="task-tabs" id="taskTabs">
        <button type="button" class="task-tab active" data-type="baidu" onclick="setTaskTab('baidu')">百度网盘</button>
        <button type="button" class="task-tab" data-type="direct" onclick="setTaskTab('direct')">直链下载</button>
        <button type="button" class="task-tab" data-type="magnet" onclick="setTaskTab('magnet')">磁力下载</button>
      </div>
      <label class="field-label" id="urlLabel" for="url">分享链接 / 网盘路径</label>
      <textarea id="url" rows="3" placeholder="粘贴百度网盘分享链接，或输入网盘路径，如 /BaiduDownloads/xxx"></textarea>
      <div id="pwdWrap">
        <label class="field-label" for="pwd">提取码（可选）</label>
        <input id="pwd" placeholder="提取码">
      </div>
      <label class="check-line" id="verifyWrap"><input type="checkbox" id="verifyMd5" checked> 完成后后台回读 MD5 校验（不阻塞下一个任务）</label>
      <div class="modal-note" id="modalNote">任务会逐文件分片中转落盘到目标共享目录；支持断点续传，SMB 离线时暂存本机缓存。</div>
      <div class="modal-foot"><span id="msg" class="msg"></span><button class="ghost-btn" onclick="closeModal('taskModal')">取消</button><button class="btn-primary small" onclick="addJob()">添加到下载队列</button></div>
    </div>
  </div>
</div>

<div class="modal-mask" id="loginModal" onclick="if(event.target===this)closeModal('loginModal')">
  <div class="modal small">
    <div class="modal-head"><h3>百度网盘账号登录</h3><button class="modal-close" onclick="closeModal('loginModal')" aria-label="关闭">×</button></div>
    <div class="modal-body">
      <div class="muted">使用百度网盘 App 扫码登录；登录后即可浏览网盘文件并创建下载任务。</div>
      <div class="login-actions"><button class="btn-primary small" onclick="startLogin()">生成扫码二维码</button><button class="ghost-btn" onclick="cancelLogin()">取消</button><span class="muted" id="loginMsg"></span></div>
      <div class="qr-box"><img id="qr" src="/api/login/qr.png" alt="二维码"></div>
    </div>
  </div>
</div>

<script>
var state={path:'/',parent:null,entries:[],filter:'all',query:'',selected:new Set(),visible:[]};
var CAT_NAMES={all:'全部文件',image:'图片',doc:'文档',video:'视频',torrent:'种子',audio:'音频',other:'其它'};
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function pad2(n){return (n<10?'0':'')+n;}
function fmtTime(t){ if(!t) return '-'; var d=new Date(t*1000); return d.getFullYear()+'-'+pad2(d.getMonth()+1)+'-'+pad2(d.getDate())+' '+pad2(d.getHours())+':'+pad2(d.getMinutes()); }
function fmt(n){ if(n===undefined||n===null)return ''; var u=['B','KB','MB','GB','TB'],i=0; n=Number(n); while(n>=1024&&i<u.length-1){n/=1024;i++;} return (i===0?n:n.toFixed(2))+' '+u[i]; }
function msgClass(ok){var el=document.getElementById('browseMsg'); el.className='browse-msg'+(ok===true?' good':(ok===false?' err':''));}
function setBrowseMsg(text,cls){ var el=document.getElementById('browseMsg'); el.textContent=text||''; el.className='browse-msg'+(cls==='good'?' good':(cls==='err'?' err':'')); }
function extOf(name){ var n=String(name||''); var i=n.lastIndexOf('.'); return i>0?n.slice(i+1).toLowerCase():''; }
function fileCat(name){
  var e=extOf(name);
  if(['jpg','jpeg','png','gif','webp','bmp','svg','heic','avif'].includes(e)) return 'image';
  if(['doc','docx','xls','xlsx','ppt','pptx','pdf','txt','md','rtf','csv'].includes(e)) return 'doc';
  if(['mp4','mkv','avi','mov','wmv','flv','ts','m2ts','rmvb','webm','m4v'].includes(e)) return 'video';
  if(['mp3','flac','wav','aac','m4a','ogg','ape','wma'].includes(e)) return 'audio';
  if(['torrent'].includes(e)) return 'torrent';
  return 'other';
}
function typeLabel(e){
  if(e.is_dir) return '文件夹';
  var cat=fileCat(e.name), ex=extOf(e.name).toUpperCase();
  var suffix={image:'图片',doc:'文档',video:'视频',audio:'音频',torrent:'种子',other:''}[cat];
  return (ex||'文件')+(suffix?' '+suffix:'');
}
function iconFor(e){
  if(e.is_dir) return '<span class="file-ico"><svg viewBox="0 0 32 32"><path fill="#ffd666" d="M3 8.5A2.5 2.5 0 0 1 5.5 6h7.2l2.4 2.7h11.4A2.5 2.5 0 0 1 29 11.2v12.3a2.5 2.5 0 0 1-2.5 2.5h-21A2.5 2.5 0 0 1 3 23.5z"/><path fill="#ffc53d" d="M3 11h26v12.5a2.5 2.5 0 0 1-2.5 2.5h-21A2.5 2.5 0 0 1 3 23.5z"/><path fill="none" stroke="#f2a71b" stroke-width="1.2" d="M6 11h20"/></svg></span>';
  var cat=fileCat(e.name), ex=(extOf(e.name)||'FILE').toUpperCase().slice(0,4);
  return '<span class="file-ico"><span class="doc-ico '+cat+'">'+esc(ex)+'</span></span>';
}
function crumbHtml(p){
  var parts=String(p||'/').split('/').filter(Boolean);
  var html='<a href="javascript:void(0)" data-path="/" onclick="browse(this.dataset.path)">网盘根目录</a>';
  var acc='';
  parts.forEach(function(seg){
    acc+='/'+seg;
    html+='<span class="sep">/</span><a href="javascript:void(0)" data-path="'+esc(acc)+'" onclick="browse(this.dataset.path)">'+esc(seg)+'</a>';
  });
  return html;
}
function updatePageTitle(){
  var cat=state.filter||'all';
  document.getElementById('pageTitle').textContent=CAT_NAMES[cat]||'全部文件';
  var active=document.querySelector('.nav-item[data-cat="'+cat+'"]');
  document.querySelectorAll('.nav-item[data-cat]').forEach(function(el){el.classList.toggle('active',el===active);});
}
function setCategory(cat,el){
  state.filter=cat||'all'; state.selected.clear(); updatePageTitle(); renderFiles();
}
async function browse(path){
  state.path=path||'/'; state.filter='all'; state.query=''; state.selected.clear();
  var si=document.getElementById('searchInput'); if(si) si.value='';
  updatePageTitle();
  await loadDir();
}
async function reloadDir(){
  if(!state.path) state.path='/';
  await loadDir();
  setBrowseMsg('目录已刷新',(true));
}
async function loadDir(){
  document.getElementById('fileRows').innerHTML='<tr><td colspan="5" class="empty-cell">加载中…</td></tr>';
  document.getElementById('browseSum').textContent='';
  var data;
  try{
    var r=await fetch('/api/files?path='+encodeURIComponent(state.path));
    data=await r.json();
  }catch(e){
    document.getElementById('fileRows').innerHTML='<tr><td colspan="5" class="empty-cell" style="color:#d9484d">请求失败：'+esc(e)+'</td></tr>';
    return;
  }
  if(!data.ok){
    document.getElementById('fileRows').innerHTML='<tr><td colspan="5" class="empty-cell" style="color:#d9484d">'+esc(data.error||'读取目录失败')+'</td></tr>';
    setBrowseMsg(data.need_login?'登录已失效：请点击左下角「扫码登录」重新登录后刷新。':'',data.need_login?'err':'err');
    return;
  }
  state.path=data.path; state.parent=data.parent; state.entries=data.entries||[];
  document.getElementById('crumbs').innerHTML=crumbHtml(state.path);
  document.getElementById('upBtn').disabled=(state.parent===null);
  renderFiles();
}
function renderFiles(){
  updatePageTitle();
  var q=(state.query||'').trim().toLowerCase();
  var list=(state.entries||[]).filter(function(e){
    if(state.filter!=='all'){ if(e.is_dir) return false; if(fileCat(e.name)!==state.filter) return false; }
    if(q && String(e.name||'').toLowerCase().indexOf(q)<0) return false;
    return true;
  });
  state.visible=list;
  var tb=document.getElementById('fileRows');
  if(!state.entries.length){ tb.innerHTML='<tr><td colspan="5" class="empty-cell">此目录为空</td></tr>'; document.getElementById('browseSum').textContent=''; updateSelectionUI(); return; }
  if(!list.length){ tb.innerHTML='<tr><td colspan="5" class="empty-cell">没有符合条件的文件</td></tr>'; document.getElementById('browseSum').textContent=''; updateSelectionUI(); return; }
  var dirs=0,files=0,total=0,html='';
  list.forEach(function(e){
    if(e.is_dir){ dirs++; } else { files++; total+=Number(e.size||0); }
    var ePath=esc(e.path), eName=esc(e.name), sel=state.selected.has(e.path);
    var nameHtml=e.is_dir
      ? '<a class="file-link" href="javascript:void(0)" data-path="'+ePath+'" onclick="browse(this.dataset.path)" title="'+eName+'">'+eName+'</a>'
      : '<span class="file-link" style="cursor:default" title="'+eName+'">'+eName+'</span>';
    var actHtml=e.is_dir
      ? '<button class="act-btn" data-path="'+ePath+'" data-name="'+eName+'" data-dir="1" onclick="downloadPath(this)" title="下载整个目录"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0l-4-4m4 4l4-4M5 19h14"/></svg></button>'
      : '<button class="act-btn" data-path="'+ePath+'" data-name="'+eName+'" onclick="downloadPath(this)" title="下载到目标共享目录"><svg viewBox="0 0 24 24"><path d="M12 4v11m0 0l-4-4m4 4l4-4M5 19h14"/></svg></button>';
    if(e.is_dir) actHtml='<button class="act-btn" data-path="'+ePath+'" onclick="browse(this.dataset.path)" title="打开"><svg viewBox="0 0 24 24"><path d="M3 7.5A2.5 2.5 0 0 1 5.5 5h4.2l2 2.2h6.8A2.5 2.5 0 0 1 21 9.7v7.8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z"/></svg></button>'+actHtml;
    html+='<tr class="'+(sel?'selected':'')+'">'
      +'<td class="col-check"><input type="checkbox" '+(sel?'checked ':'')+'data-path="'+ePath+'" onclick="toggleSelect(this)" aria-label="选择"></td>'
      +'<td class="name"><div class="file-name-cell">'+iconFor(e)+'<div class="file-main">'+nameHtml+'<span class="row-actions">'+actHtml+'</span></div></div></td>'
      +'<td class="col-size">'+(e.is_dir?'-':esc(fmt(e.size)))+'</td>'
      +'<td class="col-type">'+esc(typeLabel(e))+'</td>'
      +'<td class="col-time">'+esc(fmtTime(e.mtime))+'</td></tr>';
  });
  tb.innerHTML=html;
  document.getElementById('browseSum').textContent='共 '+dirs+' 个文件夹、'+files+' 个文件'+(files?'，合计 '+fmt(total):'')+' · 下载后落盘到目标共享目录 BaiduNetdiskDownloads';
  updateSelectionUI();
}
function onSearch(v){ state.query=v||''; state.selected.clear(); renderFiles(); }
function toggleSelect(el){ var p=el.dataset.path; if(el.checked) state.selected.add(p); else state.selected.delete(p); var tr=el.closest('tr'); if(tr) tr.classList.toggle('selected',el.checked); updateSelectionUI(); }
function toggleSelectAll(checked){
  if(checked) state.visible.forEach(function(e){state.selected.add(e.path);}); else state.selected.clear();
  document.querySelectorAll('#fileRows input[type=checkbox]').forEach(function(cb){cb.checked=checked; var tr=cb.closest('tr'); if(tr) tr.classList.toggle('selected',checked);});
  updateSelectionUI();
}
function updateSelectionUI(){
  var btn=document.getElementById('selBtn'); if(!btn) return;
  if(state.selected.size>0){ btn.style.display='inline-flex'; btn.textContent='下载所选（'+state.selected.size+'）'; } else { btn.style.display='none'; }
  var all=document.getElementById('selAll'); var visible=state.visible||[];
  if(all){ all.checked=visible.length>0 && visible.every(function(e){return state.selected.has(e.path);}); all.indeterminate=state.selected.size>0 && !all.checked; }
}
function goHome(){ browse('/'); }
function goUp(){ if(state.parent!==null) browse(state.parent); }
var taskTab='baidu';
var TASK_TAB_CFG={
  baidu:{label:'分享链接 / 网盘路径',placeholder:'粘贴百度网盘分享链接，或输入网盘路径，如 /BaiduDownloads/xxx',pwd:true,verify:true,note:'任务会逐文件分片中转落盘到目标共享目录；支持断点续传，SMB 离线时暂存本机缓存。'},
  direct:{label:'直链地址（每行一条，支持 HTTP / HTTPS）',placeholder:'https://example.com/file.zip',pwd:false,verify:true,note:'直链由下载主机直接分片中转写入目标共享目录，不经过百度网盘、无需登录；可一次粘贴多条，每行一条，依次排队下载。'},
  magnet:{label:'磁力链接（每行一条）',placeholder:'magnet:?xt=urn:btih:...',pwd:false,verify:false,note:'磁力任务先由下载主机的 aria2 下载到本机暂存（自动选择可用空间更大的目录），完成后搬到目标共享目录的「磁力下载」目录；本机暂存空间不足会停止并保留进度。'}
};
function setTaskTab(tab){
  if(!TASK_TAB_CFG[tab]) tab='baidu';
  taskTab=tab;
  var cfg=TASK_TAB_CFG[tab];
  document.querySelectorAll('.task-tab').forEach(function(b){b.classList.toggle('active',b.dataset.type===tab);});
  document.getElementById('urlLabel').textContent=cfg.label;
  document.getElementById('url').placeholder=cfg.placeholder;
  document.getElementById('pwdWrap').style.display=cfg.pwd?'block':'none';
  document.getElementById('verifyWrap').style.display=cfg.verify?'flex':'none';
  document.getElementById('modalNote').textContent=cfg.note;
}
function openTaskModal(){ document.getElementById('msg').textContent=''; setTaskTab(taskTab); document.getElementById('taskModal').classList.add('show'); setTimeout(function(){var u=document.getElementById('url'); if(u) u.focus();},30); }
function openLogin(){ document.getElementById('loginModal').classList.add('show'); refreshLogin(); }
function closeModal(id){ document.getElementById(id).classList.remove('show'); }
function scrollToTasks(){ var el=document.getElementById('tasksCard'); if(el) el.scrollIntoView({behavior:'smooth',block:'start'}); }
async function submitPath(p,nm,isDir,btn,quiet){
  var old=btn?btn.innerHTML:''; if(btn){btn.disabled=true; if(btn.classList.contains('btn-primary')) btn.textContent='提交中…';}
  try{
    var r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:'path',path:p})});
    var d=await r.json();
    if(!r.ok){ setBrowseMsg('提交失败：'+(d.error||('HTTP '+r.status)),false); return false; }
    setBrowseMsg('已加入下载队列：'+(isDir?'[目录] ':'')+nm+'（任务 '+d.id+'）',true);
    refresh();
    return true;
  }catch(e){ setBrowseMsg('提交失败：'+e,false); return false; }
  finally{ if(btn){ btn.disabled=false; if(btn.classList.contains('btn-primary')) btn.innerHTML=old; } }
}
function downloadPath(el){
  var p=el.dataset.path, nm=el.dataset.name||p, isDir=el.dataset.dir==='1';
  if(isDir && !confirm('确定把整个目录「'+nm+'」加入下载队列吗？\\n目录内所有文件会按顺序下载并落盘目标共享目录。')) return;
  submitPath(p,nm,isDir,el);
}
function downloadCurrentDir(){
  if(state.parent===null){ setBrowseMsg('请先进入具体目录，再点「下载当前目录全部」。',false); return; }
  var nm=state.path.split('/').filter(Boolean).pop()||state.path;
  if(!confirm('确定把整个目录「'+nm+'」加入下载队列吗？\\n目录内所有文件会按顺序下载并落盘目标共享目录。')) return;
  submitPath(state.path,nm,true,document.getElementById('curDirBtn'));
}
async function downloadSelected(){
  var items=(state.entries||[]).filter(function(e){return state.selected.has(e.path);});
  if(!items.length) return;
  if(!confirm('确定把选中的 '+items.length+' 项加入下载队列吗？')) return;
  var ok=0;
  for(var i=0;i<items.length;i++){
    var e=items[i];
    try{
      var r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({type:'path',path:e.path})});
      if(r.ok) ok++;
    }catch(err){}
  }
  state.selected.clear(); renderFiles();
  setBrowseMsg('已提交 '+ok+'/'+items.length+' 项到下载队列', ok===items.length?true:false);
  refresh();
}
async function refreshLogin(){
  try{
    const r=await fetch('/api/login/status'); const s=await r.json();
    var st=document.getElementById('accountStatus'), dot=document.getElementById('loginDot'), lm=document.getElementById('loginMsg'), qr=document.getElementById('qr');
    if(st){ st.textContent=s.logged_in?'已登录':'未登录 · 点此扫码'; st.className='account-name'+(s.logged_in?' ok':' warn'); }
    if(dot) dot.className='account-dot'+(s.logged_in?' ok':'');
    if(lm) lm.textContent=s.logged_in?'已登录':(s.message||'');
    if(qr){ if(s.qr_ready){ qr.style.display='block'; qr.src='/api/login/qr.png?t='+Date.now(); } else { qr.style.display='none'; } }
  }catch(e){}
}
async function startLogin(){ await fetch('/api/login/start',{method:'POST'}); refreshLogin(); }
async function cancelLogin(){ await fetch('/api/login/cancel',{method:'POST'}); refreshLogin(); }
async function refresh(){
  var r; try{ r=await fetch('/api/jobs'); }catch(e){ return; }
  var jobs; try{ jobs=await r.json(); }catch(e){ return; }
  if(!Array.isArray(jobs)) return;
  var activeStatuses=['pending','paused','transferring','downloading','relaying','pushing'];
  var activeCount=jobs.filter(function(j){return activeStatuses.includes(j.status);}).length;
  var badge=document.getElementById('activeBadge'); if(badge){ badge.textContent=String(activeCount); badge.className='nav-badge'+(activeCount?'':' zero'); }
  var ts=document.getElementById('taskSummary'); if(ts) ts.textContent='共 '+jobs.length+' 个任务，'+activeCount+' 个进行中';
  const tb=document.getElementById('rows');
  const pendingIds=jobs.filter(j=>j.status==='pending').map(j=>j.id);
  const ST={pending:'排队中',paused:'已暂停',transferring:'转存中',downloading:'下载中',relaying:'下载中',pushing:'推送中',staged:'待拉取',finished:'已完成',failed:'失败',canceled:'已取消'};
  if(!jobs.length){ tb.innerHTML='<tr><td colspan="4" class="empty-cell">暂无下载任务，点击上方“新建下载任务”开始。</td></tr>'; return; }
  var TYPE_NAMES={share:'分享链接',path:'网盘路径',direct:'直链下载',magnet:'磁力下载'};
  var html='';
  jobs.slice().reverse().forEach(j=>{
    let files=(j.files||[]).map(f=>{
      if(!f)return '';
      let s=(f.name||'')+' ('+fmt(f.size)+')';
      if(f.total_parts && !f.done){ s+=' '+(f.parts_done||0)+'/'+f.total_parts+'段'; var po=Number(f.part_offset||0), ps=Number(f.part_size||0); if(po>0&&ps>0){ s+='（段内'+Math.min(100,Math.round(po*100/ps))+'%）'; } }
      if(f.upload_size && !f.done && f.upload_bytes!=null){ var up=Math.min(100,Math.round(Number(f.upload_bytes)*100/Number(f.upload_size))); s+=' · 落盘 '+up+'%'; }
      if(f.done){ s+=' ✓'; }
      if(f.md5_verified){ s+=' · '+(f.md5_source==='local'?'本地MD5 ':'回读MD5 ')+String(f.md5_local||'')+(f.md5_netdisk?(f.md5_match?'（与网盘一致）':'（与网盘不一致）'):''); }
      else if(f.md5_state==='running'){ s+=' · MD5校验中'+(f.md5_progress!=null?(' '+f.md5_progress+'%'):''); }
      else if(f.md5_state==='pending'){ s+=' · 待MD5校验'; }
      else if(f.md5_state==='failed'){ s+=' · MD5校验失败'; }
      return s;
    }).join('; ');
    let act='';
    if(j.status==='failed'||j.status==='canceled'){
      act='<button class="mini-btn" data-id="'+j.id+'" onclick="retryJob(this.dataset.id)">续传重试</button>';
    } else if(j.status==='pending'){
      var pidx=pendingIds.indexOf(j.id), pcnt=pendingIds.length;
      if(pidx>0){ act+='<button class="mini-btn ghost" data-id="'+j.id+'" onclick="moveJob(this.dataset.id,\\'up\\')">↑ 上移</button>'; }
      if(pidx<pcnt-1){ act+='<button class="mini-btn ghost" data-id="'+j.id+'" onclick="moveJob(this.dataset.id,\\'down\\')">↓ 下移</button>'; }
      act+='<button class="mini-btn" data-id="'+j.id+'" onclick="pauseJob(this.dataset.id)">暂停</button>';
      act+='<button class="mini-btn ghost" data-id="'+j.id+'" onclick="cancelJob(this.dataset.id)">取消</button>';
    } else if(j.status==='paused'){
      act='<button class="mini-btn" data-id="'+j.id+'" onclick="resumeJob(this.dataset.id)">继续排队</button><button class="mini-btn ghost" data-id="'+j.id+'" onclick="cancelJob(this.dataset.id)">取消</button>';
    } else if(['transferring','downloading','relaying'].includes(j.status)){
      act='<button class="mini-btn ghost" data-id="'+j.id+'" onclick="cancelJob(this.dataset.id)">取消</button>';
    } else if(j.status==='finished'){
      var needVerify=(j.files||[]).some(f=>f && f.done && !f.md5_verified);
      if(j.verify_state==='failed' && needVerify){ act='<button class="mini-btn" data-id="'+j.id+'" onclick="verifyJob(this.dataset.id)">重新校验MD5</button>'; }
    }
    var cacheHtml=['caching','waiting','flushing'].includes(j.cache_state)?'<div class="cache-tag">本地缓存 '+fmt(j.cache_bytes||0)+' / '+fmt(j.cache_limit_bytes||0)+(j.cache_waiting?' · 等SMB':'')+'</div>':'';
    var stCls='st-'+String(j.status||'');
    var srcText=j.type==='share'?j.url:(j.type==='path'?j.netdisk_path:((j.name?j.name+' · ':'')+(j.url||'')));
    html+='<tr><td class="j-src"><span class="job-type">'+(TYPE_NAMES[j.type]||esc(j.type||'任务'))+'</span>'+esc(srcText)+'<div class="job-id">#'+esc(j.id)+'</div></td>'
      +'<td class="j-state"><span class="status-pill '+stCls+'">'+esc(ST[j.status]||j.status)+'</span>'+cacheHtml+'</td>'
      +'<td><div class="job-msg">'+esc(j.message||'')+'</div>'+(files?'<div class="job-files">'+esc(files)+'</div>':'')+(j.remote_target?'<div class="job-target">'+esc(j.remote_target)+'</div>':'')+'</td>'
      +'<td class="j-ops">'+(act||'<span class="muted">—</span>')+'</td></tr>';
  });
  tb.innerHTML=html;
}
async function addJob(){
  const raw=document.getElementById('url').value.trim(); if(!raw){ document.getElementById('msg').textContent='请输入链接或路径'; return; }
  const pwd=document.getElementById('pwd').value.trim();
  const vmd5=document.getElementById('verifyMd5').checked;
  let items;
  if(taskTab==='baidu'){
    const type=raw.startsWith('/')?'path':'share';
    items=[type==='path'?{type,path:raw,verify_md5:vmd5}:{type,url:raw,pwd,verify_md5:vmd5}];
  }else{
    const lines=raw.split(/\\r?\\n/).map(s=>s.trim()).filter(Boolean);
    if(!lines.length){ document.getElementById('msg').textContent='请输入有效的链接'; return; }
    items=lines.map(function(line){ return taskTab==='direct'?{type:'direct',url:line,verify_md5:vmd5}:{type:'magnet',url:line}; });
  }
  const msgEl=document.getElementById('msg'); let okCount=0, errs=[], lastId='';
  for(const body of items){
    try{
      const r=await fetch('/api/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
      const d=await r.json().catch(()=>({}));
      if(!r.ok){ errs.push(d.error||('HTTP '+r.status)); continue; }
      okCount++; lastId=d.id||'';
    }catch(e){ errs.push(String(e)); }
  }
  if(!okCount){ msgEl.textContent=errs[0]||'提交失败'; return; }
  document.getElementById('url').value='';document.getElementById('pwd').value='';msgEl.textContent='';
  closeModal('taskModal');
  setBrowseMsg('已加入下载队列 '+okCount+' 个任务'+(lastId?'（最近 #'+lastId+'）':'')+(errs.length?'，失败 '+errs.length+' 个：'+errs[0]:''), errs.length?'err':'good');
  refresh();
  scrollToTasks();
}
async function retryJob(id){ await fetch('/api/jobs/'+id+'/retry',{method:'POST'}); refresh(); }
async function cancelJob(id){ if(!confirm('确定取消该任务？已写入目标共享目录的分片 / 本地暂存会保留，可续传重试。')) return; await fetch('/api/jobs/'+id+'/cancel',{method:'POST'}); refresh(); }
async function moveJob(id,dir){ await fetch('/api/jobs/'+id+'/move',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dir:dir})}); refresh(); }
async function pauseJob(id){ await fetch('/api/jobs/'+id+'/pause',{method:'POST'}); refresh(); }
async function resumeJob(id){ await fetch('/api/jobs/'+id+'/resume',{method:'POST'}); refresh(); }
async function verifyJob(id){ await fetch('/api/jobs/'+id+'/verify',{method:'POST'}); refresh(); }
async function cleanupJobs(){
  if(!confirm('清理 7 天前已完成/失败/取消的任务记录？（不会删除目标共享目录中已下载的文件）')) return;
  const r=await fetch('/api/jobs/cleanup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({days:7})});
  const d=await r.json().catch(()=>({}));
  if(!r.ok || !d.ok){ alert('清理失败'); return; }
  refresh();
}
async function logout(){ await fetch('/api/auth/logout',{method:'POST'}); location.reload(); }
document.addEventListener('keydown',function(e){ if(e.key==='Escape'){ closeModal('taskModal'); closeModal('loginModal'); } });
browse('/'); refreshLogin(); refresh(); setInterval(refreshLogin,3000); setInterval(refresh,2000);
</script></body></html>"""


def recover_jobs() -> list[str]:
    """服务重启后把中断的任务重新排队（分片中转会自动从首个未完成段续传）；返回需恢复后台MD5校验的任务 id。"""
    changed = False
    verify_resume: list[str] = []
    with JOBS_LOCK:
        for j in JOBS.values():
            if j.get("status") in (STATUS_TRANSFERRING, STATUS_DOWNLOADING, STATUS_PUSHING, STATUS_RELAYING):
                j["status"] = STATUS_PENDING
                j["message"] = "服务重启，自动续传…"
                j["updated"] = now()
                changed = True
            elif j.get("status") == STATUS_FINISHED and j.get("verify_state") in ("pending", "running"):
                j["verify_state"] = "pending"
                for f in j.get("files") or []:
                    if isinstance(f, dict) and f.get("done") and not f.get("md5_verified"):
                        if f.get("md5_state") == "running":
                            f["md5_state"] = "pending"
                verify_resume.append(j["id"])
                changed = True
        if changed:
            save_jobs()
    return verify_resume


def kill_stale_relay() -> None:
    """清理上次异常退出可能遗留的 pant relay 子进程，避免与新进程同时写同一文件。"""
    try:
        subprocess.run(["pkill", "-f", "%s relay" % str(BIN)], timeout=5)
    except Exception:
        pass
    try:
        subprocess.run(["pkill", "-f", "%s smb-put" % str(BIN)], timeout=5)
    except Exception:
        pass


def main():
    ensure_auth_token()
    load_jobs()
    kill_stale_relay()
    verify_resume = recover_jobs()
    cleanup_orphan_cache()
    cleanup_orphan_magnet_staging()
    for wid in range(MAX_PARALLEL):
        threading.Thread(target=worker_loop, args=(wid,), daemon=True).start()
    threading.Thread(target=login_watch_loop, daemon=True).start()
    threading.Thread(target=verify_loop, daemon=True).start()
    for jid in verify_resume:
        enqueue_verify(jid)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("pant shell listening on %s:%d (auth=%s parallel=%d cache=%s root=%s)" % (
        HOST, PORT, bool(AUTH_TOKEN), MAX_PARALLEL, cache_root_usable(), CACHE_ROOT))
    server.serve_forever()


if __name__ == "__main__":
    main()