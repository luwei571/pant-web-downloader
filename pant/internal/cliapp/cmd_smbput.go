package cliapp

import (
	"github.com/qjfoidnh/BaiduPCS-Go/internal/pcscommand"
	"github.com/urfave/cli"
)

func smbPutCommands(app *cli.App) []cli.Command {
	return []cli.Command{
		{
			Name:      "smb-put",
			Usage:     "把本地文件批量搬运到 SMB 共享（按清单顺序，支持断点续传与 MD5）",
			UsageText: app.Name + " smb-put -manifest <清单.json> -smb-config <凭据json>",
			Category:  "百度网盘",
			Description: `
	面向磁力下载等需要先在本机暂存的场景：按清单顺序把本地文件写入 SMB 共享的
	<final>.pantmp（已有字节自动续传），完成后截断到精确大小、刷盘、重命名为最终文件，
	并在上传过程中计算本地 MD5。

	每完成一个文件向 stdout 输出一行 JSON 事件：
	  {"type":"file_start","index":0,"name":"...","size":...,"dest":"...","final":"..."}
	  {"type":"file_resume","index":0,"name":"...","size":...,"resume_from":...}
	  {"type":"progress","index":0,"name":"...","bytes":...,"size":...}
	  {"type":"file_done","index":0,"name":"...","size":...,"final":"...","md5":"..."}
	  {"type":"all_done","files":n}
`,
			Before: reloadFn,
			Action: func(c *cli.Context) error {
				return pcscommand.RunSMBPut(pcscommand.SMBPutOptions{
					ManifestPath: c.String("manifest"),
					SMBConfig:    c.String("smb-config"),
				})
			},
			Flags: []cli.Flag{
				cli.StringFlag{
					Name:  "manifest",
					Usage: "清单 JSON 文件（{\"files\":[{\"src\":...,\"dest_rel\":...,\"final_rel\":...}]}）",
				},
				cli.StringFlag{
					Name:  "smb-config",
					Usage: "SMB 凭据 JSON 文件（host/share/user/password/domain）",
				},
			},
		},
	}
}
