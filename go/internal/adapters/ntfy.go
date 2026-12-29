package adapters

import (
	"context"
	"fmt"
	"net/http"
	"strings"
	"time"
)

// NtfyClient pushes a notice to a phone through an ntfy server (vap-yk2y.3).
// URL is the full topic URL (https://ntfy.example.net/<topic>); Token, when
// set, is sent as a bearer token, and an open topic needs none.
type NtfyClient struct {
	URL   string
	Token string
	HTTP  *http.Client
}

// NtfyMessage is one push: Priority is ntfy's min, low, default, high or
// urgent; Click is a link the notice opens.
type NtfyMessage struct {
	Title    string
	Message  string
	Priority string
	Tags     []string
	Click    string
}

// NtfyMessageMax is the largest message ntfy delivers as it stands; it
// turns a longer message into an attachment. Pages are written to fit (the
// waiting-fault page budgets its lines), and Push still keeps one to this.
const NtfyMessageMax = 4000

// ellipsis marks a page cut back to whole lines or whole sentences.
const ellipsis = "…"

// tooLongPage replaces a page whose first sentence alone is longer than the
// pager's limit: cutting it would end mid-sentence, which no page does
// (vap-i6ch). It stands in for the whole message, complete and short.
const tooLongPage = "This page from Vapula is too long to read on a phone. Open Vapula to read all of it."

// Push sends m, retrying once on a network error or a 5xx answer. Header
// values are kept to one line of ASCII: net/http refuses anything else.
func (c NtfyClient) Push(ctx context.Context, m NtfyMessage) error {
	msg := wholeLines(m.Message, NtfyMessageMax)
	build := func() (*http.Request, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(c.URL, "/"), strings.NewReader(msg))
		if err != nil {
			return nil, err
		}
		if t := asciiLine(m.Title, 120); t != "" {
			req.Header.Set("Title", t)
		}
		switch m.Priority {
		case "min", "low", "default", "high", "urgent":
			req.Header.Set("Priority", m.Priority)
		}
		if len(m.Tags) > 0 {
			req.Header.Set("Tags", asciiLine(strings.Join(m.Tags, ","), 100))
		}
		if m.Click != "" {
			req.Header.Set("Click", asciiLine(m.Click, 500))
		}
		if c.Token != "" {
			req.Header.Set("Authorization", "Bearer "+c.Token)
		}
		return req, nil
	}
	return sendOnceMore(c.client(), build, "ntfy")
}

func (c NtfyClient) client() *http.Client {
	if c.HTTP != nil {
		return c.HTTP
	}
	return NewHTTPClient(10 * time.Second)
}

// wholeLines is s kept to at most max bytes without cutting a sentence off:
// a message longer than the limit ends at its last whole line before the
// limit, or — when no whole line fits — at the end of its last whole
// sentence, and never inside a character. The cut is marked with "…" so the
// owner knows the page went on (vap-i6ch: pages are written one sentence per
// line). A first sentence longer than the whole limit has no place on the
// phone undivided: tooLongPage replaces it rather than ending mid-sentence.
func wholeLines(s string, max int) string {
	if len(s) <= max {
		return s
	}
	limit := max - len(ellipsis)
	if i := strings.LastIndexByte(s[:limit], '\n'); i > 0 {
		return strings.TrimRight(s[:i], " \t\r") + ellipsis
	}
	// No whole line fits: the first line runs past the page. Keep as much of
	// its whole sentences as fits; a sentence with no end within the page is
	// not kept at all, for the fallback to stand in for the cut.
	if i := strings.LastIndex(s[:limit], ". "); i > 0 {
		return s[:i+1] + ellipsis
	}
	return tooLongPage
}

// asciiLine is text on one line of printable ASCII, at most max bytes.
func asciiLine(text string, max int) string {
	var b strings.Builder
	for _, r := range strings.Join(strings.Fields(text), " ") {
		if r < 0x20 || r > 0x7e {
			r = '?'
		}
		b.WriteRune(r)
	}
	out := b.String()
	if len(out) > max {
		out = out[:max]
	}
	return out
}

// sendOnceMore sends the request build makes and retries it once on a
// network error or a 5xx answer; any other non-2xx answer fails at once.
// Errors name the service and the status only, never the URL or a token.
func sendOnceMore(client *http.Client, build func() (*http.Request, error), service string) error {
	var last error
	for attempt := 0; attempt < 2; attempt++ {
		req, err := build()
		if err != nil {
			return fmt.Errorf("%s: %w", service, err)
		}
		resp, err := client.Do(req)
		if err != nil {
			if req.Context().Err() != nil {
				return fmt.Errorf("%s: %w", service, req.Context().Err())
			}
			last = fmt.Errorf("%s: request failed", service)
			continue
		}
		_ = resp.Body.Close()
		if resp.StatusCode >= 200 && resp.StatusCode < 300 {
			return nil
		}
		last = fmt.Errorf("%s: HTTP %d", service, resp.StatusCode)
		if resp.StatusCode < 500 {
			return last
		}
	}
	return last
}
