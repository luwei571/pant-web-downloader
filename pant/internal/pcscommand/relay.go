package pcscommand

// relay.go —— 分片中转（适用于小存储 / 低功耗设备）
//
// ui4 优化：
//  - 段内断点续传：-start-offset 可从 16MiB 段内任意已写字节处继续下载；
//  - 细粒度进度事件：每写入一个 256KiB 块即输出 progress（part_offset），
//    外壳持久化后可精确续传、页面也能看到段内百分比；
//  - SMB 断线自动重连：写入失败时自动重连 SMB 会话并重试当前块（数据按偏移幂等写入）；
//  - -probe-free：只查询目标 SMB 共享剩余空间并输出 free 事件（供外壳开工前预检）。
//
// ui5 优化：
//  - SMB 离线缓存回退：正常直写 SMB；SMB 持续不可用时自动把后续数据缓存到
//    -cache-dir（如 /cache/pant-cache/<job>/<file>），受 -cache-limit-bytes
//    与 -cache-reserve-bytes（为 /cache 预留空间）双重约束；SMB 恢复后按偏移回写缓存、
//    发 part/progress 事件并清理缓存；缓存满时进程等待 SMB 恢复并输出 heartbeat。

import (
	"crypto/md5"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/hirochachacha/go-smb2"
	"github.com/qjfoidnh/BaiduPCS-Go/internal/pcsconfig"
	"github.com/qjfoidnh/BaiduPCS-Go/pcsverbose"
)

// RelaySMBConfig SMB 共享凭据（与 Web 外壳的 smb-credentials.json 字段一致）
type RelaySMBConfig struct {
	Host     string `json:"host"`
	Share    string `json:"share"`
	User     string `json:"user"`
	Password string `json:"password"`
	Domain   string `json:"domain"`
	Enabled  *bool  `json:"enabled"`
}

// RelayOptions relay 子命令参数
type RelayOptions struct {
	NetdiskPath       string // 网盘文件绝对路径
	DestRel           string // 共享内相对路径（临时文件），如 BaiduNetdiskDownloads/xxx.mkv.pantmp
	FinalRel          string // 共享内相对路径（最终文件）；为空时只写 DestRel 不重命名
	PartSize          int64  // 每段字节数
	StartPart         int    // 起始段号（1 起）
	StartOffset       int64  // 起始段内已写字节数（从 0 到该段长度）
	SMBConfig         string // SMB 凭据 JSON 文件路径
	PartRetries       int    // 单段失败重试次数（不含首次）
	VerifyMD5         bool   // 完成后回读最终文件计算 MD5（并输出与网盘 md5 的对比）
	ProbeFree         bool   // 只查询共享剩余空间并输出 free 事件后退出
	CacheDir          string // SMB 离线时本地缓存目录；留空禁止本地缓存回退
	CacheLimitBytes   int64  // 程序本地缓存总字节上限（默认 512MiB）
	CacheReserveBytes int64  // 缓存所在分区必须保留的空闲字节（默认 200MiB）
}

var errRelayCacheFull = errors.New("relay local cache full")

func relayEmit(kv map[string]interface{}) {
	b, _ := json.Marshal(kv)
	_, _ = fmt.Fprintln(os.Stdout, string(b))
}

func toSMBRel(p string) string {
	p = strings.ReplaceAll(p, "\\", "/")
	p = strings.TrimPrefix(p, "/")
	parts := strings.Split(p, "/")
	out := make([]string, 0, len(parts))
	for _, s := range parts {
		if s == "" || s == "." {
			continue
		}
		out = append(out, s)
	}
	return strings.Join(out, "\\")
}

func smbParent(p string) string {
	i := strings.LastIndex(p, "\\")
	if i < 0 {
		return ""
	}
	return p[:i]
}

// ===== 本地缓存（SMB 离线回退） =====

type relayCacheEntry struct {
	Part  int   `json:"part"`
	Base  int64 `json:"base"`  // 段内起始偏移（该偏移之前已确认写入 SMB）
	Bytes int64 `json:"bytes"` // 本地缓存文件中的有效字节数（从 Base 起）
}

type relayCacheManifest struct {
	Dest     string            `json:"dest"`
	Size     int64             `json:"size"`
	PartSize int64             `json:"part_size"`
	Entries  []relayCacheEntry `json:"entries"`
	Updated  string            `json:"updated"`
}

type relayCache struct {
	dir          string
	destRel      string
	size         int64
	partSize     int64
	totalParts   int
	limitBytes   int64
	reserveBytes int64
	entries      map[int]*relayCacheEntry
}

func newRelayCache(dir, destRel string, size, partSize int64, totalParts int, limitBytes, reserveBytes int64) (*relayCache, error) {
	if strings.TrimSpace(dir) == "" {
		return nil, nil
	}
	if limitBytes <= 0 {
		limitBytes = 512 * 1024 * 1024
	}
	if reserveBytes < 0 {
		reserveBytes = 200 * 1024 * 1024
	}
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	_ = os.Chmod(dir, 0700)
	c := &relayCache{
		dir: dir, destRel: destRel, size: size, partSize: partSize, totalParts: totalParts,
		limitBytes: limitBytes, reserveBytes: reserveBytes,
		entries: map[int]*relayCacheEntry{},
	}
	c.load()
	return c, nil
}

func (c *relayCache) manifestPath() string { return filepath.Join(c.dir, "manifest.json") }

func (c *relayCache) entryPath(part int) string {
	return filepath.Join(c.dir, fmt.Sprintf("p%05d.bin", part))
}

func (c *relayCache) partLen(part int) int64 {
	if part < 1 || (c.totalParts > 0 && part > c.totalParts) {
		return 0
	}
	off := int64(part-1) * c.partSize
	if off >= c.size {
		return 0
	}
	l := c.partSize
	if off+l > c.size {
		l = c.size - off
	}
	return l
}

func (c *relayCache) cleanDirFiles() {
	ents, err := os.ReadDir(c.dir)
	if err != nil {
		return
	}
	for _, de := range ents {
		if de.IsDir() {
			continue
		}
		name := de.Name()
		if name == "manifest.json" || strings.HasSuffix(name, ".tmp") ||
			(strings.HasPrefix(name, "p") && strings.HasSuffix(name, ".bin")) {
			_ = os.Remove(filepath.Join(c.dir, name))
		}
	}
}

func (c *relayCache) load() {
	data, err := os.ReadFile(c.manifestPath())
	if err != nil {
		c.cleanDirFiles()
		return
	}
	var m relayCacheManifest
	if json.Unmarshal(data, &m) != nil || m.Dest != c.destRel || m.Size != c.size || m.PartSize != c.partSize {
		c.cleanDirFiles()
		return
	}
	for _, e := range m.Entries {
		length := c.partLen(e.Part)
		if length <= 0 || e.Base < 0 || e.Base >= length {
			_ = os.Remove(c.entryPath(e.Part))
			continue
		}
		fi, serr := os.Stat(c.entryPath(e.Part))
		if serr != nil || fi.IsDir() {
			_ = os.Remove(c.entryPath(e.Part))
			continue
		}
		maxBytes := length - e.Base
		b := fi.Size()
		if b > maxBytes {
			b = maxBytes
			_ = os.Truncate(c.entryPath(e.Part), b)
		}
		if b <= 0 {
			_ = os.Remove(c.entryPath(e.Part))
			continue
		}
		c.entries[e.Part] = &relayCacheEntry{Part: e.Part, Base: e.Base, Bytes: b}
	}
}

func (c *relayCache) sorted() []*relayCacheEntry {
	out := make([]*relayCacheEntry, 0, len(c.entries))
	for _, e := range c.entries {
		out = append(out, e)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Part < out[j].Part })
	return out
}

func (c *relayCache) count() int { return len(c.entries) }

func (c *relayCache) usedBytes() int64 {
	var n int64
	for _, e := range c.entries {
		n += e.Bytes
	}
	return n
}

func (c *relayCache) get(part int) *relayCacheEntry {
	if c == nil {
		return nil
	}
	return c.entries[part]
}

func (c *relayCache) save() {
	if c == nil {
		return
	}
	if len(c.entries) == 0 {
		_ = os.Remove(c.manifestPath())
		return
	}
	m := relayCacheManifest{
		Dest: c.destRel, Size: c.size, PartSize: c.partSize,
		Updated: time.Now().Format(time.RFC3339),
	}
	for _, e := range c.sorted() {
		m.Entries = append(m.Entries, *e)
	}
	b, err := json.MarshalIndent(m, "", "  ")
	if err != nil {
		return
	}
	tmp := c.manifestPath() + ".tmp"
	if os.WriteFile(tmp, b, 0600) == nil {
		_ = os.Rename(tmp, c.manifestPath())
	}
}

func (c *relayCache) removeNoSave(part int) {
	delete(c.entries, part)
	_ = os.Remove(c.entryPath(part))
}

func (c *relayCache) remove(part int) {
	if c == nil {
		return
	}
	c.removeNoSave(part)
	c.save()
}

// reconcileStart 丢弃已由 SMB 确认/过期的缓存项，只保留从 startPart 起连续的缓存链。
func (c *relayCache) reconcileStart(startPart int, startOffset int64) {
	if c == nil {
		return
	}
	for p, e := range c.entries {
		if p < startPart || (p == startPart && e.Base+e.Bytes <= startOffset) {
			c.removeNoSave(p)
		}
	}
	validNext := startPart
	partialSeen := false
	for _, e := range c.sorted() {
		length := c.partLen(e.Part)
		if partialSeen || e.Part != validNext || length <= 0 || e.Base < 0 || e.Base >= length || e.Base+e.Bytes > length {
			c.removeNoSave(e.Part)
			continue
		}
		if e.Part > startPart && e.Base != 0 {
			c.removeNoSave(e.Part)
			continue
		}
		if e.Base+e.Bytes >= length {
			validNext++
		} else {
			partialSeen = true
		}
	}
	c.save()
}

func (c *relayCache) ensureEntry(part int, base int64) (*relayCacheEntry, error) {
	if c == nil {
		return nil, errors.New("local cache disabled")
	}
	length := c.partLen(part)
	if length <= 0 {
		return nil, fmt.Errorf("非法段号 %d", part)
	}
	if base < 0 {
		base = 0
	}
	if base > length {
		base = length
	}
	if e, ok := c.entries[part]; ok {
		return e, nil
	}
	f, err := os.OpenFile(c.entryPath(part), os.O_RDWR|os.O_CREATE|os.O_TRUNC, 0600)
	if err != nil {
		return nil, err
	}
	_ = f.Close()
	e := &relayCacheEntry{Part: part, Base: base, Bytes: 0}
	c.entries[part] = e
	c.save()
	return e, nil
}

func (c *relayCache) appendBytes(part int, buf []byte) (int, error) {
	if c == nil {
		return 0, errors.New("local cache disabled")
	}
	e := c.entries[part]
	if e == nil {
		return 0, fmt.Errorf("缓存项不存在: 第 %d 段", part)
	}
	length := c.partLen(part)
	maxBytes := length - e.Base
	if maxBytes > 0 && e.Bytes+int64(len(buf)) > maxBytes {
		buf = buf[:maxBytes-e.Bytes]
	}
	if len(buf) == 0 {
		return 0, nil
	}
	f, err := os.OpenFile(c.entryPath(part), os.O_RDWR, 0600)
	if err != nil {
		return 0, err
	}
	defer func() { _ = f.Close() }()
	n, werr := f.WriteAt(buf, e.Bytes)
	if n > 0 {
		e.Bytes += int64(n)
	}
	if werr != nil {
		return n, werr
	}
	if n != len(buf) {
		return n, io.ErrShortWrite
	}
	if e.Bytes >= maxBytes {
		_ = f.Sync()
		c.save()
	}
	return n, nil
}

func (c *relayCache) availableBytes() int64 {
	if c == nil {
		return 0
	}
	avail := c.limitBytes - c.usedBytes()
	free, err := relayDiskFreeBytes(c.dir)
	if err == nil && free > 0 {
		fr := free - c.reserveBytes
		if fr < 0 {
			fr = 0
		}
		if fr < avail {
			avail = fr
		}
	}
	if avail < 0 {
		avail = 0
	}
	return avail
}

func (c *relayCache) diskFree() int64 {
	if c == nil {
		return 0
	}
	free, err := relayDiskFreeBytes(c.dir)
	if err != nil || free < 0 {
		return 0
	}
	return free
}

// ===== SMB =====

// relaySMB 管理一条 SMB 连接及目标临时文件句柄，支持断线重连。
type relaySMB struct {
	host     string
	share    string
	user     string
	password string
	domain   string
	destRel  string

	conn net.Conn
	sess *smb2.Session
	sh   *smb2.Share
	f    *smb2.File
}

func (r *relaySMB) cleanup() {
	if r.f != nil {
		_ = r.f.Close()
		r.f = nil
	}
	if r.sh != nil {
		_ = r.sh.Umount()
		r.sh = nil
	}
	if r.sess != nil {
		_ = r.sess.Logoff()
		r.sess = nil
	}
	if r.conn != nil {
		_ = r.conn.Close()
		r.conn = nil
	}
}

func (r *relaySMB) connectOnly() error {
	addr := net.JoinHostPort(r.host, "445")
	conn, err := net.DialTimeout("tcp", addr, 15*time.Second)
	if err != nil {
		return fmt.Errorf("连接 SMB %s 失败: %w", addr, err)
	}
	dialer := &smb2.Dialer{
		Initiator: &smb2.NTLMInitiator{User: r.user, Password: r.password, Domain: r.domain},
	}
	sess, err := dialer.Dial(conn)
	if err != nil {
		_ = conn.Close()
		return fmt.Errorf("SMB 登录失败: %w", err)
	}
	sh, err := sess.Mount(r.share)
	if err != nil {
		_ = sess.Logoff()
		_ = conn.Close()
		return fmt.Errorf("挂载共享 //%s/%s 失败: %w", r.host, r.share, err)
	}
	r.conn = conn
	r.sess = sess
	r.sh = sh
	return nil
}

func (r *relaySMB) openDest() error {
	r.cleanup()
	if err := r.connectOnly(); err != nil {
		return err
	}
	if dir := smbParent(r.destRel); dir != "" {
		if err := r.sh.MkdirAll(dir, 0755); err != nil {
			r.cleanup()
			return fmt.Errorf("创建远端目录 %s 失败: %w", dir, err)
		}
	}
	f, err := r.sh.OpenFile(r.destRel, os.O_RDWR|os.O_CREATE, 0666)
	if err != nil {
		r.cleanup()
		return fmt.Errorf("打开远端临时文件失败: %w", err)
	}
	r.f = f
	return nil
}

// reconnect 关闭旧会话后重试建立连接并重新打开目标临时文件（不截断已有内容）。
func (r *relaySMB) reconnect() error {
	r.cleanup()
	waits := []time.Duration{2 * time.Second, 4 * time.Second, 8 * time.Second, 15 * time.Second}
	var last error
	for attempt := 0; attempt <= len(waits); attempt++ {
		if attempt > 0 {
			relayEmit(map[string]interface{}{
				"type": "reconnect", "attempt": attempt, "wait_sec": int(waits[attempt-1] / time.Second),
			})
			time.Sleep(waits[attempt-1])
		}
		if err := r.openDest(); err == nil {
			relayEmit(map[string]interface{}{"type": "reconnected", "attempt": attempt + 1})
			return nil
		} else {
			last = err
		}
	}
	return fmt.Errorf("SMB 重连失败: %w", last)
}

// writeOnce 写一块到当前远端文件，不做重连（用于回写缓存时快速感知断线）。
func (r *relaySMB) writeOnce(buf []byte, pos int64) error {
	if r.f == nil {
		return errors.New("SMB 句柄未打开")
	}
	n, err := r.f.WriteAt(buf, pos)
	if err != nil {
		return err
	}
	if n != len(buf) {
		return io.ErrShortWrite
	}
	return nil
}

// WriteAt 按偏移写远端临时文件；写入失败时自动重连并重写同一块（幂等）。
func (r *relaySMB) WriteAt(buf []byte, pos int64) error {
	var last error
	for attempt := 0; attempt < 3; attempt++ {
		if r.f != nil {
			n, err := r.f.WriteAt(buf, pos)
			if err == nil && n == len(buf) {
				return nil
			}
			if err != nil {
				last = err
			} else {
				last = io.ErrShortWrite
			}
			// 当前句柄可能已损坏，丢掉旧连接后再重连
			r.cleanup()
		}
		if attempt == 2 {
			break
		}
		if err := r.reconnect(); err != nil {
			last = err
			break
		}
	}
	return last
}

func shortErrText(err error) string {
	if err == nil {
		return ""
	}
	s := err.Error()
	if len(s) > 180 {
		s = s[:180]
	}
	return s
}

// RunRelay 执行分片中转
func RunRelay(opt RelayOptions) error {
	if opt.PartSize <= 0 {
		opt.PartSize = 16 * 1024 * 1024
	}
	if opt.StartPart < 1 {
		opt.StartPart = 1
	}
	if opt.StartOffset < 0 {
		opt.StartOffset = 0
	}
	if opt.PartRetries < 0 {
		opt.PartRetries = 0
	}
	if opt.CacheLimitBytes <= 0 {
		opt.CacheLimitBytes = 512 * 1024 * 1024
	}
	if opt.CacheReserveBytes < 0 {
		opt.CacheReserveBytes = 200 * 1024 * 1024
	}
	if strings.TrimSpace(opt.NetdiskPath) == "" {
		return errors.New("缺少网盘文件路径")
	}
	if strings.TrimSpace(opt.DestRel) == "" {
		return errors.New("缺少 -dest-rel")
	}
	if strings.TrimSpace(opt.SMBConfig) == "" {
		return errors.New("缺少 -smb-config")
	}
	destRel := toSMBRel(opt.DestRel)
	finalRel := toSMBRel(opt.FinalRel)
	if destRel == "" {
		return errors.New("-dest-rel 无效")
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
		host: sc.Host, share: sc.Share, user: sc.User, password: sc.Password, domain: sc.Domain, destRel: destRel,
	}
	defer smb.cleanup()

	// 0) 仅探测共享剩余空间（供外壳开工前预检）
	if opt.ProbeFree {
		if err := smb.connectOnly(); err != nil {
			return err
		}
		fi, err := smb.sh.Statfs(".")
		if err != nil {
			return fmt.Errorf("查询共享剩余空间失败: %w", err)
		}
		bs := fi.BlockSize()
		// go-smb2 的 BlockSize() 实际返回 BytesPerSector（通常 512），
		// AllocationUnit 大小还需乘以 FragmentSize()（SectorsPerAllocationUnit，通常 8）。
		sectorsPerUnit := fi.FragmentSize()
		if sectorsPerUnit > 0 {
			bs *= sectorsPerUnit
		}
		avail := fi.AvailableBlockCount() * bs
		total := fi.TotalBlockCount() * bs
		relayEmit(map[string]interface{}{
			"type": "free", "free": avail, "total": total, "block_size": bs,
			"bytes_per_sector": fi.BlockSize(), "sectors_per_allocation_unit": sectorsPerUnit,
			"available_blocks": fi.AvailableBlockCount(), "total_blocks": fi.TotalBlockCount(),
		})
		return nil
	}

	// 1) 元数据：网盘文件走 PCS；http(s) 直链则探测大小/文件名并直接 Range 拉取
	var (
		size        int64
		fileName    string
		netdiskMD5  string
		partSize    = opt.PartSize
		fetchRange  func(off, length int64, write func([]byte, int64) error) error
		isDirect    bool
		directRange bool
	)
	lowerSrc := strings.ToLower(strings.TrimSpace(opt.NetdiskPath))
	if strings.HasPrefix(lowerSrc, "http://") || strings.HasPrefix(lowerSrc, "https://") {
		isDirect = true
		dm, derr := probeDirectURL(opt.NetdiskPath)
		if derr != nil {
			return fmt.Errorf("解析直链失败: %w", derr)
		}
		size = dm.Size
		fileName = dm.Name
		directRange = dm.SupportsRange
		// 服务器不支持 Range 时退化为单段下载，避免每个分片都重读前缀
		if !directRange && size > 0 {
			partSize = size
		}
		fetchRange = func(off, length int64, write func([]byte, int64) error) error {
			return relayFetchRangeDirect(opt.NetdiskPath, off, length, write)
		}
	} else {
		pcs := GetBaiduPCS()
		meta, pcsErr := pcs.FilesDirectoriesMeta(opt.NetdiskPath)
		if pcsErr != nil {
			return fmt.Errorf("获取网盘文件信息失败: %v", pcsErr)
		}
		if meta == nil {
			return errors.New("网盘文件信息为空")
		}
		if meta.Isdir {
			return errors.New("relay 仅支持单个文件，不支持目录")
		}
		size = meta.Size
		fileName = meta.Filename
		netdiskMD5 = meta.MD5
		fetchRange = func(off, length int64, write func([]byte, int64) error) error {
			return pcs.DownloadFile(opt.NetdiskPath, func(downloadURL string, jar http.CookieJar) error {
				return relayFetchRange(downloadURL, jar, off, length, write)
			})
		}
	}
	if partSize <= 0 {
		partSize = 16 * 1024 * 1024
	}
	totalParts := 0
	if size > 0 {
		totalParts = int((size + partSize - 1) / partSize)
	}
	relayEmit(map[string]interface{}{
		"type": "meta", "size": size, "md5": netdiskMD5, "name": fileName,
		"total_parts": totalParts, "part_size": partSize, "dest": destRel, "final": finalRel,
		"start_part": opt.StartPart, "start_offset": opt.StartOffset,
		"direct": isDirect, "direct_range": directRange,
		"cache_enabled": strings.TrimSpace(opt.CacheDir) != "", "cache_dir": opt.CacheDir,
	})

	if opt.StartPart > totalParts && totalParts > 0 {
		opt.StartPart = totalParts + 1
	}

	// 所有分片此前已完成（例如在重命名 / MD5 回读阶段中断后重启）：
	// 绝不能重新创建或截断 .pantmp，否则会用 0 字节或空文件覆盖已落盘的正确文件。
	if totalParts > 0 && opt.StartPart > totalParts {
		if err := smb.connectOnly(); err != nil {
			return err
		}
		checkRel := finalRel
		if checkRel == "" || checkRel == destRel {
			checkRel = destRel
		}
		if fi, serr := smb.sh.Stat(checkRel); serr == nil && !fi.IsDir() && fi.Size() == size {
			// 最终文件已就位：只做尺寸回读 + MD5 校验
			return verifyAndComplete(smb.sh, checkRel, size, netdiskMD5, opt.VerifyMD5, totalParts)
		}
		if fi, derr := smb.sh.Stat(destRel); derr != nil || fi.IsDir() || fi.Size() != size {
			return fmt.Errorf("续传状态异常：分片已全部标为完成，但目标文件与临时文件都不完整（final=%s dest=%s）", finalRel, destRel)
		}
		return promoteAndVerify(smb.sh, destRel, finalRel, size, netdiskMD5, opt.VerifyMD5, totalParts)
	}

	// 本地缓存（可选）
	var cache *relayCache
	if strings.TrimSpace(opt.CacheDir) != "" && totalParts > 0 {
		c, cerr := newRelayCache(opt.CacheDir, destRel, size, partSize, totalParts, opt.CacheLimitBytes, opt.CacheReserveBytes)
		if cerr == nil {
			c.reconcileStart(opt.StartPart, opt.StartOffset)
			cache = c
		} else {
			relayEmit(map[string]interface{}{"type": "cache_warn", "error": shortErrText(cerr)})
		}
	}

	// 2) 连接 SMB 并打开（或创建）远端临时文件；SMB 离线且有缓存时进入缓存模式
	smbOpen := false
	var smbOpenErr error
	if err := smb.openDest(); err == nil {
		smbOpen = true
	} else {
		smbOpenErr = err
		if cache == nil {
			return err
		}
		relayEmit(map[string]interface{}{"type": "cache", "active": true, "phase": "caching", "waiting": false,
			"reason": "SMB 暂不可用，准备使用本地缓存: " + shortErrText(err), "part": opt.StartPart,
			"cached_bytes": cache.usedBytes(), "cached_parts": cache.count(), "limit_bytes": cache.limitBytes,
			"disk_free_bytes": cache.diskFree()})
	}

	// 段内续传起点校验：仅当 SMB 已连接时按远端文件大小校验；缓存模式下由缓存清单校验
	if smbOpen && totalParts > 0 && opt.StartPart >= 1 && opt.StartPart <= totalParts {
		firstOff := int64(opt.StartPart-1) * partSize
		firstLen := partSize
		if firstOff+firstLen > size {
			firstLen = size - firstOff
		}
		if opt.StartOffset > firstLen {
			opt.StartOffset = 0
		}
		if opt.StartOffset > 0 {
			if fi, serr := smb.sh.Stat(destRel); serr != nil || fi.IsDir() || fi.Size() < firstOff+opt.StartOffset {
				opt.StartOffset = 0
			}
		}
	}

	nextSmbTry := time.Now()
	if !smbOpen {
		nextSmbTry = time.Now().Add(30 * time.Second)
	}
	lastHeartbeat := time.Now()
	cacheReason := "SMB 暂不可用，本地缓存中"

	emitCache := func(phase string, waiting bool, reason string, part int, e *relayCacheEntry) {
		if cache == nil {
			return
		}
		cb := cache.usedBytes()
		cp := cache.count()
		pp := part
		var pBase, pBytes, pLen int64
		if e != nil {
			pp = e.Part
			pBase = e.Base
			pBytes = e.Bytes
			pLen = cache.partLen(e.Part)
		} else if part > 0 {
			pLen = cache.partLen(part)
		}
		active := phase != "cleared" && phase != "off"
		if active && reason == "" {
			reason = cacheReason
		}
		relayEmit(map[string]interface{}{
			"type": "cache", "active": active, "phase": phase, "waiting": waiting,
			"reason": shortErrText(errors.New(reason)), "part": pp, "part_base": pBase,
			"part_bytes": pBytes, "part_len": pLen, "part_progress": pBase + pBytes,
			"cached_bytes": cb, "cached_parts": cp, "limit_bytes": cache.limitBytes,
			"disk_free_bytes": cache.diskFree(), "reserve_bytes": cache.reserveBytes,
		})
	}

	tryOpenSMB := func() bool {
		if smbOpen {
			return true
		}
		if time.Now().Before(nextSmbTry) {
			return false
		}
		if err := smb.openDest(); err != nil {
			nextSmbTry = time.Now().Add(30 * time.Second)
			return false
		}
		smbOpen = true
		relayEmit(map[string]interface{}{"type": "reconnected", "attempt": 1, "from_cache": true})
		return true
	}

	waitForSMB := func(reason string, part int) {
		if cache != nil {
			emitCache("waiting", true, reason, part, cache.get(part))
		}
		lastHeartbeat = time.Now()
		for !smbOpen {
			if tryOpenSMB() {
				return
			}
			if time.Since(lastHeartbeat) >= 20*time.Second {
				lastHeartbeat = time.Now()
				var cb, free int64
				if cache != nil {
					cb = cache.usedBytes()
					free = cache.diskFree()
				}
				relayEmit(map[string]interface{}{
					"type": "heartbeat", "waiting_smb": true, "cache_bytes": cb, "disk_free_bytes": free,
				})
			}
			time.Sleep(2 * time.Second)
		}
	}

	// 回写所有已缓存的段（按段号升序）；返回本次回写完成的最高完整段号、以及被部分回写的当前段
	flushCache := func() (int, int64, int, error) {
		partialPart := -1
		var partialEnd int64
		completedThrough := -1
		if cache == nil {
			return partialPart, partialEnd, completedThrough, nil
		}
		before := cache.count()
		for {
			entries := cache.sorted()
			if len(entries) == 0 || !smbOpen {
				break
			}
			e := entries[0]
			length := cache.partLen(e.Part)
			if length <= 0 || e.Base+e.Bytes > length {
				cache.remove(e.Part)
				continue
			}
			if e.Bytes <= 0 {
				// 没有任何本地字节：若 Base 已覆盖整段则直接发 part；
				// 否则这是刚建立、尚未写入数据的占位项（例如 SMB 很快恢复），
				// 清掉它并把控制权交回调用方从 Base 继续直写，绝不能跳过该段。
				if e.Base >= length {
					relayEmit(map[string]interface{}{"type": "part", "part": e.Part, "total_parts": totalParts, "bytes": length, "done": true, "from_cache": true})
					completedThrough = e.Part
					cache.remove(e.Part)
					continue
				}
				cache.remove(e.Part)
				partialPart = e.Part
				partialEnd = e.Base
				break
			}
			emitCache("flushing", false, "SMB 已恢复，正在回写本地缓存", e.Part, e)
			lf, err := os.Open(cache.entryPath(e.Part))
			if err != nil {
				return partialPart, partialEnd, completedThrough, fmt.Errorf("打开本地缓存失败: %w", err)
			}
			buf := make([]byte, 256*1024)
			partOff := int64(e.Part-1) * cache.partSize
			var written int64
			var writeErr error
			smbWriteFailed := false
			lastEmit := time.Time{}
			for written < e.Bytes {
				want := e.Bytes - written
				if want > int64(len(buf)) {
					want = int64(len(buf))
				}
				if _, rerr := io.ReadFull(lf, buf[:want]); rerr != nil {
					writeErr = fmt.Errorf("读取本地缓存失败: %w", rerr)
					break
				}
				if werr := smb.writeOnce(buf[:want], partOff+e.Base+written); werr != nil {
					smbWriteFailed = true
					writeErr = werr
					break
				}
				written += want
				if time.Since(lastEmit) >= time.Second || written >= e.Bytes {
					lastEmit = time.Now()
					relayEmit(map[string]interface{}{
						"type": "cache_flush", "part": e.Part, "flushed": written, "total": e.Bytes,
						"part_base": e.Base, "part_len": length, "done": written >= e.Bytes,
					})
				}
			}
			_ = lf.Close()
			if writeErr != nil {
				if smbWriteFailed {
					smb.cleanup()
					smbOpen = false
					nextSmbTry = time.Now().Add(30 * time.Second)
					emitCache("waiting", true, "回写 SMB 失败，等待重连: "+shortErrText(writeErr), e.Part, e)
					break
				}
				return partialPart, partialEnd, completedThrough, writeErr
			}
			endOff := e.Base + e.Bytes
			if endOff >= length {
				relayEmit(map[string]interface{}{"type": "part", "part": e.Part, "total_parts": totalParts, "bytes": length, "done": true, "from_cache": true})
				completedThrough = e.Part
				cache.remove(e.Part)
			} else {
				relayEmit(map[string]interface{}{"type": "progress", "part": e.Part, "total_parts": totalParts, "part_offset": endOff, "part_len": length, "done": false, "from_cache": true})
				cache.remove(e.Part)
				partialPart = e.Part
				partialEnd = endOff
				break
			}
		}
		if before > 0 && cache != nil && cache.count() == 0 && smbOpen {
			emitCache("cleared", false, "", 0, nil)
		}
		return partialPart, partialEnd, completedThrough, nil
	}

	downloadPartDirect := func(i int, off, length, startResume int64) (int64, bool, error) {
		resume := startResume
		var lastErr error
		for attempt := 0; attempt <= opt.PartRetries; attempt++ {
			if resume >= length {
				return resume, false, nil
			}
			if attempt > 0 {
				time.Sleep(time.Duration(attempt) * time.Second)
			}
			smbWriteFailed := false
			startAt := off + resume
			need := length - resume
			lastErr = fetchRange(startAt, need, func(buf []byte, pos int64) error {
				if werr := smb.WriteAt(buf, pos); werr != nil {
					smbWriteFailed = true
					return fmt.Errorf("SMB 偏移写入失败 (offset=%d): %w", pos, werr)
				}
				resume = pos - off + int64(len(buf))
				relayEmit(map[string]interface{}{
					"type": "progress", "part": i, "total_parts": totalParts,
					"part_offset": resume, "part_len": length, "done": resume >= length,
				})
				return nil
			})
			if lastErr == nil {
				return resume, false, nil
			}
			if smbWriteFailed && cache != nil {
				// 保留已确认进度，立刻切到本地缓存，不在 SMB 上死等
				return resume, true, nil
			}
		}
		return resume, false, fmt.Errorf("第 %d/%d 段(offset=%d,len=%d,resume=%d)失败: %w", i, totalParts, off, length, resume, lastErr)
	}

	downloadPartCached := func(i int, off, length int64, e *relayCacheEntry, reason string) (bool, error) {
		var lastErr error
		for attempt := 0; attempt <= opt.PartRetries; attempt++ {
			if e.Base+e.Bytes >= length {
				return false, nil
			}
			if attempt > 0 {
				time.Sleep(time.Duration(attempt) * time.Second)
			}
			cacheFull := false
			var localErr error
			startLocal := e.Base + e.Bytes
			startAt := off + startLocal
			need := length - startLocal
			lastErr = fetchRange(startAt, need, func(buf []byte, pos int64) error {
				if cache.availableBytes() < int64(len(buf)) {
					cacheFull = true
					return errRelayCacheFull
				}
				if _, werr := cache.appendBytes(i, buf); werr != nil {
					localErr = werr
					return werr
				}
				emitCache("caching", false, reason, i, e)
				return nil
			})
			if cacheFull {
				return true, nil
			}
			if localErr != nil {
				return false, fmt.Errorf("写本地缓存失败: %w", localErr)
			}
			if lastErr == nil {
				return false, nil
			}
		}
		return false, fmt.Errorf("本地缓存下载第 %d/%d 段失败: %w", i, totalParts, lastErr)
	}

	// 3) 逐段下载并写入远端临时文件（段内断点续传 + SMB 断线自动重连 + 本地缓存回退）
	closed := false
	defer func() {
		if !closed && smb.f != nil {
			_ = smb.f.Close()
			smb.f = nil
		}
	}()

	curPart := opt.StartPart
	resume := opt.StartOffset

	for curPart <= totalParts {
		off := int64(curPart-1) * partSize
		length := partSize
		if off+length > size {
			length = size - off
		}
		if resume > length {
			resume = length
		}

		// 尝试周期性重连 SMB，并优先回写已有缓存
		if !smbOpen && cache != nil {
			tryOpenSMB()
		}
		if smbOpen && cache != nil && cache.count() > 0 {
			pp, pe, ct, ferr := flushCache()
			if ferr != nil {
				return ferr
			}
			if ct >= curPart {
				curPart = ct + 1
				resume = 0
			}
			if pp >= 0 {
				if pp == curPart {
					resume = pe
				} else if pp > curPart {
					curPart = pp
					resume = pe
				}
			}
			if curPart > totalParts {
				break
			}
			if pp == curPart && smbOpen {
				// 当前段被部分回写并已清掉缓存项，继续走直写补完剩余字节
			}
		}

		// 已存在当前段的缓存项（SMB 仍不可用或上次留下）
		if cache != nil {
			if e := cache.get(curPart); e != nil {
				if e.Base+e.Bytes >= length {
					emitCache("caching", false, cacheReason, curPart, e)
					curPart++
					resume = 0
					continue
				}
				resume = e.Base
				cacheFull, derr := downloadPartCached(curPart, off, length, e, cacheReason)
				if derr != nil {
					return derr
				}
				if cacheFull {
					waitForSMB("本地缓存已满，等待 SMB 恢复后回写", curPart)
					continue
				}
				emitCache("caching", false, cacheReason, curPart, e)
				if e.Base+e.Bytes >= length {
					curPart++
					resume = 0
					continue
				}
				// 理论上不会到这里
				continue
			}
		}

		// 无缓存项：SMB 可用则直写，不可用则创建缓存项
		if smbOpen {
			newResume, smbFailed, derr := downloadPartDirect(curPart, off, length, resume)
			if derr != nil {
				return derr
			}
			if smbFailed {
				if cache == nil {
					return errors.New("SMB 写入失败且未启用本地缓存")
				}
				smb.cleanup()
				smbOpen = false
				nextSmbTry = time.Now().Add(30 * time.Second)
				cacheReason = "SMB 写入失败，切换到本地缓存"
				if _, cerr := cache.ensureEntry(curPart, newResume); cerr != nil {
					return fmt.Errorf("创建本地缓存失败: %w", cerr)
				}
				emitCache("caching", false, cacheReason, curPart, cache.get(curPart))
				resume = newResume
				continue
			}
			resume = newResume
			relayEmit(map[string]interface{}{
				"type": "part", "part": curPart, "total_parts": totalParts, "bytes": length, "done": true,
			})
			curPart++
			resume = 0
			continue
		}

		// SMB 不可用
		if cache == nil {
			if smbOpenErr != nil {
				return smbOpenErr
			}
			return errors.New("SMB 未连接且未启用本地缓存")
		}
		cacheReason = "SMB 暂不可用，本地缓存中"
		if _, cerr := cache.ensureEntry(curPart, resume); cerr != nil {
			return fmt.Errorf("创建本地缓存失败: %w", cerr)
		}
		emitCache("caching", false, cacheReason, curPart, cache.get(curPart))
	}

	// 所有段已直写或缓存完毕：等待 SMB 恢复并把剩余缓存全部回写
	for cache != nil && cache.count() > 0 {
		if !smbOpen {
			waitForSMB("本地缓存已满，等待 SMB 恢复后回写", curPart)
		}
		if smbOpen {
			_, _, _, ferr := flushCache()
			if ferr != nil {
				return ferr
			}
		}
	}
	if cache != nil {
		emitCache("cleared", false, "", 0, nil)
	}
	if !smbOpen {
		if err := smb.openDest(); err != nil {
			if smbOpenErr != nil {
				return smbOpenErr
			}
			return err
		}
		smbOpen = true
	}

	// 4) 精确设置文件长度并刷盘
	if err := smb.f.Truncate(size); err != nil {
		return fmt.Errorf("设置远端文件大小失败: %w", err)
	}
	if err := smb.f.Sync(); err != nil {
		return fmt.Errorf("远端文件刷盘失败: %w", err)
	}
	if err := smb.f.Close(); err != nil {
		closed = true
		smb.f = nil
		return fmt.Errorf("关闭远端文件失败: %w", err)
	}
	closed = true
	smb.f = nil

	// 5)~7) 重命名为最终文件 → 回读大小校验 → 回读 MD5 校验
	return promoteAndVerify(smb.sh, destRel, finalRel, size, netdiskMD5, opt.VerifyMD5, totalParts)
}

// promoteAndVerify 把完整的临时文件重命名为最终文件，然后做大小与（可选）MD5 回读校验。
func promoteAndVerify(sh *smb2.Share, destRel, finalRel string, size int64, netdiskMD5 string, verifyMD5 bool, totalParts int) error {
	checkRel := finalRel
	if checkRel == "" || checkRel == destRel {
		checkRel = destRel
	} else {
		if fdir := smbParent(finalRel); fdir != "" {
			if err := sh.MkdirAll(fdir, 0755); err != nil {
				return fmt.Errorf("创建最终目录 %s 失败: %w", fdir, err)
			}
		}
		if _, serr := sh.Stat(finalRel); serr == nil {
			if rerr := sh.Remove(finalRel); rerr != nil {
				return fmt.Errorf("移除同名旧文件 %s 失败: %w", finalRel, rerr)
			}
		}
		if err := sh.Rename(destRel, finalRel); err != nil {
			return fmt.Errorf("重命名 %s -> %s 失败: %w", destRel, finalRel, err)
		}
	}
	return verifyAndComplete(sh, checkRel, size, netdiskMD5, verifyMD5, totalParts)
}

// verifyAndComplete 对远端最终文件做大小回读 +（可选）MD5 回读，并输出 complete 事件。
func verifyAndComplete(sh *smb2.Share, rel string, size int64, netdiskMD5 string, verifyMD5 bool, totalParts int) error {
	st, err := sh.Stat(rel)
	if err != nil {
		return fmt.Errorf("回读远端文件失败: %w", err)
	}
	if !st.IsDir() && st.Size() != size {
		return fmt.Errorf("远端大小校验失败: 期望 %d, 实际 %d", size, st.Size())
	}

	md5Local := ""
	md5Match := false
	if verifyMD5 {
		md5Local, err = relayReadMD5(sh, rel, st.Size())
		if err != nil {
			return fmt.Errorf("回读 MD5 校验失败: %w", err)
		}
		if netdiskMD5 != "" {
			md5Match = strings.EqualFold(md5Local, netdiskMD5)
		}
	}
	relayEmit(map[string]interface{}{
		"type": "complete", "size": st.Size(), "final": rel, "total_parts": totalParts,
		"verify_md5": verifyMD5, "md5": md5Local, "md5_netdisk": netdiskMD5, "md5_match": md5Match,
	})
	return nil
}

// relayReadMD5 通过 SMB 回读远端文件并计算 MD5；期间输出 verify 进度事件。
func relayReadMD5(sh *smb2.Share, rel string, size int64) (string, error) {
	f, err := sh.Open(rel)
	if err != nil {
		return "", fmt.Errorf("打开远端文件失败: %w", err)
	}
	defer func() { _ = f.Close() }()

	h := md5.New()
	buf := make([]byte, 1024*1024)
	var read int64
	lastEmit := time.Now()
	lastMark := int64(-1)
	for {
		n, rerr := f.Read(buf)
		if n > 0 {
			_, _ = h.Write(buf[:n])
			read += int64(n)
			mark := read / (64 * 1024 * 1024)
			if mark != lastMark || time.Since(lastEmit) > 3*time.Second {
				lastMark = mark
				lastEmit = time.Now()
				relayEmit(map[string]interface{}{"type": "verify", "bytes": read, "total": size})
			}
		}
		if rerr != nil {
			if rerr == io.EOF {
				break
			}
			return "", fmt.Errorf("读取远端文件失败（已读 %d 字节）: %w", read, rerr)
		}
	}
	if size >= 0 && read != size {
		return "", fmt.Errorf("回读字节数不符: 期望 %d, 实际 %d", size, read)
	}
	relayEmit(map[string]interface{}{"type": "verify", "bytes": read, "total": size, "done": true})
	return fmt.Sprintf("%x", h.Sum(nil)), nil
}

// relayFetchRange 对 PCS 下载 URL 发 Range 请求，把 [off, off+length) 的字节交给 write 写入远端对应偏移。
func relayFetchRange(downloadURL string, jar http.CookieJar, off, length int64, write func([]byte, int64) error) error {
	client := pcsconfig.Config.PCSHTTPClient()
	client.SetCookiejar(jar)
	client.SetKeepAlive(true)
	client.SetTimeout(15 * time.Minute)
	client.CheckRedirect = func(req *http.Request, via []*http.Request) error {
		if !pcsconfig.Config.EnableHTTPS {
			req.Header.Del("Referer")
		}
		if len(via) >= 10 {
			return errors.New("stopped after 10 redirects")
		}
		return nil
	}

	end := off + length - 1
	resp, err := client.Req(http.MethodGet, downloadURL, nil, map[string]string{
		"Range": fmt.Sprintf("bytes=%d-%d", off, end),
	})
	if err != nil {
		return err
	}
	defer func() { _ = resp.Body.Close() }()

	switch resp.StatusCode {
	case http.StatusPartialContent: // 206
	case http.StatusOK: // 200: 服务端忽略 Range，需丢弃前缀
		if off > 0 {
			if _, err := io.CopyN(io.Discard, resp.Body, off); err != nil {
				return fmt.Errorf("跳过前缀 %d 字节失败: %w", off, err)
			}
		}
	default:
		b, _ := io.ReadAll(io.LimitReader(resp.Body, 300))
		return fmt.Errorf("HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(b)))
	}

	buf := make([]byte, 256*1024)
	remaining := length
	pos := off
	for remaining > 0 {
		want := int64(len(buf))
		if remaining < want {
			want = remaining
		}
		n, rerr := resp.Body.Read(buf[:want])
		if n > 0 {
			if pcsverbose.IsVerbose {
				pcsverbose.Verbosef("RELAY: got %d bytes at %d\n", n, pos)
			}
			if werr := write(buf[:n], pos); werr != nil {
				return werr
			}
			pos += int64(n)
			remaining -= int64(n)
		}
		if rerr != nil {
			if rerr == io.EOF {
				if remaining > 0 {
					return fmt.Errorf("响应提前结束: 还差 %d 字节", remaining)
				}
				break
			}
			return rerr
		}
	}
	return nil
}

// ===== http(s) 直链模式（不经过百度网盘，直接 Range 拉取并写入 SMB） =====

const directUserAgent = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) PantWebDownloader/5.2"

type directMeta struct {
	Size          int64
	Name          string
	SupportsRange bool
}

func probeDirectURL(rawURL string) (*directMeta, error) {
	rawURL = strings.TrimSpace(rawURL)
	u, uerr := url.Parse(rawURL)
	if uerr != nil || u == nil || u.Host == "" || (u.Scheme != "http" && u.Scheme != "https") {
		return nil, errors.New("仅支持 http/https 直链")
	}
	client := &http.Client{Timeout: 45 * time.Second}
	size := int64(-1)
	supports := false
	name := ""

	req, err := http.NewRequest(http.MethodGet, rawURL, nil)
	if err != nil {
		return nil, err
	}
	req.Header.Set("User-Agent", directUserAgent)
	req.Header.Set("Accept", "*/*")
	req.Header.Set("Accept-Encoding", "identity")
	req.Header.Set("Range", "bytes=0-0")
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	switch resp.StatusCode {
	case http.StatusPartialContent:
		supports = true
		cr := resp.Header.Get("Content-Range")
		if i := strings.LastIndex(cr, "/"); i >= 0 {
			total := strings.TrimSpace(cr[i+1:])
			if total != "*" {
				if n, perr := strconv.ParseInt(total, 10, 64); perr == nil && n >= 0 {
					size = n
				}
			}
		}
		name = directFilename(resp.Header.Get("Content-Disposition"), u)
		_, _ = io.CopyN(io.Discard, resp.Body, 1)
	case http.StatusOK:
		if cl := strings.TrimSpace(resp.Header.Get("Content-Length")); cl != "" {
			if n, perr := strconv.ParseInt(cl, 10, 64); perr == nil && n >= 0 {
				size = n
			}
		}
		name = directFilename(resp.Header.Get("Content-Disposition"), u)
	case http.StatusRequestedRangeNotSatisfiable:
		cr := resp.Header.Get("Content-Range")
		if i := strings.LastIndex(cr, "/"); i >= 0 {
			if n, perr := strconv.ParseInt(strings.TrimSpace(cr[i+1:]), 10, 64); perr == nil && n == 0 {
				size = 0
				supports = true
			}
		}
		if size < 0 {
			return nil, errors.New("直链返回 HTTP 416（链接可能已失效）")
		}
	default:
		snippet, _ := io.ReadAll(io.LimitReader(resp.Body, 240))
		txt := strings.TrimSpace(strings.ReplaceAll(string(snippet), "\n", " "))
		if len(txt) > 120 {
			txt = txt[:120]
		}
		resp.Body.Close()
		return nil, fmt.Errorf("直链返回 HTTP %d %s", resp.StatusCode, txt)
	}
	resp.Body.Close()

	if size < 0 {
		// 有些服务器不回应 Range，但 HEAD 会返回 Content-Length
		hreq, herr := http.NewRequest(http.MethodHead, rawURL, nil)
		if herr == nil {
			hreq.Header.Set("User-Agent", directUserAgent)
			hreq.Header.Set("Accept", "*/*")
			if hresp, herr2 := client.Do(hreq); herr2 == nil {
				if hresp.StatusCode == http.StatusOK {
					if cl := strings.TrimSpace(hresp.Header.Get("Content-Length")); cl != "" {
						if n, perr := strconv.ParseInt(cl, 10, 64); perr == nil && n >= 0 {
							size = n
						}
					}
				}
				if name == "" {
					name = directFilename(hresp.Header.Get("Content-Disposition"), u)
				}
				hresp.Body.Close()
			}
		}
	}
	if size < 0 {
		return nil, errors.New("无法获取直链文件大小（服务器未返回 Content-Length）")
	}
	if name == "" {
		name = directFallbackName(u)
	}
	return &directMeta{Size: size, Name: name, SupportsRange: supports}, nil
}

func directFilename(cd string, u *url.URL) string {
	cd = strings.TrimSpace(cd)
	if cd != "" {
		lower := strings.ToLower(cd)
		if idx := strings.Index(lower, "filename*="); idx >= 0 {
			raw := cd[idx+len("filename*="):]
			if semi := strings.Index(raw, ";"); semi >= 0 {
				raw = raw[:semi]
			}
			raw = strings.Trim(strings.TrimSpace(raw), "\"")
			if q := strings.Index(raw, "''"); q >= 0 {
				raw = raw[q+2:]
			}
			if dec, err := url.PathUnescape(raw); err == nil {
				if clean := sanitizeDirectName(dec); clean != "" {
					return clean
				}
			}
		}
		if idx := strings.Index(lower, "filename="); idx >= 0 {
			raw := cd[idx+len("filename="):]
			if semi := strings.Index(raw, ";"); semi >= 0 {
				raw = raw[:semi]
			}
			raw = strings.Trim(strings.TrimSpace(raw), "\"")
			if dec, err := url.PathUnescape(raw); err == nil {
				if clean := sanitizeDirectName(dec); clean != "" {
					return clean
				}
			}
		}
	}
	return directFallbackName(u)
}

func directFallbackName(u *url.URL) string {
	if u == nil {
		return "direct.bin"
	}
	p := strings.TrimRight(u.EscapedPath(), "/")
	seg := p
	if i := strings.LastIndex(seg, "/"); i >= 0 {
		seg = seg[i+1:]
	}
	if dec, err := url.PathUnescape(seg); err == nil {
		seg = dec
	}
	seg = sanitizeDirectName(seg)
	if seg == "" {
		seg = "direct.bin"
	}
	return seg
}

func sanitizeDirectName(name string) string {
	name = strings.TrimSpace(name)
	name = strings.ReplaceAll(name, "\\", "_")
	name = strings.ReplaceAll(name, "/", "_")
	name = strings.Map(func(r rune) rune {
		if r < 32 || r == 127 {
			return -1
		}
		return r
	}, name)
	name = strings.Trim(name, ". ")
	if r := []rune(name); len(r) > 150 {
		name = string(r[:150])
	}
	return name
}

func relayFetchRangeDirect(rawURL string, off, length int64, write func([]byte, int64) error) error {
	if length <= 0 {
		return nil
	}
	client := &http.Client{Timeout: 35 * time.Minute}
	req, err := http.NewRequest(http.MethodGet, rawURL, nil)
	if err != nil {
		return err
	}
	req.Header.Set("User-Agent", directUserAgent)
	req.Header.Set("Accept", "*/*")
	req.Header.Set("Accept-Encoding", "identity")
	req.Header.Set("Range", fmt.Sprintf("bytes=%d-%d", off, off+length-1))
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	switch resp.StatusCode {
	case http.StatusPartialContent:
		// 正常分片响应
	case http.StatusOK:
		if off > 0 {
			if _, err := io.CopyN(io.Discard, resp.Body, off); err != nil {
				return fmt.Errorf("直链不支持 Range，跳过前缀失败: %w", err)
			}
		}
	default:
		snippet, _ := io.ReadAll(io.LimitReader(resp.Body, 200))
		return fmt.Errorf("直链 Range 请求失败: HTTP %d %s", resp.StatusCode, strings.TrimSpace(string(snippet)))
	}
	buf := make([]byte, 256*1024)
	pos := off
	remaining := length
	for remaining > 0 {
		want := int64(len(buf))
		if want > remaining {
			want = remaining
		}
		n, rerr := resp.Body.Read(buf[:want])
		if n > 0 {
			if werr := write(buf[:n], pos); werr != nil {
				return werr
			}
			pos += int64(n)
			remaining -= int64(n)
		}
		if rerr != nil {
			if rerr == io.EOF {
				if remaining > 0 {
					return fmt.Errorf("直链响应提前结束: 还差 %d 字节", remaining)
				}
				break
			}
			return rerr
		}
	}
	return nil
}
