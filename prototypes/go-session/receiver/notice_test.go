package receiver

import (
	"encoding/json"
	"os"
	"slices"
	"strings"
	"testing"
)

func vectors(t *testing.T, name string, into any) {
	raw, err := os.ReadFile("../../../integrations/" + name)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, into); err != nil {
		t.Fatal(err)
	}
}

func routeOr(route string) string {
	if route == "" {
		return "cli"
	}
	return route
}

// encoding/json turns an unpaired surrogate escape into U+FFFD before the renderer sees it, so these two vectors can not
// pass without another JSON reader. This is a known difference of the prototype, not a pass.
var knownDifferences = set("lone-surrogates-in-the-input-are-escaped",
	"binding-line-is-compact-json-with-controls-and-lone-surrogates-escaped")

// The vectors that set another body cap are skipped: the package never sets one, so the port has no such option.
func TestNoticeVectors(t *testing.T) {
	var data struct {
		Notices []struct {
			Name, Python, Nonce, Route string
			AdmittedAt                 any `json:"admitted_at"`
			Bodies                     bool
			Joined                     object
			Bound                      int
			Cap                        *int
			Rows                       []any
			Expected                   []string
		}
		Packs []struct {
			Name, Python, Route string
			Joined, Pending     object
			Bound               int
			Cap                 *int
			Expected            []string
		}
	}
	vectors(t, "notice-vectors.json", &data)
	ran, skipped := 0, 0
	for _, v := range data.Notices {
		if v.Cap != nil && *v.Cap != noticeBodyBytes {
			skipped++
			continue
		}
		ran++
		got := renderNotice(v.Joined, v.Python, v.Rows, noticeOptions{v.Bodies, v.Bound, str(v.AdmittedAt), routeOr(v.Route), v.Nonce})
		if want := strings.Join(v.Expected, "\n"); (got != want) != knownDifferences[v.Name] {
			t.Errorf("%s:\n got %q\nwant %q", v.Name, got, want)
		}
	}
	for _, v := range data.Packs {
		if v.Cap != nil && *v.Cap != noticeBodyBytes {
			skipped++
			continue
		}
		ran++
		ids := []string{}
		list, _ := v.Pending["messages"].([]any)
		for _, id := range list {
			ids = append(ids, str(id))
		}
		if got := packCandidates(ids, v.Pending, v.Joined, v.Python, v.Bound, routeOr(v.Route)); !slices.Equal(got, v.Expected) {
			t.Errorf("%s: got %d ids, want %d", v.Name, len(got), len(v.Expected))
		}
	}
	t.Logf("%d vectors compared, %d with another cap skipped, %d known differences", ran, skipped, len(knownDifferences))
}

func TestReceiptVectors(t *testing.T) {
	var data struct {
		Receipts []struct {
			Name     string
			Rows     any
			Budget   int
			Expected *struct{ Text, IDs []string }
		}
	}
	vectors(t, "receipt-vectors.json", &data)
	for _, v := range data.Receipts {
		rows, _ := v.Rows.([]any)
		text, ids := renderReceiptNotice(rows, v.Budget)
		if v.Expected == nil {
			if text != "" {
				t.Errorf("%s: got %q, want nothing", v.Name, text)
			}
		} else if text != strings.Join(v.Expected.Text, "\n") || !slices.Equal(ids, v.Expected.IDs) {
			t.Errorf("%s: got %q %v", v.Name, text, ids)
		}
	}
}
