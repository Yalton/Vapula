package server

import (
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
)

// forgeRepoInfo is what beads discovery needs from a Forgejo repository: the
// beads database its .fleet.json names and the names at its top level, used
// to tell which repository a bead from a shared database belongs to.
type forgeRepoInfo struct {
	updatedAt string
	database  string
	roots     map[string]bool
	// fleet is the repository's .fleet.json, nil when it has none.
	fleet []byte
	// unread marks a read that failed: fleet and database are unknown, not
	// absent.
	unread bool
}

// forgeRepoInfoCache re-reads a repository only when its updated_at changes,
// so the 30-second intake poll does not refetch every repository.
type forgeRepoInfoCache struct {
	mu    sync.Mutex
	repos map[string]forgeRepoInfo
}

var forgeRepoInfos = &forgeRepoInfoCache{repos: map[string]forgeRepoInfo{}}

func (c *forgeRepoInfoCache) get(client *http.Client, forgeURL, token, fullName, branch, updatedAt string) forgeRepoInfo {
	c.mu.Lock()
	cached, ok := c.repos[fullName]
	c.mu.Unlock()
	if ok && cached.updatedAt == updatedAt && updatedAt != "" {
		return cached
	}
	info, err := fetchForgeRepoInfo(client, forgeURL, token, fullName, branch)
	info.updatedAt = updatedAt
	if err != nil {
		info.unread = !errors.Is(err, errForgeNotFound)
		return info // not cached: retried next poll
	}
	c.mu.Lock()
	c.repos[fullName] = info
	c.mu.Unlock()
	return info
}

// fetchForgeRepoInfo reads a repository's top-level names and .fleet.json on
// branch (the default branch when empty) without a checkout.
func fetchForgeRepoInfo(client *http.Client, forgeURL, token, fullName, branch string) (forgeRepoInfo, error) {
	info := forgeRepoInfo{roots: map[string]bool{}}
	base := strings.TrimRight(forgeURL, "/") + "/api/v1/repos/" + fullName
	ref := ""
	if branch != "" {
		ref = "?ref=" + url.QueryEscape(branch)
	}
	var listing []struct {
		Name string `json:"name"`
	}
	if err := forgeGetJSON(client, token, base+"/contents"+ref, &listing); err != nil {
		return info, err
	}
	for _, e := range listing {
		info.roots[e.Name] = true
	}
	if info.roots[".fleet.json"] {
		var file struct {
			Content  string `json:"content"`
			Encoding string `json:"encoding"`
		}
		if err := forgeGetJSON(client, token, base+"/contents/.fleet.json"+ref, &file); err != nil {
			return info, err
		}
		info.fleet = decodeContent(file.Content, file.Encoding)
		info.database = fleetBeadsDatabase(info.fleet)
	}
	return info, nil
}

// errForgeNotFound is a 404 from the forge: the repository or file is not
// there, which is an answer, not a failed read.
var errForgeNotFound = errors.New("not found")

func forgeGetJSON(client *http.Client, token, u string, v any) error {
	req, err := http.NewRequest(http.MethodGet, u, nil)
	if err != nil {
		return err
	}
	req.Header.Set("Authorization", "token "+token)
	resp, err := client.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode == http.StatusNotFound {
		return fmt.Errorf("GET %s: %s: %w", u, resp.Status, errForgeNotFound)
	}
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("GET %s: %s", u, resp.Status)
	}
	return json.NewDecoder(resp.Body).Decode(v)
}

// decodeContent returns a file body as the Forgejo contents API returns it
// (usually base64); nil when it cannot be decoded.
func decodeContent(content, encoding string) []byte {
	if encoding != "base64" {
		return []byte(content)
	}
	decoded, err := decodeBase64Lenient(content)
	if err != nil {
		return nil
	}
	return decoded
}

// fleetTierAgent returns the agent a .fleet.json "tier" sends unlabelled beads
// to: the frontier agent for "frontier", the local agent for "local" and the
// retired "local-coder", "" when the key is absent or unknown (vap-ygek.6).
func fleetTierAgent(raw []byte) string {
	var fj struct {
		Tier string `json:"tier"`
	}
	if raw == nil || json.Unmarshal(raw, &fj) != nil {
		return ""
	}
	switch strings.ToLower(strings.TrimSpace(fj.Tier)) {
	case "frontier":
		return "frontier"
	case "local", "local-coder":
		return "local"
	}
	return ""
}

// fleetLadder returns .fleet.json ladder as agent IDs, bottom first, with
// tier names mapped as fleetTierAgent maps tier and repeats dropped:
// [local-coder, local] is [local]. Python counted claude, codex and
// antigravity as frontier too. Unknown names are skipped.
func fleetLadder(raw []byte) []string {
	var fj struct {
		Ladder []string `json:"ladder"`
	}
	if raw == nil || json.Unmarshal(raw, &fj) != nil {
		return nil
	}
	var out []string
	for _, tier := range fj.Ladder {
		agent := ""
		switch strings.ToLower(strings.TrimSpace(tier)) {
		case "local", "local-coder", "local-small":
			agent = "local"
		case "frontier", "claude", "codex", "antigravity":
			agent = "frontier"
		}
		if agent != "" && !slices.Contains(out, agent) {
			out = append(out, agent)
		}
	}
	return out
}

// fleetNoJourneyWalk reports whether a .fleet.json body sets
// "journey_walk": false, which closes finished epics without walking them
// (intake epic_walk.go). Absent, or any other value, leaves the walk on.
func fleetNoJourneyWalk(raw []byte) bool {
	var fj struct {
		JourneyWalk *bool `json:"journey_walk"`
	}
	return raw != nil && json.Unmarshal(raw, &fj) == nil && fj.JourneyWalk != nil && !*fj.JourneyWalk
}

// fleetBeadsDatabase returns beads.database from a .fleet.json body.
func fleetBeadsDatabase(raw []byte) string {
	var fj struct {
		Beads struct {
			Database string `json:"database"`
		} `json:"beads"`
	}
	if raw == nil || json.Unmarshal(raw, &fj) != nil {
		return ""
	}
	return strings.TrimSpace(fj.Beads.Database)
}

// stubDatabase reads dolt_database from a server-mode stub's metadata.json.
func stubDatabase(dir string) string {
	raw, err := os.ReadFile(filepath.Join(dir, ".beads", "metadata.json"))
	if err != nil {
		return ""
	}
	var meta struct {
		Database string `json:"dolt_database"`
	}
	if json.Unmarshal(raw, &meta) != nil {
		return ""
	}
	return strings.TrimSpace(meta.Database)
}

func decodeBase64Lenient(s string) ([]byte, error) {
	return base64.StdEncoding.DecodeString(strings.Join(strings.Fields(s), ""))
}
