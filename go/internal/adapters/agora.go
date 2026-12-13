package adapters

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"regexp"
	"strings"
	"time"
)

// AgoraClient posts to an Agora feed (POST /api/posts with a bearer token;
// vap-yk2y.3). Agora keeps no idempotency key: every call makes a post, so
// callers decide once whether to post.
type AgoraClient struct {
	URL   string // the server's base URL
	Token string
	HTTP  *http.Client
}

// AgoraPost is one post. Agora wants a link or a body; Tag is one word
// matching ^[a-z0-9_-]{1,32}$.
type AgoraPost struct {
	Headline string `json:"headline"`
	Summary  string `json:"summary,omitempty"`
	Link     string `json:"link,omitempty"`
	Body     string `json:"body,omitempty"`
	Tag      string `json:"tag,omitempty"`
}

var agoraTag = regexp.MustCompile(`^[a-z0-9_-]{1,32}$`)

const (
	agoraHeadlineMax = 200
	agoraSummaryMax  = 500
	agoraBodyMax     = 200 << 10 // under Agora's 256 KiB
)

// Post sends p, trimmed to Agora's limits, retrying once on a network error
// or a 5xx answer. A tag Agora would refuse is left off.
func (c AgoraClient) Post(ctx context.Context, p AgoraPost) error {
	p.Headline = truncateRunes(strings.Join(strings.Fields(p.Headline), " "), agoraHeadlineMax)
	p.Summary = truncateRunes(p.Summary, agoraSummaryMax)
	p.Body = truncateRunes(p.Body, agoraBodyMax)
	if p.Tag = strings.ToLower(p.Tag); !agoraTag.MatchString(p.Tag) {
		p.Tag = ""
	}
	if !strings.HasPrefix(p.Link, "http://") && !strings.HasPrefix(p.Link, "https://") {
		p.Link = ""
	}
	raw, err := json.Marshal(p)
	if err != nil {
		return err
	}
	build := func() (*http.Request, error) {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, strings.TrimRight(c.URL, "/")+"/api/posts", bytes.NewReader(raw))
		if err != nil {
			return nil, err
		}
		req.Header.Set("Content-Type", "application/json")
		if c.Token != "" {
			req.Header.Set("Authorization", "Bearer "+c.Token)
		}
		return req, nil
	}
	client := c.HTTP
	if client == nil {
		client = NewHTTPClient(15 * time.Second)
	}
	return sendOnceMore(client, build, "agora")
}

func truncateRunes(s string, max int) string {
	if r := []rune(s); len(r) > max {
		return string(r[:max])
	}
	return s
}
