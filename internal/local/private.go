package local

import (
	"encoding/binary"
	"errors"
	"io"
	"os"
	"syscall"
)

var errNotPrivate = errors.New("not a small private file")

// CheckConfigFile refuses a config file that is not private, as readPrivate does, without reading it.
func CheckConfigFile(path string) error {
	file, err := openPrivate(path)
	if err != nil {
		return err
	}
	return file.Close()
}

func readPrivate(path string) ([]byte, error) {
	file, err := openPrivate(path)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	raw, err := io.ReadAll(io.LimitReader(file, maxConfig+1))
	if err != nil || len(raw) > maxConfig {
		return nil, errNotPrivate
	}
	return raw, nil
}

func openPrivate(path string) (*os.File, error) {
	// O_NONBLOCK keeps a FIFO from blocking the open before the check for a regular file.
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	info, err := file.Stat()
	if err == nil {
		stat, ok := info.Sys().(*syscall.Stat_t)
		if !info.Mode().IsRegular() || !ok || int(stat.Uid) != os.Geteuid() || stat.Nlink != 1 ||
			info.Mode().Perm()&0o077 != 0 || info.Size() > maxConfig {
			err = errNotPrivate
		}
	}
	if err == nil {
		err = CheckAccess(file)
	}
	if err != nil {
		return nil, errors.Join(err, file.Close())
	}
	return file, nil
}

// The form in which getattrlist(2) of macOS gives an access list: struct kauth_filesec of <sys/kauth.h>, in the byte
// order of the machine, which is little-endian on every Mac that Go supports.
const (
	accessListMagic   = 0x012cc16d
	accessListCount   = 36 // the offset of the number of entries, after the magic number and two GUIDs
	accessListEntries = 44
	accessListEntry   = 24 // bytes: a GUID, the flags and the rights
	accessListFlags   = 16 // the offset of the flags in an entry
	accessListKind    = 0xf
	accessListDeny    = 2
	accessListMost    = 128
	accessListNone    = 1<<32 - 1 // the number of entries of a file without a list
)

var (
	errAccessListAllows     = errors.New("an access list allows access")
	errAccessListUnreadable = errors.New("the access list cannot be read")
	errOwnershipIgnored     = errors.New("the volume ignores ownership, or its options cannot be read")
)

// checkAccessList refuses a list with an entry that is not a denial, whoever it names and also when it is inherited, and
// each list that it cannot read to its end. agent_chat/private_files.py has the same rule. No bytes are no list.
func checkAccessList(raw []byte) error {
	if len(raw) == 0 {
		return nil
	}
	if len(raw) < accessListEntries || binary.LittleEndian.Uint32(raw) != accessListMagic {
		return errAccessListUnreadable
	}
	count := binary.LittleEndian.Uint32(raw[accessListCount:])
	if count == accessListNone {
		return nil
	}
	entries := raw[accessListEntries:]
	if count > accessListMost || len(entries) < int(count)*accessListEntry {
		return errAccessListUnreadable
	}
	for ; count > 0; count-- {
		if binary.LittleEndian.Uint32(entries[accessListFlags:])&accessListKind != accessListDeny {
			return errAccessListAllows
		}
		entries = entries[accessListEntry:]
	}
	return nil
}

// accessListAnswer takes the list out of a buffer that fgetattrlist has filled: the length of the whole answer, then the
// distance from this second field to the list, then the length of the list.
func accessListAnswer(buffer []byte) ([]byte, error) {
	const reference, head = 4, 12
	if len(buffer) < head {
		return nil, errAccessListUnreadable
	}
	whole := int64(binary.LittleEndian.Uint32(buffer))
	start := reference + int64(int32(binary.LittleEndian.Uint32(buffer[reference:])))
	length := int64(binary.LittleEndian.Uint32(buffer[reference+4:]))
	switch {
	case whole < head || whole > int64(len(buffer)): // more than the buffer is a list that did not fit
		return nil, errAccessListUnreadable
	case length == 0:
		return nil, nil
	case start < head || start+length > whole:
		return nil, errAccessListUnreadable
	}
	return buffer[start : start+length], nil
}
