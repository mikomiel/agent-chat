package worker

import "syscall"

// selectNow leaves in set the descriptors, all below 1, that can be read without a wait. On macOS,
// syscall.Select returns only an error, without the count that it returns on Linux.
func selectNow(set *syscall.FdSet) error {
	return syscall.Select(1, set, nil, nil, &syscall.Timeval{})
}
