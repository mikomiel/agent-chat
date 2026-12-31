package receiver

import (
	"bufio"
	"errors"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/mikomiel/sessionyard/internal/local"
)

// Node receivers and Go receivers compete here for one path, as separate processes. TestRaceWithNode runs a few rounds of each
// case. For a change of the socket or the locks, on either side, run many:
//
//	AGENT_CHAT_TEST_RACE_ROUNDS=40 go test -run TestRaceWithNode -v ./internal/receiver
const (
	raceRoundsEnv = "AGENT_CHAT_TEST_RACE_ROUNDS"
	contenderEnv  = "AGENT_CHAT_TEST_CONTENDER"
)

// TestMain lets the test binary be a contender. The receiver refuses to run on a system without its clock, so there these
// tests would prove nothing.
func TestMain(m *testing.M) {
	if _, err := local.SinceMS(); err != nil {
		fmt.Println("SKIP: every test of the native receiver, which is for Linux only:", err)
		return
	}
	if os.Getenv(contenderEnv) != "" {
		contend(os.Stdin, os.Stdout)
		return
	}
	m.Run()
}

// contend obeys "serve <time in µs> <path>" and "close <time in µs>", and answers each with one line. nodeContender is the same.
func contend(in io.Reader, out io.Writer) {
	var own *listener
	for lines := bufio.NewScanner(in); lines.Scan(); {
		var command, path string
		var at int64
		fmt.Sscan(lines.Text(), &command, &at, &path)
		for time.Now().UnixMicro() < at { // the contenders leave together
		}
		if command == "close" {
			own.close(nil)
			fmt.Fprintln(out, "closed")
			continue
		}
		l, err := listen(path, naming(strconv.Itoa(os.Getpid())))
		if err != nil {
			fmt.Fprintln(out, err)
			continue
		}
		own = l
		fmt.Fprintln(out, "bound")
	}
}

const nodeContender = `
import { createInterface } from "node:readline"
import { pathToFileURL } from "node:url"
const { serve } = await import(pathToFileURL(process.argv[1]))
let own = null
for await (const line of createInterface({ input: process.stdin })) {
  const [command, at, path] = line.split(" ")
  while ((performance.timeOrigin + performance.now()) * 1000 < Number(at)) { /* the contenders leave together */ }
  if (command === "close") { own.close(); console.log("closed"); continue }
  try { own = await serve(path, (_first, link) => link.send({ name: String(process.pid) })); console.log("bound") }
  catch (error) { console.log(error.code ?? String(error)) }
}
`

type contender struct {
	cmd    *exec.Cmd
	stdin  io.Writer
	stdout *bufio.Reader
}

func startContender(t *testing.T, node bool) *contender {
	t.Helper()
	var cmd *exec.Cmd
	if node {
		module, err := filepath.Abs(filepath.Join("..", "..", "integrations", "claude-code", "lib", "ipc.js"))
		if err != nil {
			t.Fatal(err)
		}
		cmd = exec.CommandContext(t.Context(), "node", "--input-type=module", "-e", nodeContender, module)
	} else {
		cmd = exec.CommandContext(t.Context(), os.Args[0])
		cmd.Env = append(os.Environ(), contenderEnv+"=1")
	}
	cmd.Stderr = os.Stderr
	stdin, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	c := &contender{cmd, stdin, bufio.NewReader(stdout)}
	t.Cleanup(c.kill)
	return c
}

func (c *contender) name() string { return strconv.Itoa(c.cmd.Process.Pid) }

func (c *contender) kill() {
	c.cmd.Process.Kill() // fails when it has ended
	c.cmd.Wait()         // reports the signal
}

func (c *contender) tell(t *testing.T, command string, at time.Time, path string) {
	t.Helper()
	if _, err := fmt.Fprintln(c.stdin, command, at.UnixMicro(), path); err != nil {
		t.Fatal(err)
	}
}

func (c *contender) reply(t *testing.T) string {
	t.Helper()
	line, err := c.stdout.ReadString('\n')
	if err != nil {
		t.Fatalf("contender %s: %v", c.name(), err)
	}
	return strings.TrimSpace(line)
}

// freeze stops the process a few times from that time on, between any two of its system calls. So other contenders run in the
// gap, as when the host is busy.
func (c *contender) freeze(at time.Time) {
	for range 4 {
		for at = at.Add(rand.N(200 * time.Microsecond)); time.Now().Before(at); {
		}
		c.cmd.Process.Signal(syscall.SIGSTOP)
		time.Sleep(rand.N(1500 * time.Microsecond))
		c.cmd.Process.Signal(syscall.SIGCONT)
		at = time.Now()
	}
}

func (c *contender) do(t *testing.T, command, path, want string) {
	t.Helper()
	c.tell(t, command, time.Now(), path)
	if got := c.reply(t); got != want {
		t.Fatalf("%s: got %q, want %q", command, got, want)
	}
}

func TestRaceWithNode(t *testing.T) {
	if _, err := exec.LookPath("node"); err != nil {
		t.Skip("no node:", err)
	}
	rounds := 2
	if text := os.Getenv(raceRoundsEnv); text != "" {
		var err error
		if rounds, err = strconv.Atoi(text); err != nil {
			t.Fatal(err)
		}
	}
	// Two of each kind. They live through all rounds, so a round costs milliseconds.
	var racers []*contender
	for i := range 4 {
		racers = append(racers, startContender(t, i%2 == 0))
	}
	dead := fmt.Sprintf("%d - ", deadPID(t))
	otherStart := fmt.Sprintf("%d %s1 ", os.Getpid(), processStartTime(os.Getpid()))
	killed := func(t *testing.T, path string, node bool) {
		holder := startContender(t, node)
		holder.do(t, "serve", path, "bound")
		holder.kill()
	}
	const oneWinner, noWinner, anyWinner = 1, 0, -1
	for _, c := range []struct {
		name    string
		winners int
		// prepare makes the state before the race. Node owns that state in half of the rounds. It returns the live owner, if any.
		prepare func(t *testing.T, path string, node bool) *contender
	}{
		{"a free path", oneWinner, func(*testing.T, string, bool) *contender { return nil }},
		{"a killed holder", oneWinner, func(t *testing.T, path string, node bool) *contender {
			killed(t, path, node)
			return nil
		}},
		{"a killed holder and the lock of a dead process", oneWinner, func(t *testing.T, path string, node bool) *contender {
			killed(t, path, node)
			write(t, path+".bind", dead+path)
			return nil
		}},
		{"a killed holder and the lock of a reused pid", oneWinner, func(t *testing.T, path string, node bool) *contender {
			killed(t, path, node)
			write(t, path+".bind", otherStart+path)
			return nil
		}},
		{"a stopped holder", noWinner, func(t *testing.T, path string, node bool) *contender {
			holder := startContender(t, node)
			holder.do(t, "serve", path, "bound")
			if err := holder.cmd.Process.Signal(syscall.SIGSTOP); err != nil {
				t.Fatal(err)
			}
			return holder
		}},
		{"a holder that closes", anyWinner, func(t *testing.T, path string, node bool) *contender {
			holder := startContender(t, node)
			holder.do(t, "serve", path, "bound")
			return holder
		}},
	} {
		if c.name == "a killed holder and the lock of a reused pid" && processStartTime(os.Getpid()) == "" {
			continue // without /proc the pid alone names the holder
		}
		for _, nodeFirst := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s, node first %v", c.name, nodeFirst), func(t *testing.T) {
				won := map[string]int{}
				for round := range rounds {
					dir := t.TempDir()
					path := filepath.Join(dir, "s.sock")
					holder := c.prepare(t, path, round/2%2 == 0)
					var freezers sync.WaitGroup
					start := time.Now().Add(5 * time.Millisecond)
					// A receiver needs less than 2 ms to bind, so the second kind arrives at any stage of the first.
					late := start.Add(rand.N(2 * time.Millisecond))
					if c.winners == anyWinner {
						holder.tell(t, "close", start.Add(rand.N(2*time.Millisecond)), "")
					}
					for i, racer := range racers {
						at := late
						if (i%2 == 0) == nodeFirst {
							at = start
						}
						racer.tell(t, "serve", at, path)
						if round%4 > 0 {
							freezers.Go(func() { racer.freeze(at) })
						}
					}
					freezers.Wait()
					var winner *contender
					kind, winners := "nobody", 0
					for i, racer := range racers {
						switch got := racer.reply(t); got {
						case "bound":
							winner, winners, kind = racer, winners+1, []string{"node", "go"}[i%2]
						case errReceiverRunning.Error():
						default:
							t.Fatalf("round %d: %s says %q", round, racer.name(), got)
						}
					}
					won[kind]++
					if winners > 1 || c.winners != anyWinner && winners != c.winners {
						t.Fatalf("round %d: %d winners", round, winners)
					}
					switch c.winners {
					case noWinner:
						if err := holder.cmd.Process.Signal(syscall.SIGCONT); err != nil {
							t.Fatal(err)
						}
						answers(t, path, holder.name())
						holder.do(t, "close", "", "closed")
					case anyWinner:
						if got := holder.reply(t); got != "closed" {
							t.Fatalf("round %d: the holder says %q", round, got)
						}
						if winner == nil {
							// A holder that finds the lock taken leaves its path, and stops listening soon after.
							for conn, err := net.Dial("unix", path); err == nil; conn, err = net.Dial("unix", path) {
								conn.Close()
							}
							winner = racers[round%len(racers)]
							winner.do(t, "serve", path, "bound")
						}
					}
					if winner != nil {
						answers(t, path, winner.name())
						wantNames(t, dir, "s.sock")
						winner.do(t, "close", "", "closed")
					}
					if holder != nil {
						holder.kill()
					}
					if _, err := os.Lstat(path); !errors.Is(err, os.ErrNotExist) {
						t.Fatalf("round %d: the path is still there: %v", round, err)
					}
					wantNames(t, dir)
				}
				t.Logf("%d rounds, won by %v", rounds, won)
			})
		}
	}
}
