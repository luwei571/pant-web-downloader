package cliapp

import (
	"github.com/qjfoidnh/BaiduPCS-Go/internal/pcscommand"
	"github.com/urfave/cli"
)

func relayCommands(app *cli.App) []cli.Command {
	return []cli.Command{
		{
			Name:      "relay",
			Usage:     "分片中转：按偏移从网盘下载并直接写入 SMB 共享文件（断点续传）",
			UsageText: app.Name + " relay <网盘文件路径> -dest-rel <共享内相对路径> -smb-config <凭据json>",
			Category:  "百度网盘",
			Description: `
	面向本机存储很小的设备：把网盘文件切成若干段，逐段 Range 下载并直接按偏移写入
	SMB2 共享上的 <final>.pantmp 文件，本机不落临时文件；全部写完后校验大小并重命名为最终文件，
	然后回读整个最终文件计算 MD5（默认开启，-verify-md5=false 可关闭）。

	每完成一段 / 每写入一块向 stdout 输出一行 JSON 事件：
	  {"type":"meta","size":...,"md5":"...","total_parts":...}
	  {"type":"progress","part":k,"part_offset":bytes,"part_len":len,"done":false}
	  {"type":"reconnect","attempt":n,"wait_sec":s}
	  {"type":"reconnected","attempt":n}
	  {"type":"part","part":k,"total_parts":n,"bytes":...,"done":true}
	  {"type":"verify","bytes":...,"total":...,"done":true}
	  {"type":"cache","active":true,"phase":"caching|waiting|flushing|cleared","cached_bytes":...,"limit_bytes":...}
	  {"type":"cache_flush","part":k,"flushed":...,"total":...,"done":false}
	  {"type":"heartbeat","waiting_smb":true,"cache_bytes":...}
	  {"type":"complete","size":...,"final":"...","md5":"<回读MD5>","md5_netdisk":"...","md5_match":false}
	  {"type":"free","free":...,"total":...}   // 仅 -probe-free

	断点续传：中途失败后用 -start-part <下一段> -start-offset <该段已写字节> 重新执行即可，
	已写入的字节不会重下；SMB 断线时进程内会自动重连并重试当前块。
	SMB 持续不可用且指定 -cache-dir 时，后续数据自动缓存到本机（/cache 等）并受
	-cache-limit-bytes / -cache-reserve-bytes 约束；SMB 恢复后自动按偏移回写并清理缓存。
`,
			Before: reloadFn,
			Action: func(c *cli.Context) error {
				if c.NArg() < 1 {
					cli.ShowCommandHelp(c, c.Command.Name)
					return nil
				}
				return pcscommand.RunRelay(pcscommand.RelayOptions{
					NetdiskPath:       c.Args().First(),
					DestRel:           c.String("dest-rel"),
					FinalRel:          c.String("final-rel"),
					PartSize:          c.Int64("part-size"),
					StartPart:         c.Int("start-part"),
					StartOffset:       c.Int64("start-offset"),
					SMBConfig:         c.String("smb-config"),
					PartRetries:       c.Int("part-retries"),
					VerifyMD5:         c.Bool("verify-md5"),
					ProbeFree:         c.Bool("probe-free"),
					CacheDir:          c.String("cache-dir"),
					CacheLimitBytes:   c.Int64("cache-limit-bytes"),
					CacheReserveBytes: c.Int64("cache-reserve-bytes"),
				})
			},
			Flags: []cli.Flag{
				cli.StringFlag{
					Name:  "dest-rel",
					Usage: "SMB 共享内的临时文件相对路径，如 BaiduNetdiskDownloads/a.mkv.pantmp",
				},
				cli.StringFlag{
					Name:  "final-rel",
					Usage: "完成后重命名的最终相对路径，如 BaiduNetdiskDownloads/a.mkv（留空则不重命名）",
				},
				cli.Int64Flag{
					Name:  "part-size",
					Value: 16 * 1024 * 1024,
					Usage: "每段字节数（默认 16MiB）",
				},
				cli.IntFlag{
					Name:  "start-part",
					Value: 1,
					Usage: "起始段号（1 起），断点续传时传首个未完成段",
				},
				cli.Int64Flag{
					Name:  "start-offset",
					Value: 0,
					Usage: "起始段内已写字节数（0 到该段长度），与 -start-part 配合实现段内续传",
				},
				cli.IntFlag{
					Name:  "part-retries",
					Value: 3,
					Usage: "单段下载失败后的重试次数",
				},
				cli.StringFlag{
					Name:  "smb-config",
					Usage: "SMB 凭据 JSON 文件（host/share/user/password/domain）",
				},
				cli.BoolTFlag{
					Name:  "verify-md5",
					Usage: "完成后经 SMB 回读整个最终文件计算 MD5 并输出（默认开启；-verify-md5=false 关闭）",
				},
				cli.BoolFlag{
					Name:  "probe-free",
					Usage: "仅连接 SMB 查询共享剩余空间并输出 free 事件后退出（不下载）",
				},
				cli.StringFlag{
					Name:  "cache-dir",
					Usage: "SMB 离线时本地缓存目录（如 /cache/pant-cache/<job>/<file>；留空禁用）",
				},
				cli.Int64Flag{
					Name:  "cache-limit-bytes",
					Value: 512 * 1024 * 1024,
					Usage: "本地缓存总字节上限（默认 512MiB）",
				},
				cli.Int64Flag{
					Name:  "cache-reserve-bytes",
					Value: 200 * 1024 * 1024,
					Usage: "缓存所在分区必须保留的空闲字节（默认 200MiB）",
				},
			},
		},
	}
}
