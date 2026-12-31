package local

import "os"

// HasAccessLists says whether a file can have an access list that its mode does not show. Here the group bits hold the mask
// of a POSIX access list (acl(5)), so the check of the mode is enough.
const HasAccessLists = false

// CheckAccess has nothing to check on this system.
func CheckAccess(*os.File) error { return nil }
