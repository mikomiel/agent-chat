package local

import (
	"bytes"
	"context"
	"io"
	"net/url"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

const (
	repositoryLookupTimeout = 500 * time.Millisecond
	maxForgeHosts            = 32
)

var (
	repositoryPattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,40}(?:/[A-Za-z0-9_.-]{1,40}){0,3}/[A-Za-z0-9_.-]{1,80}$`)
	scpRemotePattern  = regexp.MustCompile(`^(?:[^/@:\s]+@)?([^/:\s]+):(.+)$`)
	forgeHostPattern  = regexp.MustCompile(`^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$`)
	forgeNames        = map[string]bool{"forgejo": true, "github": true, "gitlab": true}
	builtinForgeHosts = map[string]string{"github.com": "github", "gitlab.com": "gitlab"}
	unsafeForgeHosts  = map[string]bool{"__proto__": true, "constructor": true, "prototype": true}
)

func validForgeHost(host string) bool {
	return len(host) > 0 && len(host) <= 253 && forgeHostPattern.MatchString(host)
}

func validForgeHosts(value any) bool {
	members, ok := value.(map[string]any)
	if !ok || len(members) > maxForgeHosts {
		return false
	}
	for host, raw := range members {
		if unsafeForgeHosts[host] || !validForgeHost(host) {
			return false
		}
		forge, ok := raw.(string)
		if !ok || !forgeNames[forge] {
			return false
		}
	}
	return true
}

// RepositoriesForRemote maps one git remote URL to a forge-to-repositories map. An unmapped host, unsupported
// scheme or invalid repository path yields an empty map. The URL is never returned, so its userinfo cannot leak.
func RepositoriesForRemote(remote string, forgeHosts map[string]string) map[string][]string {
	host, path, ok := parseGitRemote(remote)
	if !ok {
		return map[string][]string{}
	}
	forge, ok := forgeForHost(host, forgeHosts)
	if !ok || !repositoryPattern.MatchString(path) {
		return map[string][]string{}
	}
	return map[string][]string{forge: {path}}
}

func parseGitRemote(remote string) (string, string, bool) {
	text := strings.TrimSpace(remote)
	if text == "" || strings.ContainsFunc(text, func(r rune) bool { return r <= 32 || r == 127 }) {
		return "", "", false
	}
	var host, path string
	if strings.Contains(text, "://") {
		parsed, err := url.Parse(text)
		if err != nil || parsed.Host == "" {
			return "", "", false
		}
		switch strings.ToLower(parsed.Scheme) {
		case "https", "http", "ssh":
		default:
			return "", "", false
		}
		host, path = strings.ToLower(parsed.Hostname()), parsed.Path
	} else {
		match := scpRemotePattern.FindStringSubmatch(text)
		if len(match) != 3 {
			return "", "", false
		}
		host, path = strings.ToLower(match[1]), match[2]
	}
	if host == "" {
		return "", "", false
	}
	path = strings.TrimLeft(path, "/")
	path = strings.TrimRight(path, "/")
	path = strings.TrimSuffix(path, ".git")
	path = strings.TrimRight(path, "/")
	if path == "" {
		return "", "", false
	}
	return host, path, true
}

func forgeForHost(host string, forgeHosts map[string]string) (string, bool) {
	host = strings.ToLower(host)
	if forge, ok := forgeHosts[host]; ok && forgeNames[forge] {
		return forge, true
	}
	forge, ok := builtinForgeHosts[host]
	return forge, ok
}

// RepositoriesForCwd reads the origin remote of the repository at cwd and maps it to its forge room. Every error,
// including a missing git directory or a timeout, yields an empty map; the remote URL never appears in an error.
func RepositoriesForCwd(cwd string, forgeHosts map[string]string) map[string][]string {
	if !filepath.IsAbs(cwd) {
		return map[string][]string{}
	}
	ctx, cancel := context.WithTimeout(context.Background(), repositoryLookupTimeout)
	defer cancel()
	command := exec.CommandContext(ctx, "git", "-C", cwd, "config", "--get", "remote.origin.url")
	var output bytes.Buffer
	command.Stdout = &output
	command.Stderr = io.Discard
	if err := command.Run(); err != nil {
		return map[string][]string{}
	}
	return RepositoriesForRemote(output.String(), forgeHosts)
}
