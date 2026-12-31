package worker

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"errors"
	"io"
	"io/fs"
	"os"
	"slices"
	"strings"
	"syscall"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

const (
	maxRecord = 4096
	// A record that no one touched for this long is an orphan: a live worker touches its record at every heartbeat.
	sweepStale = time.Hour
	// One sweep examines at most this many names, and leaves a cursor for the next one.
	sweepNames  = 200
	sweepCursor = ".sweep-cursor"
)

// record is the private file `<boot id>.json` that holds the secret of one instance. The command-line client
// and the stdio mode read and sweep the same files, so the fields, the modes and the checks are those of
// agent_chat.instance_file. It holds a credential: never format it into a message.
type record struct {
	NativeSessionID string `json:"native_session_id"`
	BootID          string `json:"boot_id"`
	Token           string `json:"token"`
	ServerOrigin    string `json:"server_origin"`
}

// ownership reports whether this user owns the file, and its number of links.
func ownership(info fs.FileInfo) (owned bool, links uint64) {
	stat, ok := info.Sys().(*syscall.Stat_t)
	if !ok {
		return false, 0
	}
	return int(stat.Uid) == os.Geteuid(), uint64(stat.Nlink)
}

// exactMode reports whether the permissions are these and no special bit is set.
func exactMode(info fs.FileInfo, mode fs.FileMode) bool {
	return info.Mode()&(fs.ModePerm|fs.ModeSetuid|fs.ModeSetgid|fs.ModeSticky) == mode
}

// openDirectory holds the private directory open, so that no later name can resolve elsewhere.
func openDirectory(path string) (*os.Root, error) {
	// With a trailing slash, lstat follows a link. "//" is a root of its own, as in plainPath.
	for len(path) > 1 && path != "//" && (strings.HasSuffix(path, "/") || strings.HasSuffix(path, "/.")) {
		path = strings.TrimSuffix(strings.TrimSuffix(path, "."), "/")
	}
	link, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !link.IsDir() {
		return nil, syscall.ENOTDIR
	}
	root, err := os.OpenRoot(path)
	if err != nil {
		return nil, err
	}
	info, err := root.Stat(".")
	if err == nil {
		if owned, _ := ownership(info); !owned || !exactMode(info, 0o700) || !os.SameFile(link, info) {
			err = codeError("BINDING_FILE_UNSAFE")
		} else if local.HasAccessLists {
			err = checkDirectoryList(root)
		}
	}
	if err != nil {
		return nil, errors.Join(err, root.Close())
	}
	return root, nil
}

// checkDirectoryList refuses a directory that an access list opens. New records can inherit from such a list.
func checkDirectoryList(root *os.Root) error {
	directory, err := root.Open(".")
	if err != nil {
		return err
	}
	defer directory.Close() // only read
	return checkList(directory)
}

func checkList(file *os.File) error {
	if local.CheckAccess(file) != nil {
		return codeError("BINDING_FILE_UNSAFE")
	}
	return nil
}

func syncDirectory(root *os.Root) error {
	directory, err := root.Open(".")
	if err != nil {
		return err
	}
	defer directory.Close() // only read
	return directory.Sync()
}

// openFile opens a file to read and never follows a link. os.Root alone follows one that stays in the directory, also
// with O_NOFOLLOW. O_NONBLOCK keeps a FIFO from blocking.
func openFile(root *os.Root, name string) (*os.File, fs.FileInfo, error) {
	link, err := root.Lstat(name)
	if err != nil {
		return nil, nil, err
	}
	if link.Mode()&(fs.ModeSymlink|fs.ModeDir) != 0 {
		return nil, nil, syscall.ELOOP
	}
	file, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, nil, err
	}
	info, err := file.Stat()
	if err == nil && !os.SameFile(link, info) {
		err = codeError("BINDING_FILE_UNSAFE")
	}
	if err != nil {
		return nil, nil, errors.Join(err, file.Close())
	}
	return file, info, nil
}

// readRecord takes the state that the file has since it was opened, and checks it before it reads the file.
func readRecord(file *os.File, info fs.FileInfo, name string) (record, error) {
	owned, links := ownership(info)
	if links == 0 {
		return record{}, fs.ErrNotExist // removed since it was opened: missing, not unsafe
	}
	if !info.Mode().IsRegular() || !owned || !exactMode(info, 0o600) || links != 1 {
		return record{}, codeError("BINDING_FILE_UNSAFE")
	}
	if err := checkList(file); err != nil {
		return record{}, err
	}
	content, err := io.ReadAll(io.LimitReader(file, maxRecord+1))
	if err != nil {
		return record{}, err
	}
	return parseRecord(content, name)
}

func parseRecord(content []byte, name string) (record, error) {
	// A pointer keeps null apart from the empty string.
	var data map[string]*string
	if len(content) > maxRecord || json.Unmarshal(content, &data, jsontext.AllowDuplicateNames(true)) != nil {
		return record{}, codeError("BINDING_FILE_INVALID")
	}
	native, boot, token, origin := data["native_session_id"], data["boot_id"], data["token"], data["server_origin"]
	if len(data) != 4 || native == nil || boot == nil || token == nil || origin == nil {
		return record{}, codeError("BINDING_FILE_INVALID")
	}
	if !hex64Pattern.MatchString(*token) {
		return record{}, codeError("UNAUTHENTICATED")
	}
	bootID, ok := parseUUID(*boot)
	if !ok || !validNativeSessionID(*native) {
		return record{}, codeError("BINDING_FILE_INVALID")
	}
	if name != bootID+".json" {
		return record{}, codeError("BINDING_FILE_CONFLICT")
	}
	if !validOrigin(*origin) {
		return record{}, codeError("INVALID_ORIGIN")
	}
	return record{*native, bootID, *token, *origin}, nil
}

// prepareRecord writes a new secret before its digest goes to the server. A retry of the same boot gets the secret
// that is already there, and must name the same session and origin. A file that is partial or unsafe is refused and
// never overwritten. A write that fails leaves no file, so that a full disk does not spoil the retry. STALE_INSTANCE means
// that a sweep may be removing the record: the caller must take a new boot.
func prepareRecord(directory, native, boot, origin string) (record, error) {
	if !validOrigin(origin) {
		return record{}, codeError("INVALID_ORIGIN")
	}
	bootID, ok := parseUUID(boot)
	if !ok || !validNativeSessionID(native) {
		return record{}, codeError("INVALID_REQUEST")
	}
	root, err := openDirectory(directory)
	if err != nil {
		return record{}, err
	}
	defer root.Close() // no data is pending on it
	name := bootID + ".json"
	file, err := root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if errors.Is(err, fs.ErrExist) {
		found, err := reuseRecord(root, name, native, origin)
		if errors.Is(err, fs.ErrNotExist) {
			err = codeError("STALE_INSTANCE")
		}
		return found, err
	}
	if err != nil {
		return record{}, err
	}
	secret := make([]byte, 32)
	rand.Read(secret) // never fails: it ends the process instead
	created := record{native, bootID, hex.EncodeToString(secret), origin}
	err = writePrivate(file, created)
	if err == nil {
		if err := file.Sync(); err != nil {
			return record{}, errors.Join(err, file.Close()) // the record is whole, and a retry reads it and syncs it again
		}
	}
	err = errors.Join(err, file.Close())
	if err == nil {
		err = syncDirectory(root)
	}
	if err != nil { // this call made the file, and nobody has its digest
		return record{}, errors.Join(err, root.Remove(name))
	}
	return created, nil
}

func writePrivate(file *os.File, created record) error {
	if err := file.Chmod(0o600); err != nil { // whatever the umask is
		return err
	}
	return json.MarshalWrite(file, created)
}

func reuseRecord(root *os.Root, name, native, origin string) (record, error) {
	file, info, err := openFile(root, name)
	if err != nil {
		return record{}, err
	}
	defer file.Close() // only read
	found, err := readRecord(file, info, name)
	if err != nil {
		return record{}, err
	}
	if found.NativeSessionID != native || found.ServerOrigin != origin {
		return record{}, codeError("BINDING_FILE_CONFLICT")
	}
	if err := errors.Join(file.Sync(), syncDirectory(root)); err != nil {
		return record{}, err
	}
	if err := adoptRecord(file); err != nil { // last, so that no slow step follows the check
		return record{}, err
	}
	return found, nil
}

// adoptRecord refreshes the record, or refuses it when a sweep may have read it as stale and be about to remove it.
// The order is fixed: a record that is refused first is not refreshed, or the next try would accept it, and the clock
// is read again after the refresh. `_adopt` in agent_chat/instance_file.py gives the reasons and the limits.
func adoptRecord(file *os.File) error {
	info, err := file.Stat()
	if err != nil {
		return err
	}
	touched := info.ModTime()
	if time.Since(touched) > sweepStale/2 {
		return codeError("STALE_INSTANCE")
	}
	if err := refresh(file); err != nil {
		return err
	}
	if info, err = file.Stat(); err != nil {
		return err
	}
	if _, links := ownership(info); time.Since(touched) > sweepStale/2 || links == 0 {
		return codeError("STALE_INSTANCE")
	}
	return nil
}

// refresh works on the open file, because its name can stand for another file by now.
func refresh(file *os.File) error {
	now := syscall.NsecToTimeval(time.Now().UnixNano())
	return syscall.Futimes(int(file.Fd()), []syscall.Timeval{now, now})
}

// touchRecord marks this instance's record as live. Best effort: a failure leaves the record older.
func touchRecord(directory, bootID string) {
	root, err := openDirectory(directory)
	if err != nil {
		return
	}
	defer root.Close()
	if file, _, err := openFile(root, bootID+".json"); err == nil {
		defer file.Close()
		refresh(file)
	}
}

// discardRecord drops the record of an instance that is over. Best effort: a failure leaves it for a sweep.
func discardRecord(directory, bootID string) {
	if root, err := openDirectory(directory); err == nil {
		defer root.Close()
		root.Remove(bootID + ".json")
	}
}

// sweepRecords removes the records of other instances that no one touched for an hour. It reads names and times, never
// a record. Best effort: whatever fails stays for the next sweep.
func sweepRecords(directory, ownBootID string) {
	root, err := openDirectory(directory)
	if err != nil {
		return
	}
	defer root.Close()
	list, err := root.Open(".")
	if err != nil {
		return
	}
	defer list.Close()
	names, err := list.Readdirnames(-1)
	if err != nil {
		return
	}
	for _, name := range sweepPage(root, names) {
		bootID, ok := strings.CutSuffix(name, ".json")
		if !ok || bootID == ownBootID || !canonicalUUID(bootID) {
			continue
		}
		info, err := root.Lstat(name)
		if err == nil && info.Mode().IsRegular() && time.Since(info.ModTime()) > sweepStale {
			root.Remove(name)
		}
	}
}

// sweepPage returns the names after the cursor in sorted order, at most sweepNames, and moves the cursor.
func sweepPage(root *os.Root, names []string) []string {
	slices.Sort(names)
	after := readSweepCursor(root)
	first, found := slices.BinarySearch(names, after)
	if found {
		first++
	}
	if first == len(names) {
		first = 0
	}
	page := names[first:min(first+sweepNames, len(names))]
	if len(page) == sweepNames {
		writeSweepCursor(root, page[sweepNames-1])
	} else if after != "" {
		root.Remove(sweepCursor)
	}
	return page
}

// readSweepCursor returns the empty string, the start of the list, for a cursor that is missing, unsafe or malformed.
// A file name is bytes, so a cursor that is not UTF-8 is valid.
func readSweepCursor(root *os.Root) string {
	file, info, err := openFile(root, sweepCursor)
	if err != nil {
		return ""
	}
	defer file.Close()
	owned, links := ownership(info)
	if !info.Mode().IsRegular() || !owned || info.Mode().Perm()&0o077 != 0 || links != 1 || checkList(file) != nil {
		return ""
	}
	raw, err := io.ReadAll(io.LimitReader(file, 129))
	cursor := strings.TrimSuffix(string(raw), "\n")
	if err != nil || len(cursor) > 80 || strings.ContainsAny(cursor, "/\x00\n") {
		return ""
	}
	return cursor
}

func writeSweepCursor(root *os.Root, name string) {
	temporary := sweepCursor + "." + rand.Text()
	file, err := root.OpenFile(temporary, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return
	}
	_, err = file.WriteString(name + "\n")
	if errors.Join(err, file.Chmod(0o600), file.Close()) != nil || root.Rename(temporary, sweepCursor) != nil {
		root.Remove(temporary)
	}
}
