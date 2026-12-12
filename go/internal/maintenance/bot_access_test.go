package maintenance

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
)

// fakeGitea serves the owner-token endpoints the grant uses.
type fakeGitea struct {
	mu      sync.Mutex
	repos   []map[string]any
	collabs map[string]bool // repo/user
	puts    []string
	refuse  bool
}

func (f *fakeGitea) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.refuse {
		http.Error(w, "token scope", http.StatusForbidden)
		return
	}
	p := strings.TrimPrefix(r.URL.Path, "/api/v1")
	switch {
	case p == "/user":
		fmt.Fprint(w, `{"login":"yalt"}`)
	case p == "/user/repos":
		page := r.URL.Query().Get("page")
		if page != "1" {
			fmt.Fprint(w, `[]`)
			return
		}
		writeJSON(w, f.repos)
	case strings.Contains(p, "/collaborators/"):
		repo := strings.TrimPrefix(strings.SplitN(p, "/collaborators/", 2)[0], "/repos/")
		user := strings.SplitN(p, "/collaborators/", 2)[1]
		if r.Method == http.MethodPut {
			f.puts = append(f.puts, repo)
			f.collabs[repo+"/"+user] = true
			w.WriteHeader(http.StatusNoContent)
			return
		}
		if f.collabs[repo+"/"+user] {
			w.WriteHeader(http.StatusNoContent)
			return
		}
		http.NotFound(w, r)
	default:
		http.NotFound(w, r)
	}
}

func writeJSON(w http.ResponseWriter, v []map[string]any) {
	var parts []string
	for _, m := range v {
		parts = append(parts, fmt.Sprintf(`{"full_name":%q,"owner":{"login":%q},"archived":%v,"empty":%v}`,
			m["full_name"], m["owner"], m["archived"] == true, m["empty"] == true))
	}
	fmt.Fprint(w, "["+strings.Join(parts, ",")+"]")
}

func repo(full string, extra ...string) map[string]any {
	m := map[string]any{"full_name": full, "owner": strings.Split(full, "/")[0]}
	for _, e := range extra {
		m[e] = true
	}
	return m
}

// Through the real Gitea client: the bot gets write on the owner's new
// repositories and on those of organisations org_owners names the owner
// of, and nothing else changes.
func TestBotIsGivenWriteOnTheOwnersNewRepositories(t *testing.T) {
	g := &fakeGitea{collabs: map[string]bool{"yalt/old/vapula-bot": true}, repos: []map[string]any{
		repo("yalt/old"),               // already a collaborator: left as it is
		repo("yalt/new"),               // granted
		repo("ancilla/hermes-guard"),   // owner's organisation: granted
		repo("someone/theirs"),         // another person's: skipped
		repo("gambit/core"),            // organisation not given the owner: skipped
		repo("yalt/attic", "archived"), // archived: skipped
		repo("yalt/blank", "empty"),    // empty: skipped
		repo("agents/Vapula"),          // the fleet's own: skipped
	}}
	srv := httptest.NewServer(g)
	defer srv.Close()
	b := BotAccess{Owner: adapters.NewForgejoClient(srv.URL, "owner-token", 5*time.Second), Bot: "vapula-bot", Skip: DefaultBotGrantSkip}
	rep, err := b.Grant(context.Background(), map[string]string{"ancilla": "yalt", "agents": "yalt", "gambit": "someone"})
	if err != nil {
		t.Fatal(err)
	}
	want := []string{"yalt/new", "ancilla/hermes-guard"}
	if !slices.Equal(rep.Granted, want) || !slices.Equal(g.puts, want) {
		t.Fatalf("granted %v, PUTs %v; want %v", rep.Granted, g.puts, want)
	}
	// The next pass has nothing to do.
	rep, _ = b.Grant(context.Background(), map[string]string{"ancilla": "yalt"})
	if len(rep.Granted) != 0 {
		t.Fatalf("second pass granted %v; want none", rep.Granted)
	}
}

func TestBotGrantStopsAtItsLimitAndTheNextPassCarriesOn(t *testing.T) {
	g := &fakeGitea{collabs: map[string]bool{}}
	for i := 0; i < botGrantMaxPerRun+3; i++ {
		g.repos = append(g.repos, repo(fmt.Sprintf("yalt/r%02d", i)))
	}
	srv := httptest.NewServer(g)
	defer srv.Close()
	b := BotAccess{Owner: adapters.NewForgejoClient(srv.URL, "t", 5*time.Second), Bot: "vapula-bot"}
	rep, _ := b.Grant(context.Background(), nil)
	if len(rep.Granted) != botGrantMaxPerRun || !rep.More {
		t.Fatalf("first pass granted %d (more=%v); want %d and more", len(rep.Granted), rep.More, botGrantMaxPerRun)
	}
	rep, _ = b.Grant(context.Background(), nil)
	if len(rep.Granted) != 3 || rep.More {
		t.Fatalf("second pass granted %d (more=%v); want the last 3", len(rep.Granted), rep.More)
	}
}

func TestARefusedOwnerTokenIsReported(t *testing.T) {
	srv := httptest.NewServer(&fakeGitea{refuse: true})
	defer srv.Close()
	b := BotAccess{Owner: adapters.NewForgejoClient(srv.URL, "t", 5*time.Second), Bot: "vapula-bot"}
	if _, err := b.Grant(context.Background(), nil); !errors.Is(err, ErrOwnerTokenRefused) {
		t.Fatalf("err = %v; want ErrOwnerTokenRefused", err)
	}
}
