package worker

import (
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
)

// addEntry adds one entry to the access list of a path and proves that it is there. /bin/chmod, because one of GNU
// coreutils that comes first in PATH has no +a.
func addEntry(t *testing.T, path, entry string) {
	t.Helper()
	if output, err := exec.Command("/bin/chmod", "+a", entry, path).CombinedOutput(); err != nil {
		t.Fatalf("%v\n%s", err, output)
	}
	t.Cleanup(func() { removeEntries(path) })
	shown := "group:everyone " + strings.Fields(entry)[1]
	if output, err := exec.Command("/bin/ls", "-lde", path).Output(); err != nil || !strings.Contains(string(output), shown) {
		t.Fatalf("no entry %q: %v\n%s", shown, err, output)
	}
}

func removeEntries(path string) error { return exec.Command("/bin/chmod", "-N", path).Run() }

// The mode of the file stays 0600 and that of the directory 0700.
func TestRecordWithAccessList(t *testing.T) {
	directory := privateDirectory(t)
	addEntry(t, directory, "everyone deny delete")
	created, err := prepareRecord(directory, "native", boot, origin)
	if err != nil {
		t.Fatalf("a directory with a denial: %v", err)
	}
	path := filepath.Join(directory, boot+".json")
	addEntry(t, path, "everyone deny delete")
	if again, err := prepareRecord(directory, "native", boot, origin); err != nil || again != created {
		t.Errorf("a record with a denial: %v", err)
	}

	addEntry(t, path, "everyone allow read")
	_, err = prepareRecord(directory, "native", boot, origin)
	wantError(t, "a record that a list opens", err, codeError("BINDING_FILE_UNSAFE"))
	if err := removeEntries(path); err != nil {
		t.Fatal(err)
	}

	addEntry(t, directory, "everyone allow read")
	_, err = prepareRecord(directory, "native", boot, origin)
	wantError(t, "a directory that a list opens", err, codeError("BINDING_FILE_UNSAFE"))
	discardRecord(directory, boot)
	if _, err := os.Lstat(path); err != nil {
		t.Errorf("a refused directory was changed: %v", err)
	}
	if err := removeEntries(directory); err != nil {
		t.Fatal(err)
	}
	if again, err := prepareRecord(directory, "native", boot, origin); err != nil || again != created {
		t.Errorf("after the repair: %v", err)
	}
}

func TestSweepCursorWithAccessList(t *testing.T) {
	directory := privateDirectory(t)
	path := filepath.Join(directory, sweepCursor)
	put(t, path, "c\n", 0o600, 0)
	root, err := openDirectory(directory)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	equal(t, "private cursor", readSweepCursor(root), "c")
	addEntry(t, path, "everyone allow read")
	equal(t, "cursor that a list opens", readSweepCursor(root), "")
}
