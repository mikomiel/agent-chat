package worker

import "syscall"

// selectNow leaves in set the descriptors, all below 1, that can be read without a wait.
func selectNow(set *syscall.FdSet) error {
	_, err := syscall.Select(1, set, nil, nil, &syscall.Timeval{})
	return err
}
