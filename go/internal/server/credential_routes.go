package server

import (
	"context"
	"encoding/json"
	"errors"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/hostconfig"
)

// The owner changes secrets from Settings (owner, 2026-12-13, vap-dqju.7),
// through the same locked config.json writer as the vapula command. Every
// change needs the current password typed again, so a left-open browser or a
// stolen session cookie alone cannot change one. A new token is in the reply
// once, never logged; vapulad applies a change when it restarts.

// credentialRequest is one change from Settings.
type credentialRequest struct {
	Kind            string   `json:"kind"` // password, forge, owner_forge, api-client, coordination
	CurrentPassword string   `json:"current_password"`
	NewPassword     string   `json:"new_password"`
	Token           string   `json:"token"`
	Name            string   `json:"name"`
	Owner           bool     `json:"owner"`
	Repos           []string `json:"repos"`
	Contacts        []string `json:"contacts"`
	Scopes          []string `json:"scopes"`
	BeadsActor      string   `json:"beads_actor"`
	Revoke          bool     `json:"revoke"`
}

// vapulaConfigPath is the config.json vapulad loaded at start.
func vapulaConfigPath() (string, error) {
	home, err := os.UserHomeDir()
	if err != nil {
		return "", err
	}
	return filepath.Join(home, ".config", "vapula", "config.json"), nil
}

func (s *Server) handleCredentialChange(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	// A cross-site HTML form can post only form or text bodies; a JSON body
	// needs a same-origin script.
	if mt, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type")); mt != "application/json" {
		writeError(w, r, http.StatusUnsupportedMediaType, "send JSON", "", nil)
		return
	}
	var req credentialRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	if requestClient(r) != nil || r.Header.Get("Authorization") != "" {
		writeError(w, r, http.StatusForbidden, "secrets are changed by the owner in Settings, not with an API token", "", nil)
		return
	}
	stored := s.auth.currentPassword()
	if stored == "" {
		writeError(w, r, http.StatusConflict, "set the owner password on the host first: vapula password", "", nil)
		return
	}
	guessAt := time.Now()
	if !s.auth.reserveCredentialGuess(guessAt) {
		writeError(w, r, http.StatusTooManyRequests, "too many wrong passwords; try again in 15 minutes", "current_password", nil)
		return
	}
	if !CheckScryptPassword(stored, req.CurrentPassword) {
		writeError(w, r, http.StatusForbidden, "the current password is wrong", "current_password", nil)
		return
	}
	s.auth.rightCredentialGuess(guessAt)
	path, err := vapulaConfigPath()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, "no config.json path", "", nil)
		return
	}
	reply := map[string]any{"pending_restart": true}
	switch req.Kind {
	case "password":
		err = hostconfig.SetOwnerPassword(path, req.NewPassword)
	case "forge", "owner_forge":
		file := s.cfg.ForgeTokenFile
		if req.Kind == "owner_forge" {
			file = s.cfg.OwnerForgeTokenFile
		}
		if file == "" {
			writeError(w, r, http.StatusConflict, "vapulad has no file for this token; set VAPULA_FORGE_TOKEN_FILE", "", nil)
			return
		}
		var login string
		if login, err = s.checkForgeToken(r.Context(), req.Token); err == nil {
			err = hostconfig.WriteTokenFile(file, req.Token)
			reply["login"] = login
		}
	case "api-client":
		if req.Owner || req.Repos != nil || req.Contacts != nil {
			if fromPolicyFile(s.rereadConfig(r.Context()), req.Name) {
				writeError(w, r, http.StatusConflict, "the deployed api-clients.json sets what this client may do; only its token can change here", "", nil)
				return
			}
		}
		var token string
		token, err = hostconfig.EditAPIClient(path, hostconfig.APIClientEdit{Name: req.Name, Owner: req.Owner, Repos: req.Repos, Contacts: req.Contacts, Revoke: req.Revoke})
		if token != "" {
			reply["token"] = token
		}
	case "coordination":
		var token string
		token, err = hostconfig.EditCoordPrincipal(path, hostconfig.CoordPrincipalEdit{ID: req.Name, Repos: req.Repos, Scopes: req.Scopes, BeadsActor: req.BeadsActor, Revoke: req.Revoke})
		if token != "" {
			reply["token"] = token
		}
	default:
		writeError(w, r, http.StatusBadRequest, "unknown kind", "kind", nil)
		return
	}
	if err != nil {
		// Edit errors name fields and files, never a secret.
		writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
		return
	}
	s.applyCredentialChange(r, req, reply)
	writeJSON(w, http.StatusOK, reply)
}

// checkForgeToken asks the forge whose token it is, so a mistyped token is
// refused before it replaces a working one.
func (s *Server) checkForgeToken(ctx context.Context, token string) (string, error) {
	if s.cfg.ForgeURL == "" {
		return "", errors.New("vapulad has no forge URL to check the token with")
	}
	ctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	login, err := adapters.NewForgejoClient(s.cfg.ForgeURL, token, 20*time.Second).CurrentLogin(ctx)
	if err != nil {
		return "", errors.New("the forge refused the token; nothing changed")
	}
	return login, nil
}

// applyCredentialChange makes the parts of a saved change that end access
// take effect now; what it grants waits for the restart.
func (s *Server) applyCredentialChange(r *http.Request, req credentialRequest, reply map[string]any) {
	switch req.Kind {
	case "password":
		// The password just saved applies even if another part of the file
		// has gone wrong since start.
		cfg, problems := hostconfig.ReadVapulaConfig("")
		s.reportConfigProblems(r.Context(), problems)
		if cfg.PasswordScrypt != "" {
			keep := ""
			if c, err := r.Cookie(sessionCookieName); err == nil {
				keep = c.Value
			}
			s.auth.changedPassword(cfg.PasswordScrypt, cfg.PasswordSetAt, keep)
			// The cutoff by PasswordSetAt counts whole seconds, so a login
			// made in the second of the change would survive it; ending the
			// stored logins does not depend on the clock (vap-9riw).
			if s.store != nil {
				keepSHA := ""
				if keep != "" {
					keepSHA = tokenSHA256(keep)
				}
				if err := s.store.EndWebSessionsExcept(r.Context(), keepSHA); err != nil {
					// The cutoff by PasswordSetAt still ends logins made
					// before the change's second; say the rest may survive.
					reply["other_logins_ended"] = false
					reply["other_logins_error"] = err.Error()
				}
			}
			reply["pending_restart"] = false
		}
	case "api-client":
		// Every edit replaces the token or revokes it, so the old one ends.
		reply["old_token_ended"] = s.auth.revokeClient(req.Name)
	case "coordination":
		reply["old_token_ended"] = s.coordV1.revokePrincipal(req.Name)
	}
}

// fromPolicyFile reports whether api-clients.json names the client.
func fromPolicyFile(cfg hostconfig.VapulaConfig, name string) bool {
	for _, c := range cfg.APIClients {
		if c.Name == name {
			return c.FromPolicyFile
		}
	}
	return false
}
