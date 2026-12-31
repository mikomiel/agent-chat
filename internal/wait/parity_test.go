//go:build linux

package wait

import (
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"testing"
)

func TestConstantParity(t *testing.T) {
	for _, c := range []struct {
		name          string
		value         int64
		file, pattern string
		unit          int64
	}{
		{"parentPoll", parentPoll.Milliseconds(), "hook.js", `const ORPHAN_MS = ([0-9_]+)`, 1},
		{"maxPayload", maxPayload, "hook.js", `const MAX_STDIN = ([0-9_]+) \* 1024 \* 1024`, 1 << 20},
		{"maxLine", maxLine, "ipc-core.js", `export const MAX_LINE = ([0-9_]+) \* 1024`, 1 << 10},
		{"maxNotice", maxNotice, "channel.js", `export const MAX_OUTPUT_BYTES = ([0-9_]+)`, 1},
		{"connectTimeout", connectTimeout.Milliseconds(), "ipc-core.js", `timeoutMs = ([0-9_]+)`, 1},
	} {
		raw, err := os.ReadFile(filepath.Join("..", "..", "integrations", "claude-code", "lib", c.file))
		if err != nil {
			t.Fatal(err)
		}
		match := regexp.MustCompile(c.pattern).FindSubmatch(raw)
		if match == nil {
			t.Errorf("%s: %q is not in %s", c.name, c.pattern, c.file)
			continue
		}
		n, err := strconv.ParseInt(strings.ReplaceAll(string(match[1]), "_", ""), 10, 64)
		if err != nil || n*c.unit != c.value {
			t.Errorf("%s: go=%d js=%d, %v", c.name, c.value, n*c.unit, err)
		}
	}
}
