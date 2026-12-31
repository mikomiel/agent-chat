package local

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// The programs of the system, because a chmod of GNU coreutils that comes first in PATH has no +a.
func system(t *testing.T, name string, arguments ...string) string {
	t.Helper()
	output, err := exec.Command(name, arguments...).CombinedOutput()
	if err != nil {
		t.Fatalf("%s: %v\n%s", name, err, output)
	}
	return string(output)
}

// allow adds one entry and proves that it is there. It goes at the end, because a denied delete also stops the clean-up.
func allow(t *testing.T, path, entry, shown string) {
	t.Helper()
	system(t, "/bin/chmod", "+a", entry, path)
	t.Cleanup(func() { exec.Command("/bin/chmod", "-N", path).Run() })
	wantEntry(t, path, shown)
}

func wantEntry(t *testing.T, path, shown string) {
	t.Helper()
	if listing := system(t, "/bin/ls", "-lde", path); !strings.Contains(listing, shown) {
		t.Fatalf("no entry %q in\n%s", shown, listing)
	}
}

func checkPath(t *testing.T, path string) error {
	t.Helper()
	file, err := os.Open(path)
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	return CheckAccess(file)
}

func TestRealAccessLists(t *testing.T) {
	parent := t.TempDir()
	directory, file := filepath.Join(parent, "state"), filepath.Join(parent, "chat.json")
	if err := errors.Join(os.Mkdir(directory, 0o700), os.WriteFile(file, []byte("{}"), 0o600)); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{directory, file} {
		if err := checkPath(t, path); err != nil {
			t.Errorf("no list: %v", err)
		}
		allow(t, path, "everyone deny delete", "group:everyone deny delete") // as on each home directory
		if err := checkPath(t, path); err != nil {
			t.Errorf("a denial: %v", err)
		}
		allow(t, path, "everyone allow read", "group:everyone allow")
		if err := checkPath(t, path); err != errAccessListAllows {
			t.Errorf("an entry that allows: %v", err)
		}
		system(t, "/bin/chmod", "-N", path)
		if err := checkPath(t, path); err != nil {
			t.Errorf("a removed list: %v", err)
		}
	}

	allow(t, directory, "everyone allow read,file_inherit", "file_inherit")
	child := filepath.Join(directory, "record")
	if err := os.WriteFile(child, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	wantEntry(t, child, "inherited allow")
	if err := checkPath(t, child); err != errAccessListAllows {
		t.Errorf("an inherited entry: %v", err)
	}
}

func TestVolumeThatIgnoresOwnership(t *testing.T) {
	parent := t.TempDir()
	image, volume := filepath.Join(parent, "volume.dmg"), filepath.Join(parent, "volume")
	if err := os.Mkdir(volume, 0o700); err != nil {
		t.Fatal(err)
	}
	system(t, "/usr/bin/hdiutil", "create", "-size", "16m", "-fs", "HFS+", "-volname", "synthetic", image)
	system(t, "/usr/bin/hdiutil", "attach", "-nobrowse", "-owners", "off", "-mountpoint", volume, image)
	t.Cleanup(func() { system(t, "/usr/bin/hdiutil", "detach", "-force", volume) })
	path := filepath.Join(volume, "chat.json")
	if err := os.WriteFile(path, []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := CheckConfigFile(path); !errors.Is(err, errOwnershipIgnored) {
		t.Errorf("a volume without owners: %v", err)
	}
}

func TestAccessListOfClosedFile(t *testing.T) {
	file, err := os.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	file.Close()
	if err := CheckAccess(file); err != errAccessListUnreadable {
		t.Errorf("a closed file: %v", err)
	}
}

func TestConfigFileWithAccessList(t *testing.T) {
	path := filepath.Join(t.TempDir(), "chat.json")
	if err := os.WriteFile(path, []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := CheckConfigFile(path); err != nil {
		t.Fatal(err)
	}
	allow(t, path, "everyone allow read", "group:everyone allow read")
	if err := CheckConfigFile(path); !errors.Is(err, errAccessListAllows) {
		t.Errorf("an entry that allows: %v", err)
	}
	if _, err := readPrivate(path); !errors.Is(err, errAccessListAllows) {
		t.Errorf("a read: %v", err)
	}
}
