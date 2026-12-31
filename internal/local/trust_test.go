package local

import (
	"errors"
	"io/fs"
	"net"
	"os"
	"path/filepath"
	"runtime"
	"strconv"
	"testing"
	"unicode/utf8"
)

// shortDirectory exists because the path of t.TempDir can exceed the limit of a socket path.
func shortDirectory(t *testing.T) string {
	t.Helper()
	directory, err := os.MkdirTemp("/tmp", "acw-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { os.RemoveAll(directory) })
	return directory
}

// A temp directory can be a link, and other users can write to it when it is sticky.
func TestTempDirectory(t *testing.T) {
	directory, err := filepath.EvalSymlinks(shortDirectory(t))
	if err != nil {
		t.Fatal(err)
	}
	shared, open, link := filepath.Join(directory, "shared"), filepath.Join(directory, "open"), filepath.Join(directory, "link")
	if err := errors.Join(
		os.Mkdir(shared, 0o700), os.Chmod(shared, 0o777|fs.ModeSticky),
		os.Mkdir(open, 0o700), os.Chmod(open, 0o777), os.Mkdir(filepath.Join(open, "t"), 0o700),
		os.Symlink(shared, link), os.Symlink(open, link+"2"),
	); err != nil {
		t.Fatal(err)
	}
	for _, spelled := range []string{shared, shared + "/", link, link + "/."} {
		if got, err := TempDirectory(spelled); err != nil || got != shared {
			t.Errorf("%s: got %q, %v", spelled, got, err)
		}
	}
	for _, refused := range []string{"", "t", open, open + "/t", link + "2", filepath.Join(directory, "missing")} {
		if got, err := TempDirectory(refused); err == nil {
			t.Errorf("%s: got %q", refused, got)
		}
	}
}

func TestStateDirectory(t *testing.T) {
	directory, err := filepath.EvalSymlinks(shortDirectory(t))
	if err != nil {
		t.Fatal(err)
	}
	link := filepath.Join(directory, "link")
	if err := os.Symlink(directory, link); err != nil {
		t.Fatal(err)
	}
	state := filepath.Join(directory, "s")
	if err := os.Mkdir(state, 0o700); err != nil {
		t.Fatal(err)
	}
	for _, spelled := range []string{state, state + "/", directory + "//s/.", link + "/s", link + "/link/s/"} {
		if got, err := StateDirectory(spelled); err != nil || got != state {
			t.Errorf("%s: got %q, %v, want %q", spelled, got, err, state)
		}
	}
	open := filepath.Join(directory, "open")
	if err := os.Mkdir(open, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(open, 0o750); err != nil {
		t.Fatal(err)
	}
	for _, refused := range []string{
		link, link + "/", link + "/.", link + "///", link + "/./.",
		open, link + "/open", filepath.Join(directory, "missing"),
	} {
		if got, err := StateDirectory(refused); err == nil {
			t.Errorf("%s: got %q", refused, got)
		}
	}
}

// tree makes a resolved root with the directory a/s in it.
func tree(t *testing.T) (root, state string) {
	t.Helper()
	root, err := filepath.EvalSymlinks(shortDirectory(t))
	if err != nil {
		t.Fatal(err)
	}
	state = filepath.Join(root, "a", "s")
	if err := os.MkdirAll(state, 0o700); err != nil {
		t.Fatal(err)
	}
	return root, state
}

func do(t *testing.T, errs ...error) {
	t.Helper()
	if err := errors.Join(errs...); err != nil {
		t.Fatal(err)
	}
}

func TestStateDirectoryJudgesTheWay(t *testing.T) {
	for _, c := range []struct {
		name string
		mode fs.FileMode // of the parent directory
		want bool
	}{
		{"private", 0o700, true},
		{"readable", 0o755, true},
		{"group-writable", 0o775, false},
		{"world-writable", 0o707, false},
		{"sticky as /tmp", 0o777 | fs.ModeSticky, true},
	} {
		root, state := tree(t)
		do(t, os.Chmod(filepath.Dir(state), c.mode))
		if got, err := StateDirectory(state); (err == nil) != c.want || c.want && got != state {
			t.Errorf("%s: got %q, %v", c.name, got, err)
		}
		// A link is judged by the directory that holds it, not only by where it ends.
		alias := filepath.Join(root, "a", "alias")
		other := filepath.Join(root, "b", "s")
		do(t, os.MkdirAll(other, 0o700), os.Symlink(filepath.Join(root, "b"), alias))
		if got, err := StateDirectory(alias + "/s"); (err == nil) != c.want || c.want && got != other {
			t.Errorf("%s, through a link: got %q, %v", c.name, got, err)
		}
	}
}

func TestStateDirectoryCountsLinks(t *testing.T) {
	root, state := tree(t)
	next := "a"
	for i := range 9 {
		name := "l" + strconv.Itoa(i+1)
		do(t, os.Symlink(next, filepath.Join(root, name)))
		next = name
	}
	do(t, os.Symlink("loop", filepath.Join(root, "loop")))
	if got, err := StateDirectory(root + "/l8/s"); err != nil || got != state {
		t.Errorf("8 links: got %q, %v", got, err)
	}
	for _, refused := range []string{"/l9/s", "/loop/s"} {
		if got, err := StateDirectory(root + refused); err == nil {
			t.Errorf("%s: got %q, %v", refused, got, err)
		}
	}
}

// Node cannot tell U+FFFD from a name that is not UTF-8.
func TestStateDirectoryRefusesReplacementCharacter(t *testing.T) {
	for _, name := range []string{"\ufffd", "\xff"} {
		t.Run(strconv.QuoteToASCII(name), func(t *testing.T) {
			if runtime.GOOS == "darwin" && !utf8.ValidString(name) {
				t.Skip("the file system of macOS takes only names in UTF-8")
			}
			root, _ := tree(t)
			directory := filepath.Join(root, name)
			do(t, os.Mkdir(directory, 0o700), os.Symlink(name, filepath.Join(root, "to"+name)))
			link := filepath.Join(root, "link")
			do(t, os.Mkdir(filepath.Join(directory, "s"), 0o700), os.Symlink(name, link))
			for _, spelled := range []string{directory, link + "/s"} {
				if got, err := StateDirectory(spelled); !errors.Is(err, errUntrusted) {
					t.Errorf("%q: got %q, %v", spelled, got, err)
				}
			}
		})
	}
}

// The walk judges for a user id, because a test cannot give a file away unless it runs as root.
func TestForeignOwner(t *testing.T) {
	_, state := tree(t)
	owner := os.Geteuid()
	if owner == 0 { // root's own directories count for every user
		owner = 1
		do(t, os.Lchown(filepath.Dir(state), owner, -1))
	}
	if _, err := checkedChain(state, owner); err != nil {
		t.Errorf("the owner: %v", err)
	}
	if _, err := checkedChain(state, owner+1); !errors.Is(err, errUntrusted) {
		t.Errorf("another user: %v", err)
	}
}

func TestSwappedDirectory(t *testing.T) {
	for _, level := range []string{"a", "a/s"} {
		root, state := tree(t)
		c, err := checkedChain(state, os.Geteuid())
		do(t, err, c.unchanged())
		swapped := filepath.Join(root, level)
		do(t, os.Rename(swapped, filepath.Join(root, "old")), os.MkdirAll(state, 0o700))
		if err := c.unchanged(); !errors.Is(err, errUntrusted) {
			t.Errorf("%s: got %v", level, err)
		}
	}
}

func TestTrustedSocket(t *testing.T) {
	_, state := tree(t)
	path := filepath.Join(state, "s.sock")
	if _, err := TrustedSocket(path); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("no socket: got %v", err)
	}
	listener, err := net.Listen("unix", path)
	do(t, err)
	defer listener.Close()
	if got, err := TrustedSocket(path); err != nil || got != path {
		t.Errorf("got %q, %v", got, err)
	}
	link, file := filepath.Join(state, "link"), filepath.Join(state, "file")
	do(t, os.Symlink(path, link), os.WriteFile(file, nil, 0o600))
	for _, refused := range []string{link, file, path + "/", state} {
		if got, err := TrustedSocket(refused); err == nil {
			t.Errorf("%s: got %q", refused, got)
		}
	}
	if os.Geteuid() == 0 {
		do(t, os.Lchown(path, 1, -1))
		if got, err := TrustedSocket(path); !errors.Is(err, errUntrusted) {
			t.Errorf("a foreign socket: got %q, %v", got, err)
		}
	}
}
