[English](README.en.md) | 简体中文

# Pant Web Downloader

项目主页：[https://pant-web-downloader.chuantu.de/](https://pant-web-downloader.chuantu.de/)

自托管的局域网百度网盘下载站：用轻量 Web 界面管理百度网盘文件与下载队列，由低功耗 Linux / Termux 主机分片拉取，并直接通过 SMB2 写入目标 Windows 共享目录。

> 本项目与百度官方无关，仅供个人在可信局域网内备份、下载自己有权访问的文件。请遵守百度网盘服务条款及当地法律，不要用于传播侵权内容。请勿将本服务直接暴露到公网。

## 特性

- **分片中转直写**：`pant relay` 按 16 MiB 分段 Range 拉取网盘文件，逐块按偏移写入 SMB2 共享上的 `.pantmp`，全部完成后校验大小并原子重命名；本机不落大临时文件。
- **段内断点续传**：失败、取消或服务重启后，从已写字节 / 下一段继续，不重复下载已完成分片。
- **下载队列**：支持分享链接（自动转存到网盘中转目录）、网盘路径、HTTP/HTTPS 直链和磁力链接四种来源；支持排队、暂停、继续、上移 / 下移、取消、续传重试。
- **直链下载**：支持一次提交多条 HTTP/HTTPS 直链，自动探测文件名与大小，复用 `pant relay` 分片直写、断点续传和空间预检；服务器不支持 Range 时自动退化为单段下载。
- **磁力下载**：由本机 `aria2c`（JSON-RPC）下载到本地暂存目录，完成后通过 `pant smb-put` 按清单断点搬运到目标共享并计算本地 MD5；暂存空间不足会提前停止并保留进度。
- **异步 MD5**：下载完成后在后台回读远端文件计算 MD5，不阻塞队列中的下一个任务。
- **SMB 离线缓存回退**：目标主机 SMB 暂时不可用时，自动把后续数据缓存到本机可用空间（例如 `/cache`）；SMB 恢复后按偏移回写并清理缓存，缓存满时等待恢复而不是丢进度。
- **空间预检**：开工前通过 SMB `Statfs` 检查目标共享剩余空间，避免传到一半才失败（已处理 `go-smb2` 分配单元换算）。
- **扫码登录封装**：通过 `pant login -qr` 生成二维码，在 Web 界面中直接展示并轮询状态。
- **访问口令保护**：默认监听 `0.0.0.0` 但要求访问口令；口令可通过环境变量注入或首次启动自动生成，Cookie 使用 HMAC 签名。
- **单文件 Web UI**：页面、样式和脚本全部内嵌在 `server.py`，无前端构建步骤、无外部 CDN；桌面端仿网盘文件列表布局，移动端自适应。

## 架构

```mermaid
flowchart LR
    subgraph LAN["可信局域网 / 私有网络"]
        B["浏览器<br/>文件列表 · 任务队列 · 扫码登录"]
        W["目标 SMB 共享<br/>(Windows / NAS)"]
    end

    subgraph HOST["低功耗 Linux / Termux 主机"]
        S["server.py<br/>访问口令 · 队列 · 进度 · 缓存管理"]
        P["pant relay<br/>Range 拉取 · 分片写入 · 断点续传"]
        A["aria2c（可选）<br/>磁力下载本地暂存"]
        U["pant smb-put<br/>暂存文件断点搬运"]
        C[("可选本地缓存<br/>SMB 离线时回退")]
        S -->|"子进程 + JSON 事件"| P
        S -->|"JSON-RPC"| A
        S -->|"子进程 + 清单"| U
        P -.->|"SMB 离线"| C
    end

    B -->|"HTTP :8097"| S
    P -->|"SMB2 直写 .pantmp"| W
    U -->|"SMB2 写入暂存文件"| W
    C -.->|"SMB 恢复后回写"| W
    P -->|"HTTPS"| BD["百度网盘 / HTTP 直链"]
```

一个下载任务的生命周期：

1. Web 外壳创建任务并写入 `jobs.json`。
2. 若来源是分享链接，先调用 `pant transfer` 转存到网盘中转目录（默认 `/BaiduDownloads`）。
3. 递归列出目标文件，预检目标共享剩余空间。
4. 逐文件调用 `pant relay`：分段下载并直接写入 `BaiduNetdiskDownloads/.../<file>.pantmp`；每完成一段更新进度。直链任务同样复用此流程。
5. 文件写完后重命名为最终文件名，后台线程回读计算 MD5；随后处理下一个文件。
6. 磁力任务先由 `aria2c` 下载到本机暂存目录，完成后按清单调用 `pant smb-put` 断点搬运到目标共享，并计算本地 MD5。
7. 全部文件完成后清理本机缓存目录（失败 / 取消的任务保留缓存，便于续传重试）。

## 仓库结构

| 路径 | 说明 |
| --- | --- |
| [`server.py`](server.py) | Python 标准库实现的 Web 外壳：HTTP 服务、鉴权、任务队列、分片中转调度、缓存回退、内嵌前端页面 |
| [`start-baidu.sh`](start-baidu.sh) | 幂等启动脚本（Termux / Linux） |
| [`config/smb-credentials.example.json`](config/smb-credentials.example.json) | SMB 凭据与远端目录配置模板 |
| [`pant/`](pant/) | 随仓库分发的 `pan-tools` 源码副本（Apache-2.0），新增 `relay`、`smb-put` 子命令 |
| [`SECURITY.md`](SECURITY.md) | 安全策略与部署加固清单 |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本记录 |
| [`NOTICE`](NOTICE) | 上游归属与修改说明 |

## 环境要求

- 下载主机：Linux 或 Termux（armv7 / arm64 / x86_64 均可），建议至少 256 MB 可用内存；需要 Python 3.10+。
- 编译 `pant`：Go 1.25+，纯 Go 依赖，`CGO_ENABLED=0` 即可交叉编译。
- 目标端：支持 SMB2/3 的共享目录，并对配置的账号授予读写权限。
- 磁力下载：需要本机安装 `aria2c`（Termux 为 `pkg install aria2`，Linux 使用发行版包管理器安装），并预留足够的本机暂存空间。
- 首次登录需要一个已安装百度网盘 App 的手机扫码。

## 快速开始

### 1. 获取代码并编译 `pant`

```bash
git clone https://github.com/luwei571/pant-web-downloader.git
cd pant-web-downloader

mkdir -p bin
cd pant
CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../bin/pant .
cd ..
```

> 不要直接使用上游 `pan-tools` 的预编译二进制或一键安装脚本：本项目依赖仓库内 `pant/` 新增的 `relay`、`smb-put` 子命令（以及 `-probe-free`、`-cache-dir` 等参数）。

### 2. 安装到运行目录

默认运行目录为 `~/baidu-pcs`（可用环境变量 `PANT_WEB_DIR` 覆盖）：

```bash
APP_DIR="$HOME/baidu-pcs"
mkdir -p "$APP_DIR/bin" "$APP_DIR/config"
cp server.py start-baidu.sh "$APP_DIR/"
cp config/smb-credentials.example.json "$APP_DIR/smb-credentials.json"
cp bin/pant "$APP_DIR/bin/pant"
chmod +x "$APP_DIR/start-baidu.sh" "$APP_DIR/bin/pant"
chmod 600 "$APP_DIR/smb-credentials.json"
```

### 3. 配置 SMB 目标

编辑 `~/baidu-pcs/smb-credentials.json`，把示例值替换为实际目标：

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

| 字段 | 说明 |
| --- | --- |
| `host` | 目标主机的 IP 或主机名 |
| `share` | SMB 共享名 |
| `user` / `password` / `domain` | SMB 凭据；工作组环境 `domain` 可填 `WORKGROUP` 或留空，本地账号也可尝试 `host` 作为域 |
| `remote_dir` | 共享内的落盘子目录，默认 `BaiduNetdiskDownloads` |
| `enabled` | 设为 `false` 可临时禁用落盘 |

> `smb-credentials.json` 已被 `.gitignore` 忽略，**不要提交真实凭据**。建议把共享权限限制为专用账号的读写目录。

### 4. 启动服务

```bash
~/baidu-pcs/start-baidu.sh
```

启动脚本会在后台拉起 `server.py`，写入 PID 文件并等待健康检查通过。查看状态：

```bash
curl -s http://127.0.0.1:8097/api/health
```

浏览器访问 `http://<下载主机IP>:8097/`：

1. 输入访问口令。首次启动未设置 `BAIDU_SHELL_TOKEN` 时，口令会自动生成到 `~/baidu-pcs/auth_token.txt`（权限 0600）。
2. 点击左下角“扫码登录”，生成二维码并用百度网盘 App 扫码。
3. 在文件列表中浏览目录，可直接下载单个文件、勾选批量下载或下载当前目录；也可以在“新建下载任务”中选择“百度网盘 / 直链下载 / 磁力下载”创建任务。

## 配置项

除 `PANT_WEB_DIR`（启动脚本使用）外，其余环境变量由 `server.py` 读取：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BAIDU_HOST` | `0.0.0.0` | 监听地址；仅本机反代时建议改为 `127.0.0.1` |
| `BAIDU_PORT` | `8097` | 监听端口 |
| `BAIDU_SHELL_TOKEN` | 空（自动生成） | 访问口令；设置后不会读取 `auth_token.txt` |
| `BAIDU_WORKDIR_ROOT` | `/BaiduDownloads` | 分享链接转存使用的网盘中转目录 |
| `BAIDU_SPOOL_DIR` | `$HOME/pant-web/spool` | 兼容旧版暂存流程的本地目录 |
| `BAIDU_RELAY_PART_SIZE` | `16777216`（16 MiB） | 分片大小（字节） |
| `BAIDU_RELAY_IDLE_TIMEOUT` | `1500` | 单任务无进度超时（秒） |
| `BAIDU_RELAY_VERIFY_MD5` | `1` | 是否启用后台 MD5 校验（`0` 关闭） |
| `BAIDU_VERIFY_TIMEOUT` | `7200` | 单个文件 MD5 回读超时（秒） |
| `BAIDU_PREFLIGHT_MARGIN_MB` | `256` | 目标共享空间预检预留余量（MiB） |
| `BAIDU_RELAY_CACHE` | `1` | 是否启用 SMB 离线本地缓存（`0` 禁用） |
| `BAIDU_RELAY_CACHE_DIR` | `/cache/termux/pant-cache` | 本地缓存根目录；按任务 ID / 文件哈希分子目录 |
| `BAIDU_RELAY_CACHE_LIMIT_MB` | `512` | 缓存上限（MiB） |
| `BAIDU_RELAY_CACHE_RESERVE_MB` | `200` | 缓存分区最小预留空间（MiB） |
| `BAIDU_MAX_PARALLEL` | `1` | 并行 worker 数量（1–4）；受百度账号 / IP 限速影响，默认串行更稳 |
| `BAIDU_JOBS_RETENTION_DAYS` | `7` | 清理历史任务记录的默认天数 |
| `PANT_MAGNET_DIR` | 空（自动选择） | 磁力下载本地暂存根目录；留空时依次尝试 `/cache/termux/pant-magnet`、`<应用目录>/tmp/magnet`、`$HOME/pant-magnet` 中可用空间最大的目录 |
| `PANT_MAGNET_IDLE_TIMEOUT` | `1800` | 磁力任务无进度超时（秒） |
| `PANT_MAGNET_RESERVE_MB` | `64` | 磁力暂存分区保留的最小可用空间（MiB） |

## HTTP API 概览

除 `/api/health`、`/api/auth/*` 外，其余接口都需要有效的访问 Cookie 或 `X-Auth-Token` 请求头。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/health` | 版本、登录状态、分片大小、缓存、aria2 可用性与空间信息（无需认证） |
| `POST /api/auth/login` | 提交 `{ "password": "..." }`，成功后下发 `pant_auth` Cookie |
| `POST /api/auth/logout` | 退出访问验证 |
| `GET /api/files?path=/` | 列出网盘目录 |
| `GET /api/jobs` | 列出任务（含进度、文件级信息、缓存状态） |
| `GET /api/jobs/<id>` | 查询单个任务 |
| `POST /api/jobs` | 新建任务：`{ "type": "share", "url": "...", "pwd": "...", "verify_md5": true }`、`{ "type": "path", "path": "/xxx" }`、`{ "type": "direct", "url": "https://..." }`（多条直链按行提交）或 `{ "type": "magnet", "url": "magnet:?xt=..." }` |
| `POST /api/jobs/<id>/cancel` | 取消排队 / 进行中的任务（已写分片保留） |
| `POST /api/jobs/<id>/retry` | 失败或已取消的任务续传重试 |
| `POST /api/jobs/<id>/pause` | 暂停排队中的任务 |
| `POST /api/jobs/<id>/resume` | 恢复已暂停任务 |
| `POST /api/jobs/<id>/move` | 调整待下载顺序：`{ "dir": "up" }` 或 `{ "dir": "down" }` |
| `POST /api/jobs/<id>/verify` | 重新触发 MD5 校验（仅已完成且仍有未校验文件时有效） |
| `POST /api/jobs/cleanup` | 清理 N 天前的已结束任务记录：`{ "days": 7 }`；不删除已下载文件 |
| `POST /api/login/start` / `cancel` | 开始 / 取消扫码登录会话 |
| `GET /api/login/status` / `qr.png` | 查询登录状态 / 获取当前二维码 |

## 安全与隐私

- **只在可信网络使用**。默认监听 `0.0.0.0`，即使有访问口令也不要把端口直接映射到公网。如需远程访问，请放在 VPN / WireGuard / Tailscale 后面，或使用带 TLS 与额外访问控制的反向代理，并设置 `BAIDU_HOST=127.0.0.1`。
- **访问口令**：`BAIDU_SHELL_TOKEN` 或 `auth_token.txt` 是进入下载站的唯一口令，请勿截图分享或提交到 Git；怀疑泄露时立即更换并重启。
- **百度登录态**：扫码后，`config/` 下会保存 `pant` 的登录 Cookie 与二维码等敏感状态。`config/`、`smb-credentials.json`、`jobs.json`、`log/` 均已被 `.gitignore` 忽略，请勿手动提交或打包分享。
- **SMB 凭据**：`smb-credentials.json` 含明文密码，建议 `chmod 600`，使用专用低权限账号，并仅为目标共享目录授予读写权限。
- **输入边界**：`server.py` 只透传白名单内的 `pant` 子命令，不暴露 `run`、`update`、`config`、`login`、`logout`、`su`、`env`、`tool`、`offlinedl` 等命令；但 Web 外壳本身没有多用户隔离，请只给可信设备使用。
- **合规使用**：请仅下载你有权访问与备份的内容，遵守百度网盘服务条款与当地法律法规。

更多细节见 [`SECURITY.md`](SECURITY.md)。

## 排查

| 现象 | 排查方向 |
| --- | --- |
| 启动后 `/api/health` 不通 | 查看 `~/baidu-pcs/log/server.log`；确认 `bin/pant` 可执行且架构匹配 |
| 页面提示未登录 / 无法列出文件 | 点击“扫码登录”，检查 `config/qrcode.png` 是否生成；查看 `log/login.log` |
| 提示 SMB 落盘凭据缺失 | 确认 `~/baidu-pcs/smb-credentials.json` 存在、`enabled` 为 `true` 且字段完整 |
| 目标共享空间不足 | 检查 `remote_dir` 所在磁盘剩余空间与 `BAIDU_PREFLIGHT_MARGIN_MB` 预留值 |
| SMB 断线 | 任务会自动重试；启用缓存时暂存本机并在恢复后回写，页面会显示缓存状态 |
| 下载很慢或失败 | 可能是百度账号或出口 IP 限速；保持 `BAIDU_MAX_PARALLEL=1`，稍后重试，避免频繁重建任务 |
| 磁力任务提示未安装 aria2c | 在下载主机安装 aria2（Termux：`pkg install aria2`），确认 `aria2c` 在 `PATH` 中后重试 |
| 磁力任务提示暂存空间不足 | 释放本机空间，或通过 `PANT_MAGNET_DIR` 指定容量更大的暂存目录 |
| 页面仍是旧样式 | 强制刷新浏览器缓存（`Ctrl+F5`） |

## 版本

当前版本：`v5.2.0`。变更记录见 [`CHANGELOG.md`](CHANGELOG.md)。

## 致谢与许可

本项目以 [Apache License 2.0](LICENSE) 发布。

- Web 外壳、启动脚本、前端页面与文档为原创部分。
- `pant/` 目录为 [pan-tools](https://github.com/qwerprog/pan-tools) 的修改副本，同样采用 Apache-2.0；其上游源自 [iikira/BaiduPCS-Go](https://github.com/iikira/BaiduPCS-Go) 与 [qjfoidnh/BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go)。详见 [`NOTICE`](NOTICE) 与 [`pant/NOTICE`](pant/NOTICE)。

本项目与百度公司无关联；百度网盘为其权利人商标。