//go:build !windows

package pcscommand

import "syscall"

func relayDiskFreeBytes(dir string) (int64, error) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(dir, &st); err != nil {
		return 0, err
	}
	bsize := uint64(st.Bsize)
	if bsize == 0 {
		return 0, nil
	}
	return int64(uint64(st.Bavail) * bsize), nil
}
