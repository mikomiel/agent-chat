package worker

import (
	"encoding/base64"
	"encoding/hex"
	jsonv1 "encoding/json"
	"encoding/json/jsontext"
	"encoding/json/v2"
	"html"
	"maps"
	"regexp"
	"slices"
	"strconv"
	"strings"
)

const redacted = "[REDACTED]"

var (
	jsonEscape = regexp.MustCompile(`\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4}\\u[0-9a-fA-F]{4}|u[0-9a-fA-F]{4})`)
	htmlEntity = regexp.MustCompile(`&(?:#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[A-Za-z][A-Za-z0-9]+;)`)
	urlPercent = regexp.MustCompile(`(?:%[0-9a-fA-F]{2})+`)
	urlPlus    = regexp.MustCompile(`(?:%[0-9a-fA-F]{2})+|\+`)
	base64Run  = regexp.MustCompile(`[A-Za-z0-9+/_-]+={0,2}`)
	hexRun     = regexp.MustCompile(`[0-9a-fA-F]+`)
	// The characters of str.isspace.
	whitespace = regexp.MustCompile(`[\s\v\x1c-\x1f\x{85}\p{Z}]`)

	urlAlphabet = strings.NewReplacer("+", "-", "/", "_")
)

// redactor removes accidental reflections of credentials from a reply: literal, split by whitespace, or in one layer
// of JSON escapes, percent-encoding, HTML entities, Base64 or hex. It is the redact_value of agent_chat/client.py. It
// does not defeat a server that hides a credential on purpose.
type redactor struct {
	// Each is nil when no secret is long enough for it.
	literal, compact, encoded *regexp.Regexp

	shortest int  // bytes of the shortest secret in encoded
	spaced   bool // a secret has a space, so a plus sign can stand for it
	opaque   bool // a secret is not ASCII: redact every string whole
}

func newRedactor(secrets ...string) *redactor {
	r := &redactor{}
	var literal, compact, encoded []string
	for _, secret := range secrets {
		if secret == "" {
			continue
		}
		// A credential is ASCII. The patterns below do not cover each case form of another text.
		if strings.ContainsFunc(secret, func(c rune) bool { return c > 126 }) {
			r.opaque = true
			return r
		}
		literal = append(literal, secret)
		if joined := whitespace.ReplaceAllString(secret, ""); len(joined) >= 6 {
			compact = append(compact, joined)
		}
		if len(secret) >= 4 {
			encoded = append(encoded, secret)
		}
		r.spaced = r.spaced || strings.Contains(secret, " ")
	}
	r.literal, r.compact, r.encoded = anyOf(literal), anyOf(compact), anyOf(encoded)
	if len(encoded) > 0 {
		r.shortest = len(encoded[len(encoded)-1]) // anyOf sorted it
	}
	return r
}

// anyOf matches each text in any case and prefers the longest. It sorts texts.
func anyOf(texts []string) *regexp.Regexp {
	if len(texts) == 0 {
		return nil
	}
	slices.SortFunc(texts, func(a, b string) int { return len(b) - len(a) })
	patterns := make([]string, len(texts))
	for i, text := range texts {
		patterns[i] = regexp.QuoteMeta(text)
	}
	// Python also takes the Turkish letters for an i.
	letters := strings.NewReplacer("i", "[i\u0130\u0131]", "I", "[i\u0130\u0131]")
	return regexp.MustCompile("(?i)" + letters.Replace(strings.Join(patterns, "|")))
}

// redact returns a copy of a decoded JSON value without the secrets. A key that becomes equal to another one gets a
// number. A value of any other type is redacted whole, because the secrets could hide in it.
func (r *redactor) redact(value any) any {
	switch value := value.(type) {
	case nil, bool, int, int64, float64, jsonv1.Number:
		return value
	case string:
		return r.scan(value)
	case []any:
		items := make([]any, len(value))
		for i, item := range value {
			items[i] = r.redact(item)
		}
		return items
	case map[string]any:
		members := make(map[string]any, len(value))
		taken := func(name string) bool {
			_, before := value[name]
			_, now := members[name]
			return before || now
		}
		for _, name := range slices.Sorted(maps.Keys(value)) {
			clean := r.scan(name)
			if clean != name && taken(clean) {
				number := 2
				for taken(clean + "#" + strconv.Itoa(number)) {
					number++
				}
				clean += "#" + strconv.Itoa(number)
			}
			members[clean] = r.redact(value[name])
		}
		return members
	default:
		return redacted
	}
}

// span is a range of bytes in the scanned text.
type span struct{ start, end int }

func (r *redactor) scan(text string) string {
	if r.opaque && text != "" {
		return redacted
	}
	if r.literal == nil || text == "" {
		return text
	}
	var hits []span
	for _, at := range r.literal.FindAllStringIndex(text, -1) {
		hits = append(hits, span{at[0], at[1]})
	}
	search := func(secrets, code *regexp.Regexp, decode func(string) string) {
		decoded, origin := decodeEach(text, code, decode)
		for _, at := range secrets.FindAllStringIndex(decoded, -1) {
			hits = append(hits, span{origin[at[0]].start, origin[at[1]-1].end})
		}
	}
	if r.compact != nil {
		search(r.compact, whitespace, func(string) string { return "" })
	}
	if strings.Contains(text, `\`) {
		search(r.literal, jsonEscape, decodeJSONEscape)
	}
	if strings.Contains(text, "%") {
		search(r.literal, urlPercent, decodeURL)
	}
	if r.spaced && strings.ContainsAny(text, "%+") {
		search(r.literal, urlPlus, decodeURL)
	}
	if strings.Contains(text, "&") {
		search(r.literal, htmlEntity, decodeEntity)
	}
	if r.encoded != nil {
		hits = r.scanBase64(text, hits)
		hits = r.scanHex(text, hits)
	}
	return replaceSpans(text, hits)
}

// decodeEach replaces each match of code. The second result gives, for each byte of the first, the range of text that
// it comes from: a decoded byte comes from its whole match. Both are empty when nothing changes.
func decodeEach(text string, code *regexp.Regexp, decode func(string) string) (string, []span) {
	matches := code.FindAllStringIndex(text, -1)
	if len(matches) == 0 {
		return "", nil
	}
	var decoded strings.Builder
	origin := make([]span, 0, len(text))
	position := 0
	keep := func(end int) {
		decoded.WriteString(text[position:end])
		for ; position < end; position++ {
			origin = append(origin, span{position, position + 1})
		}
	}
	for _, match := range matches {
		keep(match[0])
		raw := text[match[0]:match[1]]
		plain := decode(raw)
		if plain == raw {
			keep(match[1])
			continue
		}
		decoded.WriteString(plain)
		origin = append(origin, slices.Repeat([]span{{match[0], match[1]}}, len(plain))...)
		position = match[1]
	}
	keep(len(text))
	return decoded.String(), origin
}

func decodeJSONEscape(raw string) string {
	var plain string
	if json.Unmarshal([]byte(`"`+raw+`"`), &plain, jsontext.AllowInvalidUTF8(true)) != nil {
		return raw
	}
	return plain
}

func decodeURL(raw string) string {
	if raw == "+" {
		return " "
	}
	plain, err := hex.DecodeString(strings.ReplaceAll(raw, "%", ""))
	if err != nil {
		return raw
	}
	return string(plain)
}

// decodeEntity is html.unescape for one entity. Unlike Go, Python drops a reference to a control character or to a
// code point that is no character, so one that splits a secret must not hide it.
func decodeEntity(raw string) string {
	digits, numeric := strings.CutPrefix(strings.TrimSuffix(raw, ";"), "&#")
	if !numeric {
		return html.UnescapeString(raw)
	}
	base := 10
	if digits[0] == 'x' || digits[0] == 'X' {
		digits, base = digits[1:], 16
	}
	code, err := strconv.ParseUint(digits, base, 21)
	switch {
	case err != nil || code == 0:
		return "\uFFFD"
	case code < 32 && !strings.ContainsRune("\t\n\f\r", rune(code)), code == 127,
		code >= 0xFDD0 && code <= 0xFDEF, code&0xFFFE == 0xFFFE && code <= 0x10FFFF:
		return ""
	}
	return string(rune(code))
}

// scanBase64 decodes each run at each of the four offsets that its groups can have.
func (r *redactor) scanBase64(text string, hits []span) []span {
	shortest := (r.shortest*4 + 2) / 3
	for _, run := range base64Run.FindAllStringIndex(text, -1) {
		for start := run[0]; start < run[0]+4 && run[1]-start >= shortest; start++ {
			tail := strings.TrimRight(text[start:run[1]], "=")
			if len(tail)%4 == 1 {
				tail = tail[:len(tail)-1]
			}
			plain, err := base64.RawURLEncoding.DecodeString(urlAlphabet.Replace(tail))
			if err != nil {
				continue
			}
			for _, at := range r.encoded.FindAllIndex(plain, -1) {
				hits = append(hits, span{start + at[0]/3*4, min(run[1], start+((at[1]-1)/3+1)*4)})
			}
		}
	}
	return hits
}

func (r *redactor) scanHex(text string, hits []span) []span {
	for _, run := range hexRun.FindAllStringIndex(text, -1) {
		for start := run[0]; start < run[0]+2 && run[1]-start >= r.shortest*2; start++ {
			plain, err := hex.DecodeString(text[start : run[1]-(run[1]-start)%2])
			if err != nil {
				continue
			}
			for _, at := range r.encoded.FindAllIndex(plain, -1) {
				hits = append(hits, span{start + at[0]*2, start + at[1]*2})
			}
		}
	}
	return hits
}

// replaceSpans puts one mark in place of each group of spans that overlap or touch.
func replaceSpans(text string, hits []span) string {
	slices.SortFunc(hits, func(a, b span) int { return a.start - b.start })
	var out strings.Builder
	position := 0
	for i := 0; i < len(hits); {
		end := hits[i].end
		out.WriteString(text[position:hits[i].start] + redacted)
		for ; i < len(hits) && hits[i].start <= end; i++ {
			end = max(end, hits[i].end)
		}
		position = end
	}
	return out.String() + text[position:]
}
