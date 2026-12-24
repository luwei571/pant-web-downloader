# pant (vendored pan-tools source)

This directory contains the Apache-2.0 licensed `pan-tools` source with the `relay` extension used by Pant Web Downloader.

- Upstream project: <https://github.com/qwerprog/pan-tools>
- Upstream attribution: see [`NOTICE`](NOTICE) and [`LICENSE`](LICENSE); derived from [iikira/BaiduPCS-Go](https://github.com/iikira/BaiduPCS-Go) and [qjfoidnh/BaiduPCS-Go](https://github.com/qjfoidnh/BaiduPCS-Go).
- Local additions:
  - `internal/cliapp/cmd_relay.go`
  - `internal/pcscommand/relay.go`
  - `internal/pcscommand/relay_diskfree_unix.go`
  - `internal/pcscommand/relay_diskfree_windows.go`
  - `relay` command registration in `internal/cliapp/app.go`
  - `github.com/hirochachacha/go-smb2` dependency in `go.mod` / `go.sum`

## Build

Requires Go 1.25+.

```bash
CGO_ENABLED=0 go build -trimpath -ldflags "-s -w" -o ../bin/pant .
```

Cross-compile example for 32-bit ARM Linux / Termux:

```bash
CGO_ENABLED=0 GOOS=linux GOARCH=arm GOARM=7 go build -trimpath -ldflags "-s -w" -o ../bin/pant .
```

> Upstream release binaries do not include the `relay` command. Build from this source when using Pant Web Downloader.