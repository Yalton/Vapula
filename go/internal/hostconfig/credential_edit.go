package hostconfig

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"golang.org/x/crypto/scrypt"
)

// Secrets are changed on the host from the command line, never through the
// web UI, which is plain HTTP on the LAN (owner, Inbox ab-fe12af76085a;
// vap-dqju.7). Each edit here backs one `vapula` subcommand; vapulad reads
// config.json at start, so a change applies after it restarts.

// editConfigJSON applies edit to the config.json at path, keeping every key
// it does not touch, and writes the result atomically with mode 0600.
// Nothing is written when edit fails or would add a mistake vapulad refuses.
// A file that already has one can still be edited, so a leaked token can be
// revoked before the mistake is repaired.
func editConfigJSON(path string, edit func(data map[string]any) error) error {
	path, err := realPath(path)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	// Two edits at once must not both start from the old file and lose one.
	lock, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return err
	}
	defer lock.Close()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX); err != nil {
		return err
	}
	data := map[string]any{}
	raw, err := os.ReadFile(path)
	switch {
	case err == nil:
		dec := json.NewDecoder(bytes.NewReader(raw))
		dec.UseNumber() // keep numbers exactly as written
		if err := dec.Decode(&data); err != nil {
			return fmt.Errorf("read %s: %w", path, err)
		}
	case !errors.Is(err, os.ErrNotExist):
		return err
	}
	if err := edit(data); err != nil {
		return err
	}
	out, err := json.MarshalIndent(data, "", "  ")
	if err != nil {
		return err
	}
	if _, _, err := parseVapulaConfig(out); err != nil {
		if _, _, before := parseVapulaConfig(raw); raw != nil && before != nil {
			return writeSecretFile(path, append(out, '\n'))
		}
		return fmt.Errorf("refused, nothing changed: %w", err)
	}
	return writeSecretFile(path, append(out, '\n'))
}

// realPath follows a symlink at path, so an edit replaces the file it points
// to rather than the link.
func realPath(path string) (string, error) {
	real, err := filepath.EvalSymlinks(path)
	if errors.Is(err, os.ErrNotExist) {
		return path, nil
	}
	return real, err
}

// writeSecretFile replaces path with data, readable by its owner only. A file
// that is there keeps its owner and group, so running the command with sudo
// does not leave a file vapulad cannot read.
func writeSecretFile(path string, data []byte) error {
	path, err := realPath(path)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".edit-*")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		return err
	}
	if fi, err := os.Stat(path); err == nil {
		if st, ok := fi.Sys().(*syscall.Stat_t); ok {
			if err := tmp.Chown(int(st.Uid), int(st.Gid)); err != nil {
				tmp.Close()
				return fmt.Errorf("keep the owner of %s: %w", path, err)
			}
		}
	}
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}

// newToken returns prefix plus n random bytes in hex, and the token's
// SHA-256 in hex, which is all config.json keeps.
func newToken(prefix string, n int) (token, sha string, err error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return "", "", err
	}
	token = prefix + hex.EncodeToString(b)
	sum := sha256.Sum256([]byte(token))
	return token, hex.EncodeToString(sum[:]), nil
}

// HashPassword returns password in the salt:digest scrypt form that
// CheckScryptPassword verifies.
func HashPassword(password string) (string, error) {
	salt := make([]byte, 16)
	if _, err := rand.Read(salt); err != nil {
		return "", err
	}
	digest, err := scrypt.Key([]byte(password), salt, 16384, 8, 1, 32)
	if err != nil {
		return "", err
	}
	return hex.EncodeToString(salt) + ":" + hex.EncodeToString(digest), nil
}

// SetOwnerPassword stores a new owner password (password_scrypt) and when it
// was set, so vapulad ends the logins made before it.
func SetOwnerPassword(path, password string) error {
	if n := len(password); n < 8 || n > 1024 {
		return errors.New("the password must be 8 to 1024 characters")
	}
	hash, err := HashPassword(password)
	if err != nil {
		return err
	}
	return editConfigJSON(path, func(data map[string]any) error {
		data["password_scrypt"] = hash
		data["password_set_at"] = time.Now().Unix()
		return nil
	})
}

// APIClientEdit adds, rotates or revokes one API client in config.json.
// Nil lists leave an existing client's values as they are; its other fields
// (may_* and max_open_jobs) are kept.
type APIClientEdit struct {
	Name     string
	Owner    bool     // act as the owner: every job, no limits
	Contacts []string // agent ids a scoped client may submit to
	Repos    []string // owner/name globs a scoped client may work in
	Revoke   bool
}

// EditAPIClient applies e and returns the client's new token, shown once;
// only its SHA-256 is stored. Every change but a revoke rotates the token.
func EditAPIClient(path string, e APIClientEdit) (string, error) {
	if !coordPrincipalID.MatchString(e.Name) {
		return "", errors.New("client name must be 1-40 of a-z, 0-9 and -")
	}
	if e.Owner && (len(e.Repos) > 0 || len(e.Contacts) > 0) {
		return "", errors.New("an owner client has every repository and agent; drop --repo and --contact, or --owner")
	}
	for _, r := range e.Repos {
		if owner, name, ok := strings.Cut(r, "/"); !ok || owner == "" || name == "" || strings.Contains(name, "/") {
			return "", fmt.Errorf("repository %q must be owner/name (a glob such as owner/* is allowed)", r)
		}
	}
	token := ""
	err := editConfigJSON(path, func(data map[string]any) error {
		list, _ := data["api_clients"].([]any)
		at := -1
		for i, c := range list {
			if m, ok := c.(map[string]any); ok && m["name"] == e.Name {
				at = i
			}
		}
		if e.Revoke {
			if at < 0 {
				return fmt.Errorf("no API client %s; nothing changed", e.Name)
			}
			data["api_clients"] = append(list[:at], list[at+1:]...)
			return nil
		}
		var entry map[string]any
		if at < 0 {
			if !e.Owner && len(e.Repos) == 0 {
				return errors.New("a new client needs --owner or at least one --repo")
			}
			entry = map[string]any{"name": e.Name}
			list = append(list, entry)
		} else {
			entry = list[at].(map[string]any)
		}
		// --owner makes the client the owner's; scoping it with --repo or
		// --contact takes that away.
		if e.Owner {
			entry["owner"] = true
		} else if e.Repos != nil || e.Contacts != nil {
			delete(entry, "owner")
		}
		if e.Contacts != nil {
			entry["contacts"] = e.Contacts
		}
		if e.Repos != nil {
			entry["repos"] = e.Repos
		}
		var sum string
		var err error
		if token, sum, err = newToken("vap_", 32); err != nil {
			return err
		}
		entry["token_sha256"] = sum
		data["api_clients"] = list
		return nil
	})
	if err != nil {
		return "", err
	}
	return token, nil
}

// WriteTokenFile stores a forge token in path (VAPULA_FORGE_TOKEN_FILE or
// VAPULA_OWNER_FORGE_TOKEN_FILE), readable by its owner only.
func WriteTokenFile(path, token string) error {
	token = strings.TrimSpace(token)
	if token == "" || strings.ContainsAny(token, " \t\r\n") {
		return errors.New("the token must be one word with no spaces")
	}
	return writeSecretFile(path, []byte(token+"\n"))
}
