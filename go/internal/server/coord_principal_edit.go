package server

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// CoordPrincipalEdit adds, changes or revokes one coordination principal in
// config.json (vapula coord-principal; vap-d4uo). Nil lists and an empty
// actor leave an existing principal's values as they are.
type CoordPrincipalEdit struct {
	ID         string
	Repos      []string // owner/name globs; a new principal needs one
	Scopes     []string // default register and discover
	BeadsActor string   // unique per principal; needed for beads:claim and delegation
	Revoke     bool     // remove the principal
	Enable     bool     // set coordination.enabled
}

var coordPrincipalID = regexp.MustCompile(`^[a-z0-9-]{1,40}$`)

// coordScopes are the scopes a principal may hold.
var coordScopes = map[string]bool{
	scopeRegister: true, scopeDiscover: true, scopeMessage: true, scopeMessageAny: true,
	scopeBeadsClaim: true, scopeDelegOffer: true, scopeDelegTake: true,
}

// EditCoordPrincipal applies e to the config.json at path, keeping every
// other key as it is, and returns the principal's new token: it is shown
// once and only its SHA-256 is stored. Every change but a revoke rotates the
// token. Nothing is written when the edit is refused. vapulad reads
// principals at start, so a change applies after it restarts.
func EditCoordPrincipal(path string, e CoordPrincipalEdit) (string, error) {
	if !coordPrincipalID.MatchString(e.ID) {
		return "", errors.New("principal name must be 1-40 of a-z, 0-9 and -")
	}
	for _, s := range e.Scopes {
		if !coordScopes[s] {
			return "", fmt.Errorf("unknown scope %q", s)
		}
	}
	for _, r := range e.Repos {
		if owner, name, ok := strings.Cut(r, "/"); !ok || owner == "" || name == "" || strings.Contains(name, "/") {
			return "", fmt.Errorf("repository %q must be owner/name (a glob such as owner/* is allowed)", r)
		}
	}
	data := map[string]any{}
	raw, err := os.ReadFile(path)
	switch {
	case err == nil:
		if err := json.Unmarshal(raw, &data); err != nil {
			return "", fmt.Errorf("read %s: %w", path, err)
		}
	case !errors.Is(err, os.ErrNotExist):
		return "", err
	}
	coord, _ := data["coordination"].(map[string]any)
	if coord == nil {
		coord = map[string]any{}
		data["coordination"] = coord
	}
	list, _ := coord["principals"].([]any)
	at := -1
	for i, p := range list {
		if m, ok := p.(map[string]any); ok && m["id"] == e.ID {
			at = i
		}
	}
	token := ""
	if e.Revoke {
		if at < 0 {
			return "", fmt.Errorf("no coordination principal %s; nothing changed", e.ID)
		}
		list = append(list[:at], list[at+1:]...)
	} else {
		var entry map[string]any
		if at < 0 {
			if len(e.Repos) == 0 {
				return "", errors.New("a new principal needs at least one --repo")
			}
			entry = map[string]any{"id": e.ID, "scopes": []any{scopeRegister, scopeDiscover}}
			list = append(list, entry)
		} else {
			entry = list[at].(map[string]any)
		}
		if e.Repos != nil {
			entry["repos"] = e.Repos
		}
		if e.Scopes != nil {
			entry["scopes"] = e.Scopes
		}
		if e.BeadsActor != "" {
			for _, p := range list {
				if m, ok := p.(map[string]any); ok && m["id"] != e.ID && m["beads_actor"] == e.BeadsActor {
					return "", fmt.Errorf("beads actor %q is already %v's; each principal needs its own", e.BeadsActor, m["id"])
				}
			}
			entry["beads_actor"] = e.BeadsActor
		}
		b := make([]byte, 24)
		if _, err := rand.Read(b); err != nil {
			return "", err
		}
		token = "vc-" + hex.EncodeToString(b)
		sum := sha256.Sum256([]byte(token))
		entry["token_sha256"] = hex.EncodeToString(sum[:])
	}
	coord["principals"] = list
	if e.Enable {
		coord["enabled"] = true
	}
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return "", err
	}
	// The result must load as vapulad reads it.
	var check VapulaConfig
	if err := json.Unmarshal(out, &check); err != nil {
		return "", fmt.Errorf("refused, nothing changed: %w", err)
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return "", err
	}
	tmp := path + ".coord-edit"
	if err := os.WriteFile(tmp, append(out, '\n'), 0o600); err != nil {
		return "", err
	}
	if err := os.Rename(tmp, path); err != nil {
		_ = os.Remove(tmp)
		return "", err
	}
	return token, nil
}
