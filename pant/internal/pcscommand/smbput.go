package pcscommand

import (
	"crypto/md5"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// SMBPutFile 描述一个待搬运到 SMB 的本地文件
type SMBPutFile struct {
	Src      string `json:"src"`
	DestRel  string `json:"dest_rel"`
	FinalRel string `json:"final_rel"`
}

// SMBPutManifest smb-put 清单文件
type SMBPutManifest struct {
	Files []SMBPutFile `json:"files"`
}

// SMBPutOptions smb-put 子命令参数
type SMBPutOptions struct {
	ManifestPath string
	SMBConfig    string
}

// RunSMBPut 把本地已下载完成的文件（磁力下载暂存等）顺序搬运到 SMB 共享。
// 每个文件按已有 .pantmp 字节续传，写完后截断到精确大小、刷盘、重命名为最终文件并输出事件。
func RunSMBPut(opt SMBPutOptions) error {
	manifestPath := strings.TrimSpace(opt.ManifestPath)
	if manifestPath == "" {
		return errors.New("缺少 -manifest")
	}
	if strings.TrimSpace(opt.SMBConfig) == "" {
		return errors.New("缺少 -smb-config")
	}
	raw, err := os.ReadFile(manifestPath)
	if err != nil {
		return fmt.Errorf("读取清单失败: %w", err)
	}
	var manifest SMBPutManifest
	if err := json.Unmarshal(raw, &manifest); err != nil {
		return fmt.Errorf("解析清单失败: %w", err)
	}
	if len(manifest.Files) == 0 {
		return errors.New("清单中没有待上传文件")
	}

	rawCfg, err := os.ReadFile(opt.SMBConfig)
	if err != nil {
		return fmt.Errorf("读取 SMB 凭据失败: %w", err)
	}
	var sc RelaySMBConfig
	if err := json.Unmarshal(rawCfg, &sc); err != nil {
		return fmt.Errorf("解析 SMB 凭据失败: %w", err)
	}
	if sc.Enabled != nil && !*sc.Enabled {
		return errors.New("SMB 凭据配置为禁用 (enabled=false)")
	}
	if sc.Host == "" || sc.Share == "" || sc.User == "" {
		return errors.New("SMB 凭据缺少 host/share/user")
	}

	smb := &relaySMB{
		host: sc.Host, share: sc.Share, user: sc.User, password: sc.Password, domain: sc.Domain,
		destRel: toSMBRel(manifest.Files[0].DestRel),
	}
	defer smb.cleanup()

	for i, f := range manifest.Files {
		if err := smbPutOne(smb, i, f); err != nil {
			return fmt.Errorf("第 %d 个文件(%s)上传失败: %w", i+1, f.Src, err)
		}
	}
	relayEmit(map[string]interface{}{"type": "all_done", "files": len(manifest.Files)})
	return nil
}

func smbPutOne(smb *relaySMB, index int, f SMBPutFile) error {
	src := strings.TrimSpace(f.Src)
	destRel := toSMBRel(f.DestRel)
	finalRel := toSMBRel(f.FinalRel)
	if src == "" {
		return errors.New("缺少本地文件路径 src")
	}
	if destRel == "" || finalRel == "" {
		return errors.New("缺少 dest_rel / final_rel")
	}
	st, err := os.Stat(src)
	if err != nil {
		return fmt.Errorf("读取本地文件失败: %w", err)
	}
	if st.IsDir() {
		return errors.New("src 是目录，smb-put 仅支持文件")
	}
	size := st.Size()
	name := filepath.Base(src)

	relayEmit(map[string]interface{}{
		"type": "file_start", "index": index, "name": name, "size": size,
		"dest": destRel, "final": finalRel,
	})

	// 首次连接；后续文件复用已有连接，断线由 openDest/WriteAt 自动重连
	if smb.sh == nil {
		if err := smb.connectOnly(); err != nil {
			return err
		}
	}

	// 上次可能已重命名完成但外壳尚未收到事件：如果最终文件已存在且大小一致，直接完成
	if fst, ferr := smb.sh.Stat(finalRel); ferr == nil && !fst.IsDir() && fst.Size() == size {
		if _, derr := smb.sh.Stat(destRel); derr != nil {
			md5Local, herr := smbPutLocalMD5(src, size)
			if herr != nil {
				return herr
			}
			relayEmit(map[string]interface{}{
				"type": "file_done", "index": index, "name": name, "size": size,
				"final": finalRel, "md5": md5Local, "already_done": true,
			})
			return nil
		}
	}

	smb.destRel = destRel
	if err := smb.openDest(); err != nil {
		return err
	}

	var startAt int64
	if dst, serr := smb.sh.Stat(destRel); serr == nil && !dst.IsDir() {
		if dst.Size() > size {
			if terr := smb.f.Truncate(0); terr != nil {
				return fmt.Errorf("截断远端临时文件失败: %w", terr)
			}
			startAt = 0
		} else {
			startAt = dst.Size()
		}
	}
	relayEmit(map[string]interface{}{
		"type": "file_resume", "index": index, "name": name, "size": size, "resume_from": startAt,
	})

	lf, err := os.Open(src)
	if err != nil {
		return fmt.Errorf("打开本地文件失败: %w", err)
	}
	defer func() { _ = lf.Close() }()

	h := md5.New()
	if startAt > 0 {
		n, cerr := io.CopyN(h, lf, startAt)
		if cerr != nil || n != startAt {
			return fmt.Errorf("读取本地文件前缀失败（期望 %d，实际 %d）: %v", startAt, n, cerr)
		}
	}

	buf := make([]byte, 1024*1024)
	pos := startAt
	lastEmit := time.Time{}
	for {
		n, rerr := lf.Read(buf)
		if n > 0 {
			if werr := smb.WriteAt(buf[:n], pos); werr != nil {
				return fmt.Errorf("写入远端失败 (offset=%d): %w", pos, werr)
			}
			_, _ = h.Write(buf[:n])
			pos += int64(n)
			if time.Since(lastEmit) >= time.Second || pos == size {
				lastEmit = time.Now()
				relayEmit(map[string]interface{}{
					"type": "progress", "index": index, "name": name, "bytes": pos, "size": size,
				})
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				break
			}
			return fmt.Errorf("读取本地文件失败: %w", rerr)
		}
	}
	if pos != size {
		return fmt.Errorf("本地文件大小在校验期间发生变化：期望 %d，实际 %d", size, pos)
	}
	md5Local := fmt.Sprintf("%x", h.Sum(nil))

	if err := smb.f.Truncate(size); err != nil {
		return fmt.Errorf("设置远端文件大小失败: %w", err)
	}
	if err := smb.f.Sync(); err != nil {
		return fmt.Errorf("远端文件刷盘失败: %w", err)
	}
	if err := smb.f.Close(); err != nil {
		smb.f = nil
		return fmt.Errorf("关闭远端文件失败: %w", err)
	}
	smb.f = nil

	if dir := smbParent(finalRel); dir != "" {
		if err := smb.sh.MkdirAll(dir, 0755); err != nil {
			return fmt.Errorf("创建最终目录 %s 失败: %w", dir, err)
		}
	}
	if _, serr := smb.sh.Stat(finalRel); serr == nil {
		if rerr := smb.sh.Remove(finalRel); rerr != nil {
			return fmt.Errorf("移除同名旧文件 %s 失败: %w", finalRel, rerr)
		}
	}
	if err := smb.sh.Rename(destRel, finalRel); err != nil {
		return fmt.Errorf("重命名 %s -> %s 失败: %w", destRel, finalRel, err)
	}
	fst, err := smb.sh.Stat(finalRel)
	if err != nil {
		return fmt.Errorf("回读最终文件失败: %w", err)
	}
	if fst.IsDir() || fst.Size() != size {
		return fmt.Errorf("最终文件大小校验失败: 期望 %d，实际 %d", size, fst.Size())
	}
	relayEmit(map[string]interface{}{
		"type": "file_done", "index": index, "name": name, "size": size,
		"final": finalRel, "md5": md5Local,
	})
	return nil
}

func smbPutLocalMD5(path string, size int64) (string, error) {
	f, err := os.Open(path)
	if err != nil {
		return "", fmt.Errorf("打开本地文件失败: %w", err)
	}
	defer func() { _ = f.Close() }()
	h := md5.New()
	n, err := io.Copy(h, f)
	if err != nil {
		return "", fmt.Errorf("计算本地 MD5 失败: %w", err)
	}
	if size >= 0 && n != size {
		return "", fmt.Errorf("本地文件大小校验失败：期望 %d，实际 %d", size, n)
	}
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}
