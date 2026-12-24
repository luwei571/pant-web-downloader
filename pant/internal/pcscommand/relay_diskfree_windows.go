//go:build windows

package pcscommand

// Windows 仅用于本机编译/调试；生产目标为 linux/armv7。
func relayDiskFreeBytes(dir string) (int64, error) {
	return 0, nil
}
