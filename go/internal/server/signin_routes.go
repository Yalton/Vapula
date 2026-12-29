package server

import (
	"encoding/json"
	"mime"
	"net/http"
	"slices"
	"sort"
	"strings"
	"time"
)

// Sign in again from the page (vap-c4f8). The broker runs the provider's
// own sign-in tool; the page shows its sign-in link and any one-time code,
// and passes back the code the vendor page shows. Only the owner's web
// session may do this, never an API token: a sign-in decides which account
// every job spends.

// providerLabels are the names the page shows; any other provider shows
// its own name.
var providerLabels = map[string]string{
	"claude":      "Claude",
	"codex":       "Codex (OpenAI)",
	"antigravity": "Gemini (Google Antigravity)",
}

// noButtonSteps is what the page says for a provider the broker cannot
// sign in.
const noButtonSteps = "A sign-in button for this provider is not available yet. Until there is one, it is signed in once in a terminal on the computer that runs the fleet; ask your agent session to do it."

// ProviderSignIn is one provider's row in the Settings providers section.
type ProviderSignIn struct {
	Provider  string   `json:"provider"`
	Label     string   `json:"label"`
	State     string   `json:"state"`
	SignedOut bool     `json:"signed_out"`
	CanSignIn bool     `json:"can_sign_in"`
	Steps     string   `json:"steps,omitempty"`
	Agents    []string `json:"agents"`
	// While the provider is signed out, Waiting are the agents whose jobs
	// wait for the sign-in and Switching those that use another provider
	// meanwhile.
	Waiting   []string `json:"waiting"`
	Switching []string `json:"switching"`
}

// ownerSession rejects a request that is not the owner's web session.
func ownerSession(w http.ResponseWriter, r *http.Request) bool {
	w.Header().Set("Cache-Control", "no-store")
	if requestClient(r) != nil || r.Header.Get("Authorization") != "" {
		writeError(w, r, http.StatusForbidden, "only the owner signs providers in, from the Settings page", "", nil)
		return false
	}
	if r.Method == http.MethodPost {
		// A cross-site form can post only form or text bodies.
		if mt, _, _ := mime.ParseMediaType(r.Header.Get("Content-Type")); mt != "application/json" {
			writeError(w, r, http.StatusUnsupportedMediaType, "send JSON", "", nil)
			return false
		}
	}
	return true
}

// handleProviderSignIns lists every provider an agent uses or the broker
// can sign in, with its sign-in state and the agents it affects.
func (s *Server) handleProviderSignIns(w http.ResponseWriter, r *http.Request) {
	if !ownerSession(w, r) {
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"providers": s.providerSignIns()})
}

func (s *Server) providerSignIns() []ProviderSignIn {
	can, _ := s.broker.SignInProviders()
	statuses, statusErr := s.providerStatuses()
	agents, waiting, switching := map[string][]string{}, map[string][]string{}, map[string][]string{}
	if cfg, err := s.settings.Load(); err == nil {
		for _, a := range cfg.Agents {
			if a.Archived {
				continue
			}
			name := a.Name
			if name == "" {
				name = a.ID
			}
			provs := s.agentProviders(a.ID)
			// An agent with a provider still signed in moves its jobs there.
			other := func(p string) bool {
				for _, q := range provs {
					if q != p && statusErr == nil && statuses[q].State == "ok" {
						return true
					}
				}
				return false
			}
			for _, p := range provs {
				agents[p] = append(agents[p], name)
				if other(p) {
					switching[p] = append(switching[p], name)
				} else {
					waiting[p] = append(waiting[p], name)
				}
			}
		}
	}
	seen := map[string]bool{}
	var names []string
	for _, p := range can {
		if !seen[p] {
			seen[p], names = true, append(names, p)
		}
	}
	for p := range agents {
		if !seen[p] {
			seen[p], names = true, append(names, p)
		}
	}
	sort.Strings(names)
	out := make([]ProviderSignIn, 0, len(names))
	for _, p := range names {
		row := ProviderSignIn{Provider: p, Label: providerLabels[p], CanSignIn: slices.Contains(can, p), Agents: agents[p]}
		if row.Label == "" {
			row.Label = p
		}
		if row.Agents == nil {
			row.Agents = []string{}
		}
		row.Waiting, row.Switching = []string{}, []string{}
		if st, ok := statuses[p]; ok && statusErr == nil {
			row.State = st.State
		}
		if row.State == "" {
			row.State = "unknown"
		}
		row.SignedOut = row.State == signedOutState
		if row.SignedOut {
			row.Waiting, row.Switching = orEmpty(waiting[p]), orEmpty(switching[p])
		}
		if !row.CanSignIn {
			row.Steps = noButtonSteps
		}
		out = append(out, row)
	}
	return out
}

// handleSignInStart starts a sign-in for {provider}.
func (s *Server) handleSignInStart(w http.ResponseWriter, r *http.Request) {
	if !ownerSession(w, r) {
		return
	}
	s.replySignIn(w, r, "start", strings.ToLower(r.PathValue("provider")), "", "")
}

// handleSignInCode passes the code the vendor page showed.
func (s *Server) handleSignInCode(w http.ResponseWriter, r *http.Request) {
	if !ownerSession(w, r) {
		return
	}
	var req struct {
		Code string `json:"code"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8<<10)).Decode(&req); err != nil {
		writeError(w, r, http.StatusBadRequest, "invalid JSON", "", nil)
		return
	}
	s.replySignIn(w, r, "code", "", r.PathValue("id"), req.Code)
}

// handleSignInStatus is a sign-in's current state; the page polls it.
func (s *Server) handleSignInStatus(w http.ResponseWriter, r *http.Request) {
	if !ownerSession(w, r) {
		return
	}
	s.replySignIn(w, r, "status", "", r.PathValue("id"), "")
}

// handleSignInCancel ends a sign-in; the old login stays.
func (s *Server) handleSignInCancel(w http.ResponseWriter, r *http.Request) {
	if !ownerSession(w, r) {
		return
	}
	s.replySignIn(w, r, "cancel", "", r.PathValue("id"), "")
}

func (s *Server) replySignIn(w http.ResponseWriter, r *http.Request, op, provider, id, code string) {
	v, err := s.broker.SignIn(op, provider, id, code)
	if err != nil {
		// The broker's sign-in errors are its own plain sentences; a
		// socket error is not one.
		msg := err.Error()
		if strings.Contains(msg, "broker socket") {
			msg = "the credential broker is not reachable; try again in a minute"
		}
		writeError(w, r, http.StatusConflict, msg, "", nil)
		return
	}
	if v.State == "done" {
		s.signedIn(v.Provider)
	}
	writeJSON(w, http.StatusOK, v)
}

// signedIn clears what kept provider out after its sign-in failed: the
// sign-in refusal a job noted and the cached broker status. Jobs waiting
// for it then start on their next turn (WaitsForSignIn).
func (s *Server) signedIn(provider string) {
	s.refusals.clear(provider)
	s.usage.mu.Lock()
	s.usage.at = time.Time{}
	s.usage.mu.Unlock()
	if provider == "antigravity" && s.agyCredits != nil {
		s.agyCredits.readSoon()
	}
	if provider == "antigravity" && s.agyModels != nil {
		s.agyModels.forget()
	}
}
