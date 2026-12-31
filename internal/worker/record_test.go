package worker

import (
	"encoding/json/v2"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"testing"
	"time"
)

const origin = "https://chat.test"

func privateDirectory(t *testing.T) string {
	t.Helper()
	directory := t.TempDir()
	if err := os.Chmod(directory, 0o700); err != nil {
		t.Fatal(err)
	}
	return directory
}

// put writes a file with exactly this mode that was last touched this long ago.
func put(t *testing.T, path, content string, mode fs.FileMode, age time.Duration) {
	t.Helper()
	touched := time.Now().Add(-age)
	err := errors.Join(os.WriteFile(path, []byte(content), 0o600), os.Chmod(path, mode), os.Chtimes(path, touched, touched))
	if err != nil {
		t.Fatal(err)
	}
}

func exists(path string) bool {
	_, err := os.Lstat(path)
	return err == nil
}

func modified(t *testing.T, path string) time.Time {
	t.Helper()
	info, err := os.Lstat(path)
	if err != nil {
		t.Fatal(err)
	}
	return info.ModTime()
}

// As json.dump of agent_chat.instance_file writes it.
const pythonRecord = `{"native_session_id": "za\u017c \ud83d\ude00", "boot_id": "` + boot + `", "token": "` + token +
	`", "server_origin": "` + origin + `"}`

const pythonNative = "za\u017c \U0001f600"

func TestPrepareCreatesOneSecret(t *testing.T) {
	directory := privateDirectory(t)
	created, err := prepareRecord(directory, pythonNative, strings.ToUpper(boot), origin)
	if err != nil {
		t.Fatal(err)
	}
	if !hex64Pattern.MatchString(created.Token) || created.BootID != boot {
		t.Errorf("a malformed record for %q", created.BootID)
	}
	path := filepath.Join(directory, boot+".json")
	info, err := os.Stat(path)
	if err != nil || info.Mode() != 0o600 {
		t.Fatalf("mode %v, %v", info.Mode(), err)
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var fields map[string]string
	if err := json.Unmarshal(raw, &fields); err != nil {
		t.Fatal(err)
	}
	if len(fields) != 4 || fields["native_session_id"] != pythonNative || fields["boot_id"] != boot ||
		fields["token"] != created.Token || fields["server_origin"] != origin {
		t.Error("the file does not hold the record")
	}
	if again, err := prepareRecord(directory, pythonNative, boot, origin); err != nil || again != created {
		t.Errorf("a retry did not get the same record: %v", err)
	}
}

// A disk that is full for a moment. What was written goes, or the retry with the same identifier would refuse it for good.
func TestPrepareRemovesPartOfRecord(t *testing.T) {
	directory := os.Getenv("TEST_FULL_DISK")
	if directory == "" { // the limit counts for a whole process, so this one gets its own
		command := exec.CommandContext(t.Context(), os.Args[0], "-test.run=^TestPrepareRemovesPartOfRecord$")
		command.Env = append(os.Environ(), "TEST_FULL_DISK="+privateDirectory(t))
		if output, err := command.CombinedOutput(); err != nil {
			t.Fatalf("%v\n%s", err, output)
		}
		return
	}
	signal.Ignore(syscall.SIGXFSZ)
	var limit syscall.Rlimit
	if err := syscall.Getrlimit(syscall.RLIMIT_FSIZE, &limit); err != nil {
		t.Fatal(err)
	}
	full := limit
	full.Cur = 100
	if err := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &full); err != nil {
		t.Fatal(err)
	}
	_, err := prepareRecord(directory, "native", boot, origin)
	equal(t, "full disk", codeOf(err), "REQUEST_UNCERTAIN")
	if exists(filepath.Join(directory, boot+".json")) {
		t.Error("a part of the record stays")
	}
	if err := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &limit); err != nil {
		t.Fatal(err)
	}
	created, err := prepareRecord(directory, "native", boot, origin)
	if err != nil {
		t.Fatalf("the retry: %v", err)
	}
	// A record that was there before the call is never removed.
	full.Cur = 0
	if err := syscall.Setrlimit(syscall.RLIMIT_FSIZE, &full); err != nil {
		t.Fatal(err)
	}
	if again, err := prepareRecord(directory, "native", boot, origin); err != nil || again != created {
		t.Errorf("a retry with a whole record: %v", err)
	}
}

func TestPrepareAnswers(t *testing.T) {
	uncertain := errors.New("a failure without a code")
	valid := func(mode fs.FileMode, age time.Duration) func(*testing.T, string) {
		return func(t *testing.T, path string) { put(t, path, pythonRecord, mode, age) }
	}
	for _, c := range []struct {
		name  string
		setup func(t *testing.T, path string)
		want  error
	}{
		{"a record of Python", valid(0o600, 0), nil},
		{"younger than half the limit", valid(0o600, sweepStale/2-time.Minute), nil},
		{"older than half the limit", valid(0o600, sweepStale/2+time.Minute), codeError("STALE_INSTANCE")},
		{"stale", valid(0o600, sweepStale+time.Minute), codeError("STALE_INSTANCE")},
		{"readable by others", valid(0o644, 0), codeError("BINDING_FILE_UNSAFE")},
		{"not writable", valid(0o400, 0), codeError("BINDING_FILE_UNSAFE")},
		{"special bit", valid(0o600|fs.ModeSetuid, 0), codeError("BINDING_FILE_UNSAFE")},
		{"second link", func(t *testing.T, path string) {
			valid(0o600, 0)(t, path)
			if err := os.Link(path, path+".other"); err != nil {
				t.Fatal(err)
			}
		}, codeError("BINDING_FILE_UNSAFE")},
		{"FIFO", func(t *testing.T, path string) {
			if err := syscall.Mkfifo(path, 0o600); err != nil {
				t.Fatal(err)
			}
		}, codeError("BINDING_FILE_UNSAFE")},
		{"link to a record in the directory", func(t *testing.T, path string) {
			valid(0o600, 0)(t, path+".other")
			if err := os.Symlink(filepath.Base(path)+".other", path); err != nil {
				t.Fatal(err)
			}
		}, uncertain},
		{"dangling link", func(t *testing.T, path string) {
			if err := os.Symlink("gone", path); err != nil {
				t.Fatal(err)
			}
		}, uncertain},
		{"partial", func(t *testing.T, path string) { put(t, path, pythonRecord[:40], 0o600, 0) }, codeError("BINDING_FILE_INVALID")},
		{"of another session", func(t *testing.T, path string) {
			put(t, path, strings.Replace(pythonRecord, "za", "zb", 1), 0o600, 0)
		}, codeError("BINDING_FILE_CONFLICT")},
		{"of another origin", func(t *testing.T, path string) {
			put(t, path, strings.Replace(pythonRecord, "chat.test", "b.test", 1), 0o600, 0)
		}, codeError("BINDING_FILE_CONFLICT")},
	} {
		t.Run(c.name, func(t *testing.T) {
			directory := privateDirectory(t)
			path := filepath.Join(directory, boot+".json")
			c.setup(t, path)
			before := modified(t, path)
			found, err := prepareRecord(directory, pythonNative, boot, origin)
			code, coded := errors.AsType[codeError](err)
			switch {
			case c.want == nil:
				if err != nil || found != (record{pythonNative, boot, token, origin}) {
					t.Fatalf("the record was not used: %v", err)
				}
				if time.Since(modified(t, path)) > time.Minute {
					t.Error("the record was not refreshed")
				}
			case c.want == uncertain:
				if err == nil || coded {
					t.Fatalf("got %v, want a failure without a code", err)
				}
			case !coded || code != c.want:
				t.Fatalf("got %v, want %v", err, c.want)
			}
			// A refusal that refreshed the record would let the next try accept it.
			if c.want != nil && modified(t, path) != before {
				t.Error("a refused record was touched")
			}
		})
	}
}

func TestPrepareRefusesBeforeItWrites(t *testing.T) {
	directory := privateDirectory(t)
	if err := os.Symlink(directory, directory+"-link"); err != nil {
		t.Fatal(err)
	}
	open := filepath.Join(directory, "open")
	if err := errors.Join(os.Mkdir(open, 0o700), os.Chmod(open, 0o750)); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct{ name, directory, native, boot, origin, want string }{
		{"origin", directory, "n", boot, "http://chat.test", "INVALID_ORIGIN"},
		{"native ID", directory, "a\nb", boot, origin, "INVALID_REQUEST"},
		{"boot ID", directory, "n", "../" + boot, origin, "INVALID_REQUEST"},
		{"directory mode", open, "n", boot, origin, "BINDING_FILE_UNSAFE"},
		{"directory link", directory + "-link", "n", boot, origin, ""},
		{"directory link with a slash", directory + "-link/", "n", boot, origin, ""},
		{"no directory", directory + "/none", "n", boot, origin, ""},
	} {
		_, err := prepareRecord(c.directory, c.native, c.boot, c.origin)
		if code, _ := errors.AsType[codeError](err); err == nil || string(code) != c.want {
			t.Errorf("%s: got %v, want %q", c.name, err, c.want)
		}
	}
	if exists(filepath.Join(directory, boot+".json")) || exists(filepath.Join(open, boot+".json")) {
		t.Error("a refused join left a record")
	}
}

func TestRecordRemovedWhileOpen(t *testing.T) {
	directory := privateDirectory(t)
	path := filepath.Join(directory, boot+".json")
	put(t, path, pythonRecord, 0o600, 0)
	root, err := openDirectory(directory)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	file, _, err := openFile(root, boot+".json")
	if err != nil {
		t.Fatal(err)
	}
	defer file.Close()
	// Another file with the same name must not stand in for the one that is open.
	put(t, path+".new", pythonRecord, 0o600, 0)
	if err := os.Rename(path+".new", path); err != nil {
		t.Fatal(err)
	}
	info, err := file.Stat()
	if err != nil {
		t.Fatal(err)
	}
	if _, err := readRecord(file, info, boot+".json"); !errors.Is(err, fs.ErrNotExist) {
		t.Errorf("readRecord: %v, want a missing file", err)
	}
	if err := adoptRecord(file); !errors.Is(err, codeError("STALE_INSTANCE")) {
		t.Errorf("adoptRecord: %v, want STALE_INSTANCE", err)
	}
}

func TestParseRecord(t *testing.T) {
	change := func(old, new string) string { return strings.Replace(pythonRecord, old, new, 1) }
	for _, c := range []struct{ name, content, want string }{
		{"of Python", pythonRecord, ""},
		{"compact", `{"boot_id":"` + boot + `","native_session_id":"n","server_origin":"` + origin + `","token":"` + token + `"}`, ""},
		{"boot ID without hyphens", change(boot, strings.ReplaceAll(boot, "-", "")), ""},
		{"the last of two equal names", change("{", `{"token": "x", `), ""},
		{"4096 bytes", pythonRecord + strings.Repeat(" ", maxRecord-len(pythonRecord)), ""},
		{"4097 bytes", pythonRecord + strings.Repeat(" ", maxRecord+1-len(pythonRecord)), "BINDING_FILE_INVALID"},
		{"more fields", change("{", `{"x": "", `), "BINDING_FILE_INVALID"},
		{"a name in upper case", change(`"token"`, `"TOKEN"`), "BINDING_FILE_INVALID"},
		{"null", change(`"`+token+`"`, "null"), "BINDING_FILE_INVALID"},
		{"null document", "null", "BINDING_FILE_INVALID"},
		{"list", "[]", "BINDING_FILE_INVALID"},
		{"text after it", pythonRecord + "x", "BINDING_FILE_INVALID"},
		{"lone surrogate", change(`\ude00`, ""), "BINDING_FILE_INVALID"},
		{"not UTF-8", change("za", "\xff"), "BINDING_FILE_INVALID"},
		{"control character", change("za", `\n`), "BINDING_FILE_INVALID"},
		{"malformed token", change(token, token[1:]), "UNAUTHENTICATED"},
		{"other boot ID", change(boot, "1"+boot[1:]), "BINDING_FILE_CONFLICT"},
		{"origin", change("https", "http"), "INVALID_ORIGIN"},
	} {
		found, err := parseRecord([]byte(c.content), boot+".json")
		if c.want == "" {
			if err != nil || found.BootID != boot || found.Token != token {
				t.Errorf("%s: not accepted: %v", c.name, err)
			}
		} else if err != codeError(c.want) || found != (record{}) {
			t.Errorf("%s: got %v, want %s", c.name, err, c.want)
		}
	}
}

func FuzzParseRecord(f *testing.F) {
	f.Add([]byte(pythonRecord))
	f.Add([]byte(`{"token":null}`))
	f.Fuzz(func(t *testing.T, content []byte) {
		found, err := parseRecord(content, boot+".json")
		if err != nil {
			return
		}
		written, err := json.Marshal(found)
		if err != nil {
			t.Fatal(err)
		}
		if again, err := parseRecord(written, boot+".json"); err != nil || again != found {
			t.Errorf("%q does not survive a write: %v", content, err)
		}
	})
}

func TestTouchAndDiscard(t *testing.T) {
	directory := privateDirectory(t)
	path := filepath.Join(directory, boot+".json")
	target := filepath.Join(directory, "target")
	put(t, path, "{}", 0o600, 10*time.Minute)
	put(t, target, "x", 0o600, 10*time.Minute)
	touchRecord(directory, boot)
	if time.Since(modified(t, path)) > time.Minute {
		t.Error("the record was not touched")
	}
	discardRecord(directory, boot)
	if exists(path) {
		t.Error("the record is still there")
	}
	if err := os.Symlink("target", path); err != nil {
		t.Fatal(err)
	}
	touchRecord(directory, boot)
	if time.Since(modified(t, target)) < 9*time.Minute {
		t.Error("touch followed a link")
	}
	discardRecord(directory, boot)
	if exists(path) || !exists(target) {
		t.Error("discard must remove the link and not its target")
	}
	// Best effort: neither fails without a directory or a record.
	touchRecord(directory+"/none", boot)
	discardRecord(directory+"/none", boot)
	touchRecord(directory, boot)
	discardRecord(directory, boot)
}

func TestSweepRemovesOnlyStaleRecords(t *testing.T) {
	directory := privateDirectory(t)
	name := func(n int) string { return fmt.Sprintf("%08x%s.json", n, boot[8:]) }
	old := 10 * sweepStale
	keep := []string{boot + ".json", name(1), "notes.txt", strings.ToUpper(name(0xab)), boot, "link", name(4), name(5)}
	put(t, filepath.Join(directory, name(1)), "{}", 0o600, sweepStale-time.Minute)
	for _, other := range []string{keep[0], keep[2], keep[3], keep[4]} {
		put(t, filepath.Join(directory, other), "{}", 0o600, old)
	}
	put(t, filepath.Join(directory, "link"), "{}", 0o600, old)
	if err := os.Symlink("link", filepath.Join(directory, name(4))); err != nil {
		t.Fatal(err)
	}
	folder := filepath.Join(directory, name(5))
	touched := time.Now().Add(-old)
	if err := errors.Join(os.Mkdir(folder, 0o700), os.Chtimes(folder, touched, touched)); err != nil {
		t.Fatal(err)
	}
	put(t, filepath.Join(directory, name(2)), "{}", 0o600, sweepStale+time.Minute)
	put(t, filepath.Join(directory, name(3)), "not JSON", 0o644, old) // a sweep never reads the content
	sweepRecords(directory, boot)
	for _, other := range keep {
		if !exists(filepath.Join(directory, other)) {
			t.Errorf("%s was removed", other)
		}
	}
	if exists(filepath.Join(directory, name(2))) || exists(filepath.Join(directory, name(3))) {
		t.Error("a stale record is still there")
	}
}

func TestSweepIgnoresAnUnsafeDirectory(t *testing.T) {
	directory := privateDirectory(t)
	path := filepath.Join(directory, boot+".json")
	put(t, path, "{}", 0o600, 10*sweepStale)
	if err := os.Chmod(directory, 0o755); err != nil {
		t.Fatal(err)
	}
	sweepRecords(directory, "")
	if !exists(path) {
		t.Error("a sweep used a directory that is open to others")
	}
}

func TestSweepPages(t *testing.T) {
	directory := privateDirectory(t)
	fresh := func(n int) string { return fmt.Sprintf("%08x%s.json", n, boot[8:]) }
	for n := range sweepNames + 10 {
		put(t, filepath.Join(directory, fresh(n)), "{}", 0o600, 0)
	}
	stale := filepath.Join(directory, "ffffffff"+boot[8:]+".json")
	put(t, stale, "{}", 0o600, 10*sweepStale)
	cursor := filepath.Join(directory, sweepCursor)

	sweepRecords(directory, boot)
	raw, err := os.ReadFile(cursor)
	if err != nil || string(raw) != fresh(sweepNames-1)+"\n" {
		t.Fatalf("cursor %q, %v", raw, err)
	}
	if info, err := os.Stat(cursor); err != nil || info.Mode() != 0o600 {
		t.Errorf("cursor mode: %v, %v", info.Mode(), err)
	}
	if !exists(stale) {
		t.Fatal("the first page reached past its limit")
	}
	sweepRecords(directory, boot)
	if exists(stale) || exists(cursor) {
		t.Error("the second page must remove the stale record and the cursor")
	}
	if files, err := os.ReadDir(directory); err != nil || len(files) != sweepNames+10 {
		t.Errorf("%d files are left, %v", len(files), err)
	}
}

// A file name need not be UTF-8, and one that ends a page must not send the next sweep back to the start.
func TestSweepGoesOnAfterANameThatIsNotUTF8(t *testing.T) {
	if runtime.GOOS == "darwin" {
		t.Skip("the file system of macOS takes only names in UTF-8")
	}
	directory := privateDirectory(t)
	for n := range sweepNames - 1 {
		put(t, filepath.Join(directory, fmt.Sprintf("%08x%s.json", n, boot[8:])), "{}", 0o600, 0)
	}
	put(t, filepath.Join(directory, "1\xff"), "", 0o600, 0)
	stale := filepath.Join(directory, "ffffffff"+boot[8:]+".json")
	put(t, stale, "{}", 0o600, 10*sweepStale)
	sweepRecords(directory, boot)
	if !exists(stale) {
		t.Fatal("the first page reached past its limit")
	}
	sweepRecords(directory, boot)
	if exists(stale) {
		t.Error("the second sweep did not go on after the cursor")
	}
}

func TestSweepCursorIsChecked(t *testing.T) {
	name := boot + ".json"
	for _, c := range []struct {
		name, content string
		mode          fs.FileMode
		want          string
	}{
		{"of Python", name + "\n", 0o600, name},
		{"without a newline", name, 0o400, name},
		{"80 bytes", strings.Repeat("a", 80) + "\n", 0o600, strings.Repeat("a", 80)},
		{"81 bytes", strings.Repeat("a", 81) + "\n", 0o600, ""},
		{"too large", strings.Repeat("a", 1000), 0o600, ""},
		{"readable by others", name, 0o644, ""},
		{"path", "a/b\n", 0o600, ""},
		{"two lines", "a\nb\n", 0o600, ""},
		{"not UTF-8, as a file name can be", "\xff\xfe\n", 0o600, "\xff\xfe"},
		{"empty", "", 0o600, ""},
	} {
		directory := privateDirectory(t)
		put(t, filepath.Join(directory, sweepCursor), c.content, c.mode, 0)
		root, err := openDirectory(directory)
		if err != nil {
			t.Fatal(err)
		}
		if got := readSweepCursor(root); got != c.want {
			t.Errorf("%s: %q, want %q", c.name, got, c.want)
		}
		if err := errors.Join(os.Rename(filepath.Join(directory, sweepCursor), filepath.Join(directory, "target")),
			os.Symlink("target", filepath.Join(directory, sweepCursor))); err != nil {
			t.Fatal(err)
		}
		if got := readSweepCursor(root); got != "" {
			t.Errorf("%s: followed a link to %q", c.name, got)
		}
		root.Close()
	}
}

// The next sweep starts at the first name again when the cursor stands at the last one.
func TestSweepPageWraps(t *testing.T) {
	directory := privateDirectory(t)
	put(t, filepath.Join(directory, sweepCursor), "c\n", 0o600, 0)
	root, err := openDirectory(directory)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	if got := sweepPage(root, []string{"b", "c", "a"}); !slices.Equal(got, []string{"a", "b", "c"}) {
		t.Errorf("page %q", got)
	}
}
