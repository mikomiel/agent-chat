package worker

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"syscall"
	"time"
)

const (
	sweepStale = time.Hour
	sweepNames = 200
)

// record is the instance file that other local readers open: same fields, mode and checks as agent_chat.instance_file.
type record struct {
	NativeSessionID string `json:"native_session_id"`
	BootID          string `json:"boot_id"`
	Token           string `json:"token"`
	ServerOrigin    string `json:"server_origin"`
}

func owned(info fs.FileInfo, mode fs.FileMode) (*syscall.Stat_t, bool) {
	stat := info.Sys().(*syscall.Stat_t)
	return stat, int(stat.Uid) == os.Geteuid() && info.Mode()&(fs.ModePerm|fs.ModeSetuid|fs.ModeSetgid|fs.ModeSticky) == mode
}

// openDirectory pins the directory, so that later names cannot resolve elsewhere.
func openDirectory(path string) (*os.Root, error) {
	link, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	root, err := os.OpenRoot(path)
	if err != nil {
		return nil, err
	}
	info, err := root.Stat(".")
	if err == nil {
		if _, private := owned(info, 0o700); !private || !link.IsDir() || !os.SameFile(link, info) {
			err = fail("BINDING_FILE_UNSAFE")
		}
	}
	if err != nil {
		root.Close()
		return nil, err
	}
	return root, nil
}

func syncDirectory(root *os.Root) error {
	directory, err := root.Open(".")
	if err != nil {
		return err
	}
	defer directory.Close()
	return directory.Sync()
}

func readRecord(file *os.File, name string) (record, error) {
	info, err := file.Stat()
	if err != nil {
		return record{}, err
	}
	stat, private := owned(info, 0o600)
	if stat.Nlink == 0 {
		return record{}, fs.ErrNotExist
	}
	if !info.Mode().IsRegular() || !private || stat.Nlink != 1 {
		return record{}, fail("BINDING_FILE_UNSAFE")
	}
	data := make([]byte, 4097)
	size, _ := file.Read(data)
	fields, err := Decode(data[:size])
	if err != nil || size > 4096 || !exact(fields, "native_session_id", "boot_id", "token", "server_origin") {
		return record{}, fail("BINDING_FILE_INVALID")
	}
	var found record
	if json.Unmarshal(data[:size], &found) != nil || !validNative(found.NativeSessionID) {
		return record{}, fail("BINDING_FILE_INVALID")
	}
	if !tokenPattern.MatchString(found.Token) {
		return record{}, fail("UNAUTHENTICATED")
	}
	boot, ok := parseUUID(found.BootID)
	if !ok {
		return record{}, fail("BINDING_FILE_INVALID")
	}
	if name != boot+".json" {
		return record{}, fail("BINDING_FILE_CONFLICT")
	}
	if _, err := validOrigin(found.ServerOrigin); err != nil {
		return record{}, err
	}
	found.BootID = boot
	return found, nil
}

// prepareRecord creates the record before its digest is sent, or takes the one that an earlier try of this boot left.
func prepareRecord(directory, native, boot, origin, token string) (record, error) {
	root, err := openDirectory(directory)
	if err != nil {
		return record{}, err
	}
	defer root.Close()
	name := boot + ".json"
	file, err := root.OpenFile(name, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if errors.Is(err, fs.ErrExist) {
		return adoptRecord(root, name, native, origin)
	}
	if err != nil {
		return record{}, err
	}
	defer file.Close()
	created := record{native, boot, token, origin}
	data, err := json.Marshal(created)
	if err == nil {
		err = file.Chmod(0o600)
	}
	if err == nil {
		_, err = file.Write(data)
	}
	if err == nil {
		err = file.Sync()
	}
	if err == nil {
		err = syncDirectory(root)
	}
	return created, err
}

func adoptRecord(root *os.Root, name, native, origin string) (record, error) {
	if link, err := root.Lstat(name); err == nil && link.Mode()&fs.ModeSymlink != 0 {
		return record{}, syscall.ELOOP
	}
	file, err := root.OpenFile(name, os.O_RDONLY|syscall.O_NONBLOCK, 0)
	if err != nil {
		return record{}, staleIfGone(err)
	}
	defer file.Close()
	found, err := readRecord(file, name)
	if err != nil {
		return record{}, staleIfGone(err)
	}
	if found.NativeSessionID != native || found.ServerOrigin != origin {
		return record{}, fail("BINDING_FILE_CONFLICT")
	}
	if err := errors.Join(file.Sync(), syncDirectory(root)); err != nil {
		return record{}, err
	}
	// A sibling's sweep may be about to unlink an old record: check the age, refresh, then read the clock again. The
	// order is fixed, and nothing slow may follow it (agent_chat.instance_file._adopt has the reasons).
	info, err := file.Stat()
	if err != nil {
		return record{}, err
	}
	touched := info.ModTime()
	if time.Since(touched) > sweepStale/2 {
		return record{}, fail("STALE_INSTANCE")
	}
	now := syscall.NsecToTimeval(time.Now().UnixNano())
	if err := syscall.Futimes(int(file.Fd()), []syscall.Timeval{now, now}); err != nil {
		return record{}, err
	}
	info, err = file.Stat()
	if err != nil {
		return record{}, err
	}
	if stat, _ := owned(info, 0o600); time.Since(touched) > sweepStale/2 || stat.Nlink == 0 {
		return record{}, fail("STALE_INSTANCE")
	}
	return found, nil
}

func staleIfGone(err error) error {
	if errors.Is(err, fs.ErrNotExist) {
		return fail("STALE_INSTANCE")
	}
	return err
}

// touchRecord, discardRecord and sweepRecords are best effort: a failure leaves the file.
func touchRecord(directory, boot string) {
	if root, err := openDirectory(directory); err == nil {
		defer root.Close()
		if link, err := root.Lstat(boot + ".json"); err == nil && link.Mode().IsRegular() {
			now := time.Now()
			root.Chtimes(boot+".json", now, now)
		}
	}
}

func discardRecord(directory, boot string) {
	if root, err := openDirectory(directory); err == nil {
		defer root.Close()
		root.Remove(boot + ".json")
	}
}

func sweepRecords(directory, own string) {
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
	names, _ := list.Readdirnames(sweepNames)
	for _, name := range names {
		boot, ok := parseUUID(name[:len(name)-len(filepath.Ext(name))])
		if !ok || boot == own || name != boot+".json" {
			continue
		}
		if info, err := root.Lstat(name); err == nil && info.Mode().IsRegular() && time.Since(info.ModTime()) > sweepStale {
			root.Remove(name)
		}
	}
}
