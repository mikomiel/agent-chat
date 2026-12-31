package local

import (
	"os"
	"runtime"
	"syscall"
	"unsafe"
)

// HasAccessLists says whether a file can have an access list that its mode does not show.
const HasAccessLists = true

// attributeList is struct attrlist of <sys/attr.h>.
type attributeList struct {
	count, _                                uint16
	common, volume, directory, file, forked uint32
}

const (
	attributeGroups      = 5          // ATTR_BIT_MAP_COUNT
	attributeAccessList  = 0x00400000 // ATTR_CMN_EXTENDED_SECURITY
	attributeWholeLength = 0x4        // FSOPT_REPORT_FULLSIZE: the answer has its real length, also when it did not fit

	mountIgnoresOwnership = 0x00200000 // MNT_IGNORE_OWNERSHIP of <sys/mount.h>
)

// CheckAccess refuses an open file or directory whose access list allows anything or cannot be read. It is the system
// call of getattrlist(2), because the functions of acl(3) need cgo. It also refuses a volume that ignores ownership: there
// the system names each user as the owner of every file, so the owner and the mode keep nobody out.
func CheckAccess(file *os.File) error {
	attributes := attributeList{count: attributeGroups, common: attributeAccessList}
	var buffer [4096]byte // the longest list has 128 entries, which are 3116 bytes
	_, _, failure := syscall.Syscall6(syscall.SYS_FGETATTRLIST, file.Fd(), uintptr(unsafe.Pointer(&attributes)),
		uintptr(unsafe.Pointer(&buffer)), unsafe.Sizeof(buffer), attributeWholeLength, 0)
	runtime.KeepAlive(file)
	if failure != 0 {
		return errAccessListUnreadable
	}
	list, err := accessListAnswer(buffer[:])
	if err != nil {
		return err
	}
	if err := checkAccessList(list); err != nil {
		return err
	}
	var volume syscall.Statfs_t
	err = syscall.Fstatfs(int(file.Fd()), &volume)
	runtime.KeepAlive(file)
	if err != nil || volume.Flags&mountIgnoresOwnership != 0 {
		return errOwnershipIgnored
	}
	return nil
}
