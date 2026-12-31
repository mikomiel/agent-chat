package local

import (
	"encoding/binary"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"syscall"
	"testing"
)

// accessList is what fgetattrlist gives for a list with these flags, one entry for each.
func accessList(flags ...uint32) []byte {
	raw := make([]byte, accessListEntries)
	binary.LittleEndian.PutUint32(raw, accessListMagic)
	binary.LittleEndian.PutUint32(raw[accessListCount:], uint32(len(flags)))
	for _, flag := range flags {
		entry := make([]byte, accessListEntry)
		binary.LittleEndian.PutUint32(entry[accessListFlags:], flag)
		raw = append(raw, entry...)
	}
	return raw
}

func counted(raw []byte, count uint32) []byte {
	raw = slices.Clone(raw)
	binary.LittleEndian.PutUint32(raw[accessListCount:], count)
	return raw
}

func TestCheckAccessList(t *testing.T) {
	const allow, deny, inherited, onlyInherit = 1, 2, 1 << 4, 1 << 8
	wrong := accessList(deny)
	wrong[0]++
	for _, c := range []struct {
		name string
		raw  []byte
		want error
	}{
		{"no list", nil, nil},
		{"no list, with owner and group", counted(accessList(), accessListNone), nil},
		{"no entry", accessList(), nil},
		{"deny", accessList(deny), nil},
		{"inherited deny", accessList(deny | inherited), nil},
		{"128 denials", accessList(slices.Repeat([]uint32{deny}, 128)...), nil},
		{"allow", accessList(allow), errAccessListAllows},
		{"inherited allow", accessList(allow | inherited), errAccessListAllows},
		{"allow for new files only", accessList(allow | onlyInherit), errAccessListAllows},
		{"allow last", accessList(append(slices.Repeat([]uint32{deny}, 127), allow)...), errAccessListAllows},
		{"kind 0", accessList(0), errAccessListAllows},
		{"unknown kind", accessList(3), errAccessListAllows},
		{"kind with the bit of a denial", accessList(6), errAccessListAllows},
		{"cut head", accessList(deny)[:accessListEntries-1], errAccessListUnreadable},
		{"cut entry", accessList(deny)[:accessListEntries+accessListEntry-1], errAccessListUnreadable},
		{"missing entry", counted(accessList(deny), 2), errAccessListUnreadable},
		{"129 entries", accessList(slices.Repeat([]uint32{deny}, 129)...), errAccessListUnreadable},
		{"count that overflows", counted(accessList(deny), 1<<31), errAccessListUnreadable},
		{"wrong magic number", wrong, errAccessListUnreadable},
	} {
		if err := checkAccessList(c.raw); err != c.want {
			t.Errorf("%s: %v, want %v", c.name, err, c.want)
		}
	}
}

func TestAccessListAnswer(t *testing.T) {
	answer := func(whole, distance, length uint32, list []byte) []byte {
		buffer := make([]byte, 200)
		binary.LittleEndian.PutUint32(buffer, whole)
		binary.LittleEndian.PutUint32(buffer[4:], distance)
		binary.LittleEndian.PutUint32(buffer[8:], length)
		copy(buffer[12:], list)
		return buffer
	}
	list := accessList(2)
	size := uint32(len(list))
	for _, c := range []struct {
		name   string
		buffer []byte
		want   []byte
		err    error
	}{
		{"a list", answer(12+size, 8, size, list), list, nil},
		{"no list", answer(12, 8, 0, nil), nil, nil},
		{"no answer", answer(0, 0, 0, nil), nil, errAccessListUnreadable},
		{"larger than the buffer", answer(201, 8, 189, list), nil, errAccessListUnreadable},
		{"list past the end", answer(12+size, 8, size+1, list), nil, errAccessListUnreadable},
		{"list before the head", answer(12+size, 0, size, list), nil, errAccessListUnreadable},
		{"negative distance", answer(12+size, 1<<32-8, size, list), nil, errAccessListUnreadable},
		{"longest length", answer(12+size, 8, 1<<32-1, list), nil, errAccessListUnreadable},
		{"cut buffer", make([]byte, 11), nil, errAccessListUnreadable},
	} {
		if got, err := accessListAnswer(c.buffer); err != c.err || !slices.Equal(got, c.want) {
			t.Errorf("%s: %v, %v", c.name, got, err)
		}
	}
}

func TestCheckConfigFile(t *testing.T) {
	directory := t.TempDir()
	path := filepath.Join(directory, "chat.json")
	set := func(mode os.FileMode) error {
		return errors.Join(os.RemoveAll(path), os.WriteFile(path, []byte("{}"), 0o600), os.Chmod(path, mode))
	}
	for _, c := range []struct {
		name    string
		plant   func() error
		private bool
	}{
		{"0600", func() error { return set(0o600) }, true},
		{"0400", func() error { return set(0o400) }, true},
		{"0640", func() error { return set(0o640) }, false},
		{"0601", func() error { return set(0o601) }, false},
		{"hard link", func() error { return errors.Join(set(0o600), os.Link(path, path+".second")) }, false},
		{"link", func() error {
			return errors.Join(os.Remove(path), os.Symlink(path+".second", path))
		}, false},
		{"directory", func() error { return errors.Join(os.Remove(path), os.Mkdir(path, 0o700)) }, false},
		{"FIFO", func() error { return errors.Join(os.Remove(path), syscall.Mkfifo(path, 0o600)) }, false},
		{"missing", func() error { return os.Remove(path) }, false},
	} {
		if err := c.plant(); err != nil {
			t.Fatal(c.name, err)
		}
		if err := CheckConfigFile(path); (err == nil) != c.private {
			t.Errorf("%s: %v", c.name, err)
		}
	}
}
