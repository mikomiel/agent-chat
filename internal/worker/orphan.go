package worker

import "context"

// Orphan is the instance of a process that did not end it, as its record names it. It holds the token of that instance:
// never print it.
type Orphan struct {
	directory string
	record    record
}

// FindOrphan reads the record of a boot identifier. It refuses a record that is unsafe, or that is of another native session.
func FindOrphan(directory, bootID, nativeSessionID string) (*Orphan, error) {
	if !canonicalUUID(bootID) { // it becomes a file name
		return nil, codeError("BINDING_FILE_INVALID")
	}
	root, err := openDirectory(directory)
	if err != nil {
		return nil, err
	}
	defer root.Close() // no data is pending on it
	name := bootID + ".json"
	file, info, err := openFile(root, name)
	if err != nil {
		return nil, err
	}
	defer file.Close() // only read
	found, err := readRecord(file, info, name)
	if err != nil {
		return nil, err
	}
	if found.NativeSessionID != nativeSessionID {
		return nil, codeError("BINDING_FILE_CONFLICT")
	}
	return &Orphan{directory, found}, nil
}

// End ends the instance on the server that its record names, and on no other. It can be repeated: the server answers a repeat
// as it answers the first one. Only nil confirms the end.
func (o *Orphan) End(ctx context.Context) error {
	server, err := resolveOrigin(ctx, o.record.ServerOrigin)
	if err != nil {
		return err
	}
	_, err = server.request(ctx, call{path: "/v1/instance/end", token: o.record.Token, payload: object{}})
	return err
}

// Discard removes the record. Best effort: a sweep removes what stays.
func (o *Orphan) Discard() { discardRecord(o.directory, o.record.BootID) }
