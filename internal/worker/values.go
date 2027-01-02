// Package worker is the lifecycle worker of one joined session: it answers the frames of a package on stdin and sends the
// requests of the session.
package worker

import (
	"encoding/json/jsontext"
	jsonv2 "encoding/json/v2"
	"net/netip"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

const (
	nativeSessionIDLength   = 256
	metadataLength          = 128
	claimLimit              = 16
	receiptFeedLimit        = 50
	maxRepositoriesPerForge = 16
	maxRepositories         = 32
	workBytes               = 4096
)

var (
	harnessPattern   = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}$`)
	principalPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9-]{0,62}$`)
	// A credential, and the SHA-256 digest of one.
	hex64Pattern      = regexp.MustCompile(`^[0-9a-f]{64}$`)
	cursorPattern     = regexp.MustCompile(`^[0-9]{1,19}$`)
	uuidPattern       = regexp.MustCompile(`^(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})$`)
	momentPattern     = regexp.MustCompile(`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$`)
	repositoryPattern = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,40}(?:/[A-Za-z0-9_.-]{1,40}){0,3}/[A-Za-z0-9_.-]{1,80}$`)

	forges       = []string{"forgejo", "github", "gitlab"}
	nativeStates = []string{"idle", "busy", "unknown"}
	// Every outcome and the reasons that it may carry; nil is no reason.
	deliveryReasons = map[string][]any{
		"handed":    {nil},
		"failed":    {"native_unavailable"},
		"deferred":  {"busy", "muted", "stopped", "plan", "unknown", "offline", "stale_binding"},
		"uncertain": {"transport_ambiguous"},
	}
)

// codeError is a failure with a stable code, which is all that a parent sees of it.
type codeError string

func (e codeError) Error() string { return string(e) }

func bidiControl(r rune) bool { return r >= 0x202A && r <= 0x202E || r >= 0x2066 && r <= 0x2069 }

func validNativeSessionID(text string) bool {
	return text != "" && utf8.ValidString(text) && utf8.RuneCountInString(text) <= nativeSessionIDLength &&
		!strings.ContainsFunc(text, func(r rune) bool { return r < 32 || r == 127 || bidiControl(r) })
}

// validMetadata checks a session title or a model name. At most 128 characters are at most 512 bytes.
func validMetadata(text string) bool {
	return text != "" && utf8.ValidString(text) && utf8.RuneCountInString(text) <= metadataLength &&
		text == strings.TrimSpace(text) && !strings.ContainsFunc(text, func(r rune) bool {
		return r < 32 || r >= 127 && r < 160 || bidiControl(r) || strings.ContainsRune("\u061c\u200e\u200f\u2028\u2029", r)
	})
}

// validHeartbeat checks the decoded state of one heartbeat. An omitted title or model keeps the stored one and null
// clears it, so the caller must send the object unchanged.
func validHeartbeat(state map[string]any) bool {
	optional := 0
	for _, name := range []string{"title", "model"} {
		value, present := state[name]
		if !present {
			continue
		}
		optional++
		if text, ok := value.(string); value != nil && (!ok || !validMetadata(text)) {
			return false
		}
	}
	if value, present := state["wake_ready"]; present {
		optional++
		if _, ok := value.(bool); value != nil && !ok {
			return false
		}
	}
	native, _ := state["native_state"].(string)
	_, stopped := state["stopped"].(bool)
	_, planMode := state["plan_mode"].(bool)
	return len(state) == 3+optional && slices.Contains(nativeStates, native) && stopped && planMode
}

func validResult(outcome string, reason any) bool {
	return slices.Contains(deliveryReasons[outcome], reason)
}

// validRepositories checks a forge-to-repositories map with the server's limits. It accepts both the decoded JSON form
// of a stdin frame and the typed map of the in-process worker. It returns the normalized map (sorted and deduplicated
// repositories) and whether the value was valid.
func validRepositories(value any) (map[string][]string, bool) {
	members := map[string]any{}
	switch typed := value.(type) {
	case map[string]any:
		members = typed
	case map[string][]string:
		for forge, entries := range typed {
			items := make([]any, len(entries))
			for i, entry := range entries {
				items[i] = entry
			}
			members[forge] = items
		}
	default:
		return nil, false
	}
	total := 0
	bounded := make(map[string][]string, len(members))
	for forge, raw := range members {
		if !slices.Contains(forges, forge) {
			return nil, false
		}
		var entries []any
		switch typed := raw.(type) {
		case []any:
			entries = typed
		case []string:
			entries = make([]any, len(typed))
			for i, entry := range typed {
				entries[i] = entry
			}
		default:
			return nil, false
		}
		if len(entries) > maxRepositoriesPerForge {
			return nil, false
		}
		total += len(entries)
		seen := map[string]bool{}
		repositories := make([]string, 0, len(entries))
		for _, entry := range entries {
			text, ok := entry.(string)
			if !ok || !repositoryPattern.MatchString(text) {
				return nil, false
			}
			if !seen[text] {
				seen[text] = true
				repositories = append(repositories, text)
			}
		}
		slices.Sort(repositories)
		bounded[forge] = repositories
	}
	if total > maxRepositories {
		return nil, false
	}
	rendered, err := jsonv2.Marshal(bounded, jsontext.SpaceAfterColon(true), jsontext.SpaceAfterComma(true))
	if err != nil || len(rendered) > workBytes {
		return nil, false
	}
	return bounded, true
}

// parseUUID returns the canonical form of a UUID that is written with or without its hyphens, in any case.
func parseUUID(text string) (string, bool) {
	text = strings.ToLower(text)
	if !uuidPattern.MatchString(text) {
		return "", false
	}
	digits := strings.ReplaceAll(text, "-", "")
	return strings.Join([]string{digits[:8], digits[8:12], digits[12:16], digits[16:20], digits[20:]}, "-"), true
}

// parseFrameUUID takes a boot identifier, a claim key or an attempt from a request frame. Like the request models of the
// server, it also takes the hyphenated form in braces and as a URN, but not 32 digits there. A message or a receipt ID has parseUUID.
func parseFrameUUID(text string) (string, bool) {
	inner, special := strings.CutPrefix(text, "urn:uuid:")
	if !special && strings.HasPrefix(text, "{") && strings.HasSuffix(text, "}") {
		inner, special = text[1:max(1, len(text)-1)], true
	}
	if special && len(inner) != 36 {
		return "", false
	}
	return parseUUID(inner)
}

// canonicalUUID reports whether the text is a UUID in the one form that the server sends.
func canonicalUUID(text string) bool {
	canonical, ok := parseUUID(text)
	return ok && canonical == text
}

// parseIDs takes 1 to limit UUIDs and returns them in canonical form, sorted, each once.
func parseIDs(values []any, limit int) ([]string, bool) {
	if len(values) < 1 || len(values) > limit {
		return nil, false
	}
	ids := make([]string, len(values))
	for i, value := range values {
		text, _ := value.(string)
		id, ok := parseUUID(text)
		if !ok {
			return nil, false
		}
		ids[i] = id
	}
	slices.Sort(ids)
	return slices.Compact(ids), true
}

// parseCursor returns an event cursor without leading zeros.
func parseCursor(text string) (string, bool) {
	value, err := strconv.ParseInt(text, 10, 64)
	return strconv.FormatInt(value, 10), err == nil && cursorPattern.MatchString(text)
}

// parseMoment reads a server time, to the microsecond. One without an offset is refused.
func parseMoment(text string) (time.Time, bool) {
	moment, err := time.Parse(time.RFC3339, text)
	if err != nil || !momentPattern.MatchString(text) {
		return time.Time{}, false
	}
	_, offset := moment.Zone()
	utcYear := moment.UTC().Year()
	if moment.Year() < 1 || utcYear < 1 || utcYear > 9999 || max(offset, -offset) >= 24*60*60 {
		return time.Time{}, false
	}
	return moment.Truncate(time.Microsecond), true
}

// formatMoment writes a time as datetime.isoformat does, with the offset that it has.
func formatMoment(moment time.Time) string {
	if moment.Nanosecond() == 0 {
		return moment.Format("2006-01-02T15:04:05-07:00")
	}
	return moment.Format("2006-01-02T15:04:05.000000-07:00")
}

// validOrigin accepts a canonical origin: lower case, no default port, no path, query or user, and http only for a
// loopback address. It takes what protocol.validate_origin takes without its options.
func validOrigin(origin string) bool {
	scheme, authority, _ := strings.Cut(origin, "://")
	if scheme != "https" && scheme != "http" || strings.ContainsAny(authority, "/?#@") ||
		strings.ContainsFunc(authority, func(r rune) bool { return r <= 32 || r >= 127 || r >= 'A' && r <= 'Z' }) {
		return false
	}
	host, port, _ := strings.Cut(authority, ":")
	if strings.ContainsAny(authority, "[]") {
		inside, bracketed := strings.CutPrefix(authority, "[")
		address, rest, closed := strings.Cut(inside, "]")
		ip, err := netip.ParseAddr(address)
		if !bracketed || !closed || err != nil || !ip.Is6() || rest != "" && rest[0] != ':' {
			return false
		}
		host, port = address, strings.TrimPrefix(rest, ":")
	}
	if host == "" || scheme == "http" && host != "127.0.0.1" && host != "::1" {
		return false
	}
	if port == "" {
		return true
	}
	number, err := strconv.ParseUint(port, 10, 16)
	return err == nil && number != 0 && !(scheme == "https" && number == 443) && !(scheme == "http" && number == 80)
}
