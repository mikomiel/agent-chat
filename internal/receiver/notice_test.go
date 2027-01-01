package receiver

import (
	"encoding/json/jsontext"
	"encoding/json/v2"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"unicode/utf8"
)

// unpairedSurrogates names the only vectors that Go cannot pass: a Go string is UTF-8, so its JSON decoder turns an unpaired
// surrogate into U+FFFD, where the JavaScript shows an escape. The server cannot send one: its models refuse it, a UTF-8
// database cannot hold it, and its JSON answer cannot be encoded.
var unpairedSurrogates = []string{
	"lone-surrogates-in-the-input-are-escaped",
	"binding-line-is-compact-json-with-controls-and-lone-surrogates-escaped",
}

// decodedSurrogates gives the expected text after that replacement.
var decodedSurrogates = strings.NewReplacer(`\ud800`, "\ufffd", `\udc00`, "\ufffd", `\ud83d`, "\ufffd", `\ude00`, "\ufffd")

// vectorRow is a message whose body and role can be any JSON value, as in JavaScript.
type vectorRow struct {
	message
	Body       any `json:"body"`
	SenderRole any `json:"sender_role"`
}

func (r vectorRow) typed() message {
	m := r.message
	if text, ok := r.Body.(string); ok {
		m.Body = &text
	}
	m.SenderRole, _ = r.SenderRole.(string)
	return m
}

func readVectors(t *testing.T, name string, into any) {
	t.Helper()
	raw, err := os.ReadFile(filepath.Join("..", "..", "integrations", name))
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, into, jsontext.AllowInvalidUTF8(true)); err != nil {
		t.Fatal(err)
	}
}

func noticesOf(t *testing.T, joined joinedSession, python, route string) notices {
	t.Helper()
	n, err := newNotices(joined, python, route)
	if err != nil {
		t.Fatal(err)
	}
	return n
}

// vectorBase is what a notice vector and a pack vector share. An absent route or cap is the default of the JavaScript.
type vectorBase struct {
	Name   string        `json:"name"`
	Python string        `json:"python"`
	Route  string        `json:"route"`
	Joined joinedSession `json:"joined"`
	Bound  int           `json:"bound"`
	Cap    *int          `json:"cap"`
}

func (v vectorBase) notices(t *testing.T) (notices, int) {
	t.Helper()
	route, bodyCap := v.Route, noticeBodyBytes
	if route == "" {
		route = "cli"
	}
	if v.Cap != nil {
		bodyCap = *v.Cap
	}
	return noticesOf(t, v.Joined, v.Python, route), bodyCap
}

func TestNoticeVectors(t *testing.T) {
	var data struct {
		Notices []struct {
			vectorBase
			AdmittedAt string      `json:"admitted_at"`
			Nonce      string      `json:"nonce"`
			Bodies     bool        `json:"bodies"`
			Rows       []vectorRow `json:"rows"`
			Expected   []string    `json:"expected"`
		} `json:"notices"`
	}
	readVectors(t, "notice-vectors.json", &data)
	var excepted []string
	for _, v := range data.Notices {
		t.Run(v.Name, func(t *testing.T) {
			n, bodyCap := v.notices(t)
			rows := make([]message, len(v.Rows))
			for i, row := range v.Rows {
				rows[i] = row.typed()
			}
			var got string
			if v.Bodies {
				got = n.renderBodies(rows, v.Bound, v.AdmittedAt, v.Nonce, bodyCap)
			} else {
				got = n.render(rows, false, v.Bound, v.AdmittedAt)
			}
			want := strings.Join(v.Expected, "\n")
			if slices.Contains(unpairedSurrogates, v.Name) {
				excepted = append(excepted, v.Name)
				if got == want {
					t.Error("this vector passes: delete its exception")
				}
				want = decodedSurrogates.Replace(want)
			}
			if got != want {
				t.Errorf("got  %q\nwant %q", got, want)
			}
		})
	}
	if !slices.Equal(excepted, unpairedSurrogates) {
		t.Errorf("exceptions used: %q", excepted)
	}
}

func TestPackVectors(t *testing.T) {
	var data struct {
		Packs []struct {
			vectorBase
			Pending struct {
				Messages []string `json:"messages"`
				Sizes    any      `json:"sizes"`
				Retry    bool     `json:"retry"`
			} `json:"pending"`
			Expected []string `json:"expected"`
		} `json:"packs"`
	}
	readVectors(t, "notice-vectors.json", &data)
	for _, v := range data.Packs {
		t.Run(v.Name, func(t *testing.T) {
			// The type of sizes cannot hold what is not a whole number, so such a size is a missing one.
			var sizes map[string]int
			if object, ok := v.Pending.Sizes.(map[string]any); ok {
				sizes = map[string]int{}
				for id, value := range object {
					if size, ok := value.(float64); ok && size == float64(int(size)) {
						sizes[id] = int(size)
					}
				}
			}
			n, bodyCap := v.notices(t)
			if got := n.packWithin(v.Pending.Messages, sizes, v.Pending.Retry, v.Bound, bodyCap); !slices.Equal(got, v.Expected) {
				t.Errorf("got %q, want %q", got, v.Expected)
			}
		})
	}
}

func TestReceiptVectors(t *testing.T) {
	var data struct {
		Receipts []struct {
			Name     string         `json:"name"`
			Rows     jsontext.Value `json:"rows"`
			Budget   int            `json:"budget"`
			Expected *struct {
				Text []string `json:"text"`
				IDs  []string `json:"ids"`
			} `json:"expected"`
		} `json:"receipts"`
	}
	readVectors(t, "receipt-vectors.json", &data)
	for _, v := range data.Receipts {
		t.Run(v.Name, func(t *testing.T) {
			var values []jsontext.Value
			if v.Rows.Kind() == '[' {
				if err := json.Unmarshal(v.Rows, &values); err != nil {
					t.Fatal(err)
				}
			}
			rows := make([]receiptRow, len(values)) // a value that is not an object stays an empty row
			for i, value := range values {
				if value.Kind() == '{' {
					if err := json.Unmarshal(value, &rows[i]); err != nil {
						t.Fatal(err)
					}
				}
			}
			text, ids := renderReceiptNotice(rows, v.Budget)
			var wantText string
			var wantIDs []string
			if v.Expected != nil {
				wantText, wantIDs = strings.Join(v.Expected.Text, "\n"), v.Expected.IDs
			}
			if text != wantText || !slices.Equal(ids, wantIDs) {
				t.Errorf("got  %q %q\nwant %q %q", text, ids, wantText, wantIDs)
			}
		})
	}
}

// The cases of integrations/shared/notice-suite.mjs: joinNotice has no shared vectors.
func TestJoinNotice(t *testing.T) {
	const byID = "SessionYard: joined as SESSION in room ROOM."
	const hostile = "a\u202eb\u200bc\u0085d\ne\tf\"g\rh\u2028i"
	const shown = `a\u202eb\u200bc\u0085d e f'g\u000dh\u2028i`
	for _, c := range []struct{ name, room, label, title, want string }{
		{"no names", "", "", "", byID},
		{"no room", "", "label", "title", byID},
		{"no label", "room", "", "title", byID},
		{"no title", "room", "label", "", "SessionYard: joined room room as label."},
		{"all names", "room", "label", "title", `SessionYard: joined room room as label, titled "title".`},
		{"hostile text", "a\nb", hostile, hostile, "SessionYard: joined room a b as " + shown + `, titled "` + shown + `".`},
		{
			"long names", strings.Repeat("r", 64), strings.Repeat("l", 201), strings.Repeat("t", 129),
			"SessionYard: joined room " + strings.Repeat("r", 63) + "... as " + strings.Repeat("l", 200) + `..., titled "` + strings.Repeat("t", 128) + `...".`,
		},
		{"cut between code points", "room", "l" + strings.Repeat("\U0001f600", 100), "", "SessionYard: joined room room as l" + strings.Repeat("\U0001f600", 49) + "...."},
	} {
		t.Run(c.name, func(t *testing.T) {
			got := joinNotice(joinedSession{SessionID: "SESSION", RoomID: "ROOM", RoomSlug: c.room, SessionLabel: c.label, SessionTitle: c.title})
			if got != c.want {
				t.Errorf("got  %q\nwant %q", got, c.want)
			}
		})
	}
}

const lastTime = "9999-12-31T23:59:59+00:00"

func widestRows(count int) []message {
	const id = "00000000-0000-4000-8000-000000000000"
	body := strings.Repeat("\r", 5000)
	return slices.Repeat([]message{{
		ID: id, Kind: "consultation", RoomID: id, HistoryAfter: maxCursor, Body: &body,
		SenderPrincipalID: id, CreatedAt: "0001-01-01T00:00:00.000001+00:00",
	}}, count)
}

func TestFits(t *testing.T) {
	for route := range routes {
		n := noticesOf(t, joinedSession{}, "python", route)
		for _, bodies := range []bool{false, true} {
			for _, count := range []int{1, 2, 16} {
				t.Run(fmt.Sprintf("%s bodies %v count %d", route, bodies, count), func(t *testing.T) {
					bound := 0
					for !n.fits(count, bodies, bound) {
						bound++
					}
					if n.render(widestRows(count), bodies, bound, lastTime) == "" {
						t.Error("a batch that fits is not rendered")
					}
					if !bodies && n.render(widestRows(count), bodies, bound-1, lastTime) != "" {
						t.Error("without bodies the answer is not exact")
					}
				})
			}
			if n.fits(0, bodies, 100_000) {
				t.Error("a batch without a message fits")
			}
		}
	}
}

func TestFitsWithTheWidestRole(t *testing.T) {
	rows := widestRows(16)
	for i := range rows {
		rows[i].SenderSessionID, rows[i].SenderRole = &rows[i].SenderPrincipalID, strings.Repeat("r", 32)
	}
	for route := range routes {
		n := noticesOf(t, joinedSession{}, "python", route)
		if got := strings.Count(n.render(rows, true, 1_000_000, lastTime), " role "+rows[0].SenderRole+" sent "); got != 16 {
			t.Errorf("%s: %d roles in a bound with room", route, got)
		}
		bound := n.bodiesHeadBytes() + 16*worstFrameBytes
		if !n.fits(16, true, bound) || n.render(rows, true, bound, lastTime) == "" {
			t.Errorf("%s: a batch that fits is not rendered", route)
		}
	}
}

func TestNewNoticesRefuses(t *testing.T) {
	if _, err := newNotices(joinedSession{}, "python", "other"); err == nil {
		t.Error("an unknown route is accepted")
	}
	if _, err := newNotices(joinedSession{InstanceFile: "/tmp/\xff"}, "python", "cli"); err == nil {
		t.Error("a path that JSON would change is accepted")
	}
}

func TestNonceIsNew(t *testing.T) {
	n := noticesOf(t, joinedSession{}, "python", "cli")
	first, second := n.render(widestRows(1), true, 10_000, lastTime), n.render(widestRows(1), true, 10_000, lastTime)
	_, rest, _ := strings.Cut(first, "<<<SESSIONYARD-BODY ")
	nonce, _, _ := strings.Cut(rest, "\n")
	if len(nonce) != 2*nonceBytes || strings.Trim(nonce, "0123456789abcdef") != "" {
		t.Errorf("nonce %q", nonce)
	}
	if first == second {
		t.Error("two notices have one nonce")
	}
}

func FuzzCutText(f *testing.F) {
	for _, seed := range []string{"", "a\n\tb", "\u202e\u200b\x00", "\U0001f600\U000e0041", "\u00e9\u2028\xff\xf0\x9f"} {
		for _, limit := range []int{0, 5, 6, 64} {
			f.Add(seed, limit)
		}
	}
	f.Fuzz(func(t *testing.T, text string, limit int) {
		limit = max(0, limit)
		var units []string
		for _, r := range text {
			units = append(units, shownRune(r))
		}
		got, left := cutText(text, limit)
		if len(got) > limit || !utf8.ValidString(got) {
			t.Fatalf("%q at %d gives %q", text, limit, got)
		}
		for _, r := range got {
			if shownRune(r) != string(r) {
				t.Fatalf("%q shows %U", text, r)
			}
		}
		count, size := 0, 0
		for count < len(units) && size+len(units[count]) <= limit {
			size += len(units[count])
			count++
		}
		if got != strings.Join(units[:count], "") || left != (count < len(units)) {
			t.Fatalf("%q at %d gives %q, %v", text, limit, got, left)
		}
	})
}
