package local

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"syscall"
	"unicode/utf8"
)

// The trust rules of integrations/shared/trust.js: a directory is walked name by name from the root, and each directory is
// judged before a name below it is trusted. A link is followed only from a directory that already passed.

const maxLinkHops = 8

var errUntrusted = errors.New("the path is not trusted")

// chain is a directory that passed, with every directory on the way to it.
type chain struct {
	spelled, real string
	judged        []place
}

type place struct {
	path string
	info fs.FileInfo
}

func ownedBy(info fs.FileInfo, uids ...int) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return false
	}
	return slices.Contains(uids, int(stat.Uid))
}

// guarded reports that only the user or root can replace the names in a directory. A sticky directory such as /tmp counts.
func guarded(info fs.FileInfo, uid int) bool {
	return info.IsDir() && ownedBy(info, uid, 0) && (info.Mode().Perm()&0o022 == 0 || info.Mode()&fs.ModeSticky != 0)
}

func isLink(info fs.FileInfo) bool { return info.Mode()&fs.ModeSymlink != 0 }

func (c *chain) judge(path string, info fs.FileInfo, uid int) error {
	if !guarded(info, uid) {
		return errUntrusted
	}
	c.judged = append(c.judged, place{path, info})
	c.real = path
	return nil
}

// checkedChain also refuses a directory whose own name is a link.
func checkedChain(directory string, uid int) (*chain, error) {
	if info, err := os.Lstat(trimDirSuffix(directory)); err == nil && isLink(info) {
		return nil, errUntrusted
	}
	return walkedChain(directory, uid)
}

func walkedChain(directory string, uid int) (*chain, error) {
	c := &chain{spelled: trimDirSuffix(directory)}
	// RuneError finds a literal U+FFFD too. Node refuses both, because it cannot tell them apart.
	if !filepath.IsAbs(c.spelled) || strings.ContainsRune(c.spelled, utf8.RuneError) {
		return nil, errUntrusted
	}
	root, err := os.Lstat("/")
	if err != nil {
		return nil, err
	}
	if err := c.judge("/", root, uid); err != nil {
		return nil, err
	}
	names := strings.Split(c.spelled, "/")
	for hops := 0; len(names) > 0; {
		name := names[0]
		names = names[1:]
		if name == "" || name == "." {
			continue
		}
		if name == ".." {
			c.real = filepath.Dir(c.real)
			continue
		}
		next := filepath.Join(c.real, name)
		info, err := os.Lstat(next)
		if err != nil {
			return nil, err
		}
		if !isLink(info) {
			if err := c.judge(next, info, uid); err != nil {
				return nil, err
			}
			continue
		}
		if hops++; hops > maxLinkHops || !ownedBy(info, uid, 0) {
			return nil, errUntrusted
		}
		target, err := os.Readlink(next)
		if err != nil {
			return nil, err
		}
		if target == "" || strings.ContainsRune(target, utf8.RuneError) {
			return nil, errUntrusted
		}
		names = append(strings.Split(target, "/"), names...)
		if filepath.IsAbs(target) {
			c.real = "/"
		}
	}
	if real, err := filepath.EvalSymlinks(c.spelled); err != nil {
		return nil, err
	} else if real != c.real {
		return nil, errUntrusted
	}
	return c, nil
}

// unchanged fails when a directory of the chain is not the one that was judged.
func (c *chain) unchanged() error {
	if info, err := os.Lstat(c.spelled); err != nil {
		return err
	} else if isLink(info) {
		return errUntrusted
	}
	if real, err := filepath.EvalSymlinks(c.spelled); err != nil {
		return err
	} else if real != c.real {
		return errUntrusted
	}
	for _, was := range c.judged {
		if info, err := os.Lstat(was.path); err != nil {
			return err
		} else if !info.IsDir() || !os.SameFile(info, was.info) {
			return errUntrusted
		}
	}
	return nil
}

// trimDirSuffix strips trailing "/" and "/." so lstat sees a symlink itself instead of following it.
func trimDirSuffix(dir string) string {
	for len(dir) > 1 {
		var next string
		switch {
		case strings.HasSuffix(dir, "/"):
			next = strings.TrimSuffix(dir, "/")
		case strings.HasSuffix(dir, "/."):
			next = strings.TrimSuffix(dir, "/.")
		default:
			return dir
		}
		if next == "" {
			return "/"
		}
		dir = next
	}
	return dir
}

// StateDirectory resolves the directory, which must not be a symlink itself and which nobody else can replace. Node uses
// only the resolved path: for the socket, for the limit of its length and in the setup hash. The mode is the only access
// control that the socket has.
func StateDirectory(directory string) (string, error) {
	uid := os.Geteuid()
	c, err := checkedChain(directory, uid)
	if err != nil {
		return "", err
	}
	info, err := os.Lstat(c.real)
	if err != nil {
		return "", err
	}
	if !info.IsDir() || !ownedBy(info, uid) || info.Mode().Perm() != 0o700 {
		return "", errors.New("not a private directory")
	}
	return c.real, nil
}

// TempDirectory resolves a temp directory in which nobody else can replace the names of the user. It can be a link itself, as
// /tmp is on macOS.
func TempDirectory(directory string) (string, error) {
	c, err := walkedChain(directory, os.Geteuid())
	if err != nil {
		return "", err
	}
	return c.real, nil
}

// TrustedSocket returns the path to connect to: a socket of the user itself, not a symlink to one, in a directory that
// passes the walk. A path that does not exist gives an error that matches fs.ErrNotExist.
func TrustedSocket(path string) (string, error) {
	uid := os.Geteuid()
	directory, name := filepath.Split(path)
	c, err := checkedChain(directory, uid)
	if err != nil {
		return "", err
	}
	target := filepath.Join(c.real, name)
	info, err := os.Lstat(target)
	if err != nil {
		return "", err
	}
	if err := c.unchanged(); err != nil {
		return "", err
	}
	if info.Mode()&fs.ModeSocket == 0 || !ownedBy(info, uid) {
		return "", errUntrusted
	}
	return target, nil
}
