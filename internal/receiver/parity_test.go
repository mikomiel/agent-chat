package receiver

import (
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"testing"
)

func readShared(t *testing.T, name string) string {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "integrations", "shared", name))
	if err != nil {
		t.Fatal(err)
	}
	return string(raw)
}

// find returns the first group of the pattern.
func find(t *testing.T, src, pattern string) string {
	t.Helper()
	m := regexp.MustCompile(pattern).FindStringSubmatch(src)
	if len(m) < 2 {
		t.Fatalf("pattern %q not found", pattern)
	}
	return m[1]
}

func number(t *testing.T, src, pattern string) float64 {
	t.Helper()
	n, err := strconv.ParseFloat(strings.ReplaceAll(find(t, src, pattern), "_", ""), 64)
	if err != nil {
		t.Fatal(err)
	}
	return n
}

var (
	jsComment = regexp.MustCompile(`(?m)^ *//.+$`)
	jsToken   = regexp.MustCompile("\"(?:[^\"\\\\]|\\\\.)*\"|`[^`]*`|[A-Z][A-Z_]+")
	jsName    = regexp.MustCompile(`\$\{[A-Z_]+\}`)
)

// texts evaluates each string, template and constant name in a piece of JavaScript.
func texts(t *testing.T, src, piece string) []string {
	t.Helper()
	var out []string
	for _, token := range jsToken.FindAllString(jsComment.ReplaceAllString(piece, ""), -1) {
		switch token[0] {
		case '"':
			text, err := strconv.Unquote(token)
			if err != nil {
				t.Fatal(err)
			}
			out = append(out, text)
		case '`':
			out = append(out, jsName.ReplaceAllStringFunc(strings.Trim(token, "`"), func(name string) string {
				return constant(t, src, name[2:len(name)-1])
			}))
		default:
			out = append(out, constant(t, src, token))
		}
	}
	return out
}

func constant(t *testing.T, src, name string) string {
	t.Helper()
	return texts(t, src, find(t, src, `(?m)^(?:export )?const `+name+` = (".+")$`))[0]
}

func TestNumberParity(t *testing.T) {
	type pair struct {
		name string
		got  float64
	}
	for file, pairs := range map[string][]pair{
		"notice.js": {
			{"NOTICE_BODY_BYTES", noticeBodyBytes}, {"MAX_RECEIPT_ROWS", maxReceiptRows}, {"NONCE_BYTES", nonceBytes},
		},
		"receipts.js": {
			{"POLL_MS", float64(receiptsPoll.Milliseconds())}, {"MAX_OFFER", maxOffer}, {"MAX_MARK", maxMark}, {"SEEN_LIMIT", seenLimit},
		},
		"policy.js": {
			{"REJOIN_BACKOFF_BASE_MS", float64(rejoinBackoffBase.Milliseconds())},
			{"REJOIN_BACKOFF_CAP_MS", float64(rejoinBackoffCap.Milliseconds())},
			{"REJOIN_JITTER_MIN", rejoinJitterMin},
			{"REJOIN_EPISODE_MS", float64(rejoinEpisode.Milliseconds())},
			{"REJOIN_PER_HOUR", rejoinsPerHour},
			{"REJOIN_BUDGET_WINDOW_MS", float64(rejoinBudgetWindow.Milliseconds())},
		},
		"reservation.js": {
			{"LAG_MS", reservationLagMS}, {"FINE_MS", reservationFineMS}, {"COARSE_MS", reservationCoarseMS},
		},
	} {
		src := readShared(t, file)
		for _, p := range pairs {
			if want := number(t, src, `(?m)^(?:export )?const `+p.name+` = ([0-9_.]+)$`); p.got != want {
				t.Errorf("%s: Go has %v, JavaScript has %v", p.name, p.got, want)
			}
		}
	}
	notice := readShared(t, "notice.js")
	for _, p := range []pair{{"room", roomNameBytes}, {"label", sessionLabelBytes}, {"title", sessionTitleBytes}} {
		if want := number(t, notice, `shownName\(`+p.name+`, ([0-9]+)\)`); p.got != want {
			t.Errorf("shown %s: Go has %v, JavaScript has %v", p.name, p.got, want)
		}
	}
	if polls := number(t, readShared(t, "receipts.js"), `(?m)^export const MAX_AGE_MS = ([0-9]+) \* POLL_MS$`); float64(receiptsMaxAge/receiptsPoll) != polls {
		t.Errorf("the greatest age of a notice is %v polls in JavaScript", polls)
	}
}

func TestTextParity(t *testing.T) {
	notice, policy := readShared(t, "notice.js"), readShared(t, "policy.js")
	list := func(src, pattern string) []string { return texts(t, src, find(t, src, pattern)) }
	for _, c := range []struct {
		name      string
		got, want []string
	}{
		{"deliveryOffNotice", []string{deliveryOffNotice}, []string{constant(t, notice, "DELIVERY_OFF_NOTICE")}},
		{"instanceLimitNotice", []string{instanceLimitNotice}, []string{constant(t, notice, "INSTANCE_LIMIT_NOTICE")}},
		{"maxCursor", []string{maxCursor}, []string{constant(t, notice, "MAX_CURSOR")}},
		{"messageKinds", messageKinds, list(notice, `const KINDS = (.+)`)},
		{"receiptStates", receiptStates, list(notice, `const RECEIPT_STATES = (.+)`)},
		{"rejoinCodes", rejoinCodes, list(policy, `const REJOIN_CODES = new Set\((.+)\)`)},
		{"joinRejoinCodes", joinRejoinCodes, list(policy, `const JOIN_REJOIN_CODES = new Set\((.+)\)`)},
	} {
		if !slices.Equal(c.got, c.want) {
			t.Errorf("%s: Go has %q, JavaScript has %q", c.name, c.got, c.want)
		}
	}
	for name, got := range map[string]*regexp.Regexp{
		"UUID": uuidText, "CURSOR": cursorText, "TIME": serverTime, "PRINCIPAL": principalText, "RECEIPT_TIME": receiptTime,
	} {
		if want := find(t, notice, `(?m)^const `+name+` = /(.+)/$`); got.String() != want {
			t.Errorf("%s: Go has %s, JavaScript has %s", name, got, want)
		}
	}
}

func TestLifecycleParity(t *testing.T) {
	src, boot := readShared(t, "../claude-code/lib/receiver.js"), readShared(t, "boot.js")
	for name, got := range map[string]float64{
		"HEARTBEAT_MS": float64(heartbeatEvery.Milliseconds()), "OWNER_CHECK_MS": float64(ownerEvery.Milliseconds()),
		"QUIET_MS": float64(quietTime.Milliseconds()), "STOP_GRACE_MS": float64(stopGrace.Milliseconds()),
		"RETIRE_LINGER_MS": float64(retireLinger.Milliseconds()), "MAX_BINDING_BYTES": maxBindingBytes,
		"POLL_MS": float64(wakePollEvery.Milliseconds()), "HANDOFF_MS": handoffMS, "MIN_RESERVATION_MS": minReservationMS,
		"WAIT_SAFETY_MS": waitSafetyMS, "WAKE_WRITE_MS": wakeWriteMS,
	} {
		if want := number(t, src, `(?m)^const `+name+` = ([0-9_]+)$`); got != want {
			t.Errorf("%s: Go has %v, JavaScript has %v", name, got, want)
		}
	}
	if want := number(t, src, `(?m)^const CLAIM_MARGIN_MS = ([0-9_]+) //`); claimMarginMS != want {
		t.Errorf("claimMarginMS: JavaScript has %v", want)
	}
	find(t, src, `(?m)^(const WAKE_FLOOR_MS = CLAIM_MARGIN_MS \+ WAKE_WRITE_MS)$`)
	channel := readShared(t, "../claude-code/lib/channel.js")
	if want := number(t, channel, `(?m)^export const MAX_OUTPUT_BYTES = ([0-9_]+)$`); maxOutputBytes != want {
		t.Errorf("maxOutputBytes: JavaScript has %v", want)
	}
	if want := texts(t, channel, find(t, channel, `(?m)^export const CHAT_PREFIX = (.+)$`)); !slices.Equal([]string{chatPrefix}, want) {
		t.Errorf("chatPrefix: JavaScript has %q", want)
	}
	if want := texts(t, src, find(t, src, `const BRIEF_OUTAGE = new Set\((.+)\)`)); !slices.Equal(briefOutage, want) {
		t.Errorf("briefOutage: Go has %q, JavaScript has %q", briefOutage, want)
	}
	if want := texts(t, boot, find(t, boot, `const KEEP = new Set\((.+)\)`)); !slices.Equal(keepCodes, want) {
		t.Errorf("keepCodes: Go has %q, JavaScript has %q", keepCodes, want)
	}
}

// The vectors show the notice lines of a route. Its binding lines and its receipts sentence are only in the source.
func TestRouteParity(t *testing.T) {
	notice := readShared(t, "notice.js")
	names := texts(t, notice, find(t, notice, `export const TOOL_ROUTES = (.+)`))
	if len(names) != len(routes) {
		t.Errorf("JavaScript has the routes %q", names)
	}
	table := find(t, notice, `(?s)\nconst ROUTES = \{\n(.+?)\n\}\n`)
	for _, name := range names {
		route, err := routeOf(name)
		if err != nil {
			t.Error(err)
			continue
		}
		block := find(t, table, `(?ms)^  "?`+name+`"?: \{\n(.+?)^  \},$`)
		if want := texts(t, notice, find(t, block, `(?s)binding: \[(.+?)\],\n`)); !slices.Equal(route.binding, want) {
			t.Errorf("%s binding:\nGo has         %q\nJavaScript has %q", name, route.binding, want)
		}
		if want := texts(t, notice, find(t, block, `receipts: (.+),`)); !slices.Equal([]string{route.receipts}, want) {
			t.Errorf("%s receipts: Go has %q, JavaScript has %q", name, route.receipts, want)
		}
	}
}

func TestEscapedRangesParity(t *testing.T) {
	var data struct {
		Ranges []struct {
			First rune `json:"first"`
			Last  rune `json:"last"`
		} `json:"escaped_ranges"`
	}
	readVectors(t, "notice-vectors.json", &data)
	var want [][2]rune
	for _, r := range data.Ranges {
		want = append(want, [2]rune{r.First, r.Last})
	}
	if !slices.Equal(escapedRanges, want) {
		t.Errorf("Go has %x, the vectors have %x", escapedRanges, want)
	}
}
