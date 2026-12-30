package hostconfig

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"os"
	"path/filepath"
	"strings"
)

// APIClientPolicyFile is the file beside config.json that holds what each
// API client may do (vap-g8kk). It carries no secrets, so it can live in an
// install's own versioned repository and be shipped by deploy.sh
// (FLEET_API_CLIENTS_FILE), where config.json is edited on the host by hand.
// Token hashes stay in config.json: a client is the config.json entry with
// its token_sha256, and this file's entry of the same name replaces
// everything else about it (owner, contacts, repos, may_*, max_open_jobs).
const APIClientPolicyFile = "api-clients.json"

// apiClientPolicy is the file's shape: {"clients": [...]}, each entry a
// VapulaAPIClient without token_sha256.
type apiClientPolicy struct {
	Clients []VapulaAPIClient `json:"clients"`
}

// ParseAPIClientPolicy reads an api-clients.json strictly: unknown keys,
// a token_sha256, a missing or repeated name and a malformed repository are
// refused, so a typo cannot quietly widen or drop a client's access.
// deploy.sh runs it (vapula api-clients check) before the file goes live.
func ParseAPIClientPolicy(raw []byte) ([]VapulaAPIClient, error) {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.DisallowUnknownFields()
	var p apiClientPolicy
	if err := dec.Decode(&p); err != nil {
		return nil, fmt.Errorf("parse: %w", err)
	}
	if err := dec.Decode(&struct{}{}); !errors.Is(err, io.EOF) {
		return nil, errors.New("parse: more than one JSON value")
	}
	if p.Clients == nil {
		return nil, errors.New(`no "clients" list`)
	}
	seen := map[string]bool{}
	boxes := map[string]string{}
	for i, c := range p.Clients {
		switch {
		case strings.TrimSpace(c.Name) == "":
			return nil, fmt.Errorf("client %d has no name", i+1)
		case seen[c.Name]:
			return nil, fmt.Errorf("client %q is listed twice", c.Name)
		case c.TokenSHA256 != "":
			return nil, fmt.Errorf("client %q: token_sha256 belongs in config.json on the host, not here", c.Name)
		case c.MaxOpenJobs < 0:
			return nil, fmt.Errorf("client %q: max_open_jobs must not be negative", c.Name)
		}
		seen[c.Name] = true
		for _, r := range c.Repos {
			if owner, name, ok := strings.Cut(r, "/"); !ok || owner == "" || name == "" || strings.Contains(name, "/") {
				return nil, fmt.Errorf("client %q: repository %q must be owner/name (a glob such as owner/* is allowed)", c.Name, r)
			}
		}
		for _, a := range c.Contacts {
			if strings.TrimSpace(a) == "" {
				return nil, fmt.Errorf("client %q: empty contact", c.Name)
			}
		}
		for _, b := range c.Mailboxes {
			switch {
			case c.Owner:
				return nil, fmt.Errorf("client %q: an owner token has no mailboxes; give them to a scoped client", c.Name)
			case !StandingMailboxName.MatchString(b):
				return nil, fmt.Errorf("client %q: mailbox %q must be 3-48 lowercase letters, digits and dashes, starting with a letter", c.Name, b)
			case boxes[b] != "":
				return nil, fmt.Errorf("client %q: mailbox %q is already %q's", c.Name, b, boxes[b])
			}
			boxes[b] = c.Name
		}
	}
	return p.Clients, nil
}

// applyAPIClientPolicy gives each config.json client the policy entry of
// its name, keeping its token hash. A client the policy does not name keeps
// what config.json says. Policy entries with no config.json client cannot
// sign in, and are returned so the caller can say so.
func applyAPIClientPolicy(clients []VapulaAPIClient, policy []VapulaAPIClient) (unmatched []string) {
	byName := make(map[string]VapulaAPIClient, len(policy))
	for _, p := range policy {
		byName[p.Name] = p
	}
	used := map[string]bool{}
	for i, c := range clients {
		p, ok := byName[c.Name]
		if !ok {
			continue
		}
		p.TokenSHA256 = c.TokenSHA256
		p.FromPolicyFile = true
		clients[i] = p
		used[c.Name] = true
	}
	for _, p := range policy {
		if !used[p.Name] {
			unmatched = append(unmatched, p.Name)
		}
	}
	return unmatched
}

// loadAPIClientPolicy applies the api-clients.json in dir, if there is one,
// to cfg. A file that cannot be read or parsed is logged and ignored: the
// clients keep their config.json values rather than losing access.
func loadAPIClientPolicy(dir string, cfg *VapulaConfig) {
	path := filepath.Join(dir, APIClientPolicyFile)
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return
	}
	if err != nil {
		log.Printf("vapula: %s not applied, clients keep their config.json settings: %v", path, err)
		return
	}
	policy, err := ParseAPIClientPolicy(raw)
	if err != nil {
		log.Printf("vapula: %s not applied, clients keep their config.json settings: %v", path, err)
		return
	}
	for _, name := range applyAPIClientPolicy(cfg.APIClients, policy) {
		log.Printf("vapula: %s names client %q, which has no token in config.json; it cannot sign in", path, name)
	}
}
