package receiver

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"strings"
)

// writeLatch (integrations/antigravity/lib/latch.js) records that chat is off for an Antigravity process. The record is an
// empty file, and its name says it all. Only the hooks read it: with it they start no receiver. The result is true when the
// record is there.
func writeLatch(socket string, pid int, start, identity string) bool {
	if start == "" || identity == "" {
		return false
	}
	path := fmt.Sprintf("%s-%d-%s-%s.off", strings.TrimSuffix(socket, ".sock"), pid, start, identity)
	file, err := os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return errors.Is(err, fs.ErrExist)
	}
	_ = file.Close() // nothing was written to it
	return true
}
