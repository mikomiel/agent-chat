package local

import (
	"fmt"
	"maps"
	"os"
	"syscall"
)

// Package is a harness package whose receiver this program can be. The zero value is ClaudeCode.
type Package int

const (
	ClaudeCode Package = iota
	Antigravity
)

// packages has what differs between the packages on the host.
var packages = [...]struct {
	harness  string // the name that a session joins as
	prefix   string // of the names of the socket, its lock and its pointer
	variable string // names the config file
	fields   map[string]field
}{
	ClaudeCode:  {"claude", "claude-", "AGENT_CHAT_CLAUDE_CONFIG", fields},
	Antigravity: {"antigravity", "antigravity-", "AGENT_CHAT_ANTIGRAVITY_CONFIG", antigravityFields()},
}

func antigravityFields() map[string]field {
	own := maps.Clone(fields)
	delete(own, "idleWakeHoldSeconds")
	delete(own, "mcpSessionArgument")
	own["idleWake"] = field{false, boolean}
	own["idleWaiterMaxDisconnectedSeconds"] = field{false, integerFrom(0)}
	return own
}

// Harness is the name that a session of the package joins as.
func (p Package) Harness() string { return packages[p].harness }

// ConfigIdentity (integrations/antigravity/lib/latch.js) says which file the config is, not what it holds: each write gives
// another one, also a write of the same content. It is "" without a file. The hooks compare it, so it must be the same text.
func (p Package) ConfigIdentity() string {
	info, err := os.Lstat(os.Getenv(packages[p].variable))
	if err != nil {
		return ""
	}
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return ""
	}
	return digest(fmt.Appendf(nil, "%d:%d:%d:%d", stat.Dev, stat.Ino, stat.Size, changeTime(stat)))[:16]
}
