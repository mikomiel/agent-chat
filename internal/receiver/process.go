package receiver

import (
	"context"
	"errors"
	"sync"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
	core "github.com/mikomiel/sessionyard/internal/worker"
)

const (
	operationLimit = 22 * time.Second       // for one operation, network and files
	lastEnd        = 3 * time.Second        // for the end of an instance that this process does not wait for
	lateTimer      = 100 * time.Millisecond // a timer that is later than this shows that the process was frozen
	thawTime       = 2 * time.Second        // for the operation after a freeze, whose own time limits end now too
)

var errOperationStuck = errors.New("an operation did not return")

// Run is the native receiver of one session, with the worker in this process. Its arguments are the session of the harness
// and the pid of that harness. It refuses a system without a clock that counts a suspend before it reads or writes anything:
// such a receiver would join and hand nothing over.
func Run(pkg local.Package, args []string) error {
	if _, err := local.SinceMS(); err != nil {
		return err
	}
	return run(pkg, args, nil)
}

// process is what a receiver has only because its worker runs in the same process: nobody else can end the instance after a
// kill, or stop a call that blocks.
type process struct {
	pkg      local.Package
	pointer  pointer
	takeover takeover
	stuck    chan struct{}                 // gets one value when an operation has used up its limit
	since    func(time.Time) time.Duration // time.Since; a test replaces it

	mu  sync.Mutex
	end func(context.Context) error // of the newest instance, or nil
}

func newProcess(socket, directory, sessionID string) *process {
	path := pointerPath(socket)
	return &process{
		pointer:  pointer{path: path, lock: socket + ".bind"},
		takeover: takeover{pointer: path, directory: directory, sessionID: sessionID},
		stuck:    make(chan struct{}, 1),
		since:    time.Since,
	}
}

func (p *process) start(q joinRequest) (worker, error) {
	return inProcess{core.Start(core.Settings{
		Directory: q.directory, ServerOrigin: q.serverOrigin, HostToken: q.hostToken,
		NativeSessionID: q.sessionID, BootID: q.bootID, Harness: p.pkg.Harness(), KeyDigest: q.keyDigest,
		Repositories: q.repositories,
		// The old instance goes first: the pointer that names it is lost with the write.
		Before: func(ctx context.Context) error {
			p.takeover.end(ctx)
			return p.pointer.write(ctx, q.bootID)
		},
		Joined: func(end func(context.Context) error) {
			p.mu.Lock()
			p.end = end
			p.mu.Unlock()
			p.takeover.finish()
		},
		Watch: p.watch,
	})}, nil
}

// watch runs a step that a file system can block. Go cannot stop a blocked thread, so after the limit the process ends.
//
// A process that was frozen during the step gets the timer together with the time limits inside the step, which then returns
// soon. Only then the step has thawTime more.
func (p *process) watch(step func()) {
	began, returned := time.Now(), make(chan struct{})
	defer close(returned)
	limit := time.AfterFunc(operationLimit, func() {
		if p.since(began) > operationLimit+lateTimer {
			select {
			case <-returned:
				return
			case <-time.After(thawTime):
			}
		}
		select {
		case p.stuck <- struct{}{}:
		default:
		}
	})
	defer limit.Stop()
	step()
}

// endInstance ends the newest instance without a file or a lock of the state directory. Its result changes nothing: the
// process exits, and the lease ends an instance that is left.
func (p *process) endInstance() {
	p.mu.Lock()
	end := p.end
	p.mu.Unlock()
	if end == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), lastEnd)
	defer cancel()
	_ = end(ctx)
}
