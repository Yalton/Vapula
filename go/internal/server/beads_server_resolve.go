package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// Finding a repository's beads on the shared Dolt server (vap-nc24).
//
// vapulad reaches a repository's beads through a stub workspace under
// ~/agent-fleet/beads (a .beads folder whose metadata.json points at the
// repository's database on the shared server). When a repository has no
// stub yet, beadsDirFromServer looks for a database named after it on the
// server that the existing stubs use, and writes the stub itself, so a
// repository whose beads already live on the server needs no enrollment step.

// serverDBCacheTTL is how long the server's database list is reused, so a
// burst of requests for an unknown repository runs `bd sql` once.
const serverDBCacheTTL = 2 * time.Minute

var serverDBCache struct {
	sync.Mutex
	template string
	dbs      []string
	at       time.Time
}

// serverStubTemplate is a stub under root whose metadata.json is in server
// mode, to copy the server's host, user and port from ("" when none).
func serverStubTemplate(root string) string {
	entries, err := os.ReadDir(root)
	if err != nil {
		return ""
	}
	for _, e := range entries {
		if !e.IsDir() || strings.HasPrefix(e.Name(), ".") {
			continue
		}
		dir := filepath.Join(root, e.Name())
		meta, err := readStubMetadata(dir)
		if err != nil || meta["dolt_mode"] != "server" {
			continue
		}
		if _, err := os.Stat(filepath.Join(dir, ".beads", "dolt-server.port")); err != nil {
			continue
		}
		return dir
	}
	return ""
}

func readStubMetadata(dir string) (map[string]any, error) {
	raw, err := os.ReadFile(filepath.Join(dir, ".beads", "metadata.json"))
	if err != nil {
		return nil, err
	}
	var meta map[string]any
	if err := json.Unmarshal(raw, &meta); err != nil {
		return nil, err
	}
	return meta, nil
}

// serverDatabases lists the shared server's databases through template,
// cached for serverDBCacheTTL.
func serverDatabases(template string) []string {
	serverDBCache.Lock()
	defer serverDBCache.Unlock()
	if serverDBCache.template == template && time.Since(serverDBCache.at) < serverDBCacheTTL {
		return serverDBCache.dbs
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	dbs, err := adapters.CLIBeadsClient{}.ServerDatabases(ctx, template)
	if err != nil {
		return nil // not cached: the next request tries again
	}
	serverDBCache.template, serverDBCache.dbs, serverDBCache.at = template, dbs, time.Now()
	return dbs
}

// beadsDirFromServer writes and returns a stub for the repository named name
// when the shared server has a database for it, or returns "".
func beadsDirFromServer(root, name string) string {
	template := serverStubTemplate(root)
	if template == "" {
		return ""
	}
	want := normRepoKey(name)
	db := ""
	for _, d := range serverDatabases(template) {
		if normRepoKey(d) == want {
			db = d
			if d == name {
				break
			}
		}
	}
	if db == "" {
		return ""
	}
	return beadsDirForDatabase(root, name, db)
}

// stubForDatabase is the stub under root that points at database db, or "".
func stubForDatabase(root, db string) string {
	entries, err := os.ReadDir(root)
	if err != nil {
		return ""
	}
	var found []string
	for _, e := range entries {
		if !e.IsDir() || strings.HasPrefix(e.Name(), ".") {
			continue
		}
		dir := filepath.Join(root, e.Name())
		if stubDatabase(dir) == db {
			found = append(found, dir)
		}
	}
	return preferServerFolder(found)
}

// preferServerFolder is the first of dirs on the shared server, else the first
// of them, or "". An old local folder must not hide the shared database of the
// same repository (vap-z72iz).
func preferServerFolder(dirs []string) string {
	for _, dir := range dirs {
		if meta, err := readStubMetadata(dir); err == nil && meta["dolt_mode"] == "server" {
			return dir
		}
	}
	if len(dirs) > 0 {
		return dirs[0]
	}
	return ""
}

// beadsDirForDatabase writes and returns a stub server-<name> for database db when the
// shared server has it, or returns "".
func beadsDirForDatabase(root, name, db string) string {
	template := serverStubTemplate(root)
	if template == "" || !slices.Contains(serverDatabases(template), db) {
		return ""
	}
	dir, err := writeServerStub(root, template, name, db)
	if err != nil {
		log.Printf("beads folder for %s (database %s): %v", name, db, err)
		return ""
	}
	return dir
}

// writeServerStub builds the stub for db in a scratch folder, checks that bd
// can read the database through it, and moves it into place as
// server-<name>.
func writeServerStub(root, template, name, db string) (string, error) {
	meta, err := readStubMetadata(template)
	if err != nil {
		return "", err
	}
	meta["dolt_database"] = db
	delete(meta, "project_id")
	port, err := os.ReadFile(filepath.Join(template, ".beads", "dolt-server.port"))
	if err != nil {
		return "", err
	}
	tmp, err := os.MkdirTemp(root, ".stub-")
	if err != nil {
		return "", err
	}
	defer os.RemoveAll(tmp)
	beads := filepath.Join(tmp, ".beads")
	if err := os.Mkdir(beads, 0o700); err != nil {
		return "", err
	}
	rawMeta, err := json.MarshalIndent(meta, "", "  ")
	if err != nil {
		return "", err
	}
	for file, body := range map[string][]byte{
		"metadata.json":    rawMeta,
		"dolt-server.port": port,
		// bd 1.4 no longer reads the port file for a server on another
		// machine; bd 1.3 accepts this line too.
		"config.yaml": fmt.Appendf(nil, "dolt.auto-start: false\ndolt.port: %s\n", bytes.TrimSpace(port)),
	} {
		if err := os.WriteFile(filepath.Join(beads, file), body, 0o644); err != nil {
			return "", err
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	bd := adapters.CLIBeadsClient{}
	if _, err := bd.IssuePrefix(ctx, tmp); err != nil {
		return "", err
	}
	// Pin the stub to this database, as beads_server_stub.py does.
	if id, err := bd.ProjectID(ctx, tmp); err == nil && id != "" {
		meta["project_id"] = id
		if rawMeta, err = json.MarshalIndent(meta, "", "  "); err != nil {
			return "", err
		}
		if err := os.WriteFile(filepath.Join(beads, "metadata.json"), rawMeta, 0o644); err != nil {
			return "", err
		}
	}
	dest := filepath.Join(root, "server-"+strings.ReplaceAll(name, string(filepath.Separator), "_"))
	if err := os.Rename(tmp, dest); err != nil {
		// Another request may have written it first.
		if _, statErr := os.Stat(filepath.Join(dest, ".beads")); statErr == nil {
			return dest, nil
		}
		return "", err
	}
	return dest, nil
}

// declaredDBCacheTTL is how long a repository's declared settings are reused.
const declaredDBCacheTTL = 5 * time.Minute

// declaredDB is what intake reads from a repository's .fleet.json.
type declaredDB struct {
	db     string
	noWalk bool
	unread bool // the read failed; not cached
	at     time.Time
}

var declaredDBCache struct {
	sync.Mutex
	repos map[string]declaredDB
}

// declaredBeadsDatabase is the database the repository's .fleet.json on its default branch
// names as beads.database, or "" (no forge, no file, no such key, or a read that failed).
func (s *Server) declaredBeadsDatabase(repo string) string {
	return s.declaredFleet(repo).db
}

// declaredFleet reads the repository's .fleet.json on its default branch through a
// short cache; the zero value when there is no forge, no file, or the read failed.
func (s *Server) declaredFleet(repo string) declaredDB {
	if s.cfg.ForgeURL == "" || s.forgeToken == "" {
		return declaredDB{}
	}
	key := s.cfg.ForgeURL + " " + repo
	declaredDBCache.Lock()
	hit, ok := declaredDBCache.repos[key]
	declaredDBCache.Unlock()
	if ok && time.Since(hit.at) < declaredDBCacheTTL {
		return hit
	}
	client := &http.Client{Timeout: 8 * time.Second}
	info, err := fetchForgeRepoInfo(client, s.cfg.ForgeURL, s.forgeToken, repo, "")
	if err != nil {
		// Not cached: the next lookup tries again. A repository the forge
		// does not have (a GitHub one) has no settings to wait for.
		return declaredDB{unread: !errors.Is(err, errForgeNotFound)}
	}
	hit = declaredDB{db: info.database, noWalk: fleetNoJourneyWalk(info.fleet), at: time.Now()}
	declaredDBCache.Lock()
	if declaredDBCache.repos == nil {
		declaredDBCache.repos = map[string]declaredDB{}
	}
	declaredDBCache.repos[key] = hit
	declaredDBCache.Unlock()
	return hit
}
