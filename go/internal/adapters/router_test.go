package adapters

import (
	"context"
	"strings"
	"testing"
)

type stubForge struct {
	name      string
	lastOwner string
	lastRepo  string
}

func (s *stubForge) GetRepo(_ context.Context, owner, repo string) (RepoMeta, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return RepoMeta{FullName: owner + "/" + repo, DefaultBranch: "main"}, nil
}
func (s *stubForge) HasCIWorkflows(_ context.Context, owner, repo, _ string) (bool, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return true, nil
}
func (s *stubForge) FastForwardBranch(_ context.Context, owner, repo, _, _ string) (bool, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return true, nil
}
func (s *stubForge) OpenOrUpdatePR(_ context.Context, owner, repo, _, _, _, _ string) (PullRequest, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return PullRequest{Number: 1, URL: "https://" + s.name + "/" + owner + "/" + repo + "/pull/1"}, nil
}
func (s *stubForge) GetCIStatus(_ context.Context, owner, repo, _ string) (CIState, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return CISuccess, nil
}
func (s *stubForge) MergePR(_ context.Context, owner, repo string, _ MergeRequest) error {
	s.lastOwner, s.lastRepo = owner, repo
	return nil
}
func (s *stubForge) ListAgentIssues(_ context.Context, owner, repo, _ string) ([]ForgeIssue, error) {
	s.lastOwner, s.lastRepo = owner, repo
	return nil, nil
}

func TestParseRepoTarget(t *testing.T) {
	t.Run("forgejo default", func(t *testing.T) {
		got, err := ParseRepoTarget("agents/Vapula", "https://repo.billbert.co", "fj-tok", "gh-tok")
		if err != nil {
			t.Fatalf("ParseRepoTarget: %v", err)
		}
		if got.IsGitHub || got.Owner != "agents" || got.Name != "Vapula" {
			t.Fatalf("unexpected target: %+v", got)
		}
		if got.CloneURL != "https://repo.billbert.co/agents/Vapula.git" || got.GitUser != "vapula-bot" || got.GitToken != "fj-tok" {
			t.Fatalf("unexpected clone/auth: %+v", got)
		}
		if got.ForgeOwner() != "agents" {
			t.Fatalf("ForgeOwner = %q, want agents", got.ForgeOwner())
		}
	})

	for _, ref := range []string{
		"github.com/Yalton/pageslop",
		"https://github.com/Yalton/pageslop.git",
		"git@github.com:Yalton/pageslop.git",
	} {
		t.Run(ref, func(t *testing.T) {
			got, err := ParseRepoTarget(ref, "https://repo.billbert.co", "fj-tok", "gh-tok")
			if err != nil {
				t.Fatalf("ParseRepoTarget(%q): %v", ref, err)
			}
			if !got.IsGitHub || got.Owner != "Yalton" || got.Name != "pageslop" {
				t.Fatalf("unexpected target: %+v", got)
			}
			if got.CloneURL != "https://github.com/Yalton/pageslop.git" || got.GitUser != "x-access-token" || got.GitToken != "gh-tok" {
				t.Fatalf("unexpected github clone/auth: %+v", got)
			}
			if got.ForgeOwner() != "github.com/Yalton" {
				t.Fatalf("ForgeOwner = %q, want github.com/Yalton", got.ForgeOwner())
			}
		})
	}
}

func TestForgeRouter(t *testing.T) {
	fj := &stubForge{name: "forgejo"}
	gh := &stubForge{name: "github"}
	router := NewForgeRouter(fj, gh)
	ctx := context.Background()

	pr, err := router.OpenOrUpdatePR(ctx, "github.com/Yalton", "pageslop", "vapula/1", "main", "t", "b")
	if err != nil {
		t.Fatalf("github OpenOrUpdatePR: %v", err)
	}
	if gh.lastOwner != "Yalton" || gh.lastRepo != "pageslop" || !strings.Contains(pr.URL, "github/Yalton/pageslop") {
		t.Fatalf("expected github routing, got owner=%q repo=%q url=%q", gh.lastOwner, gh.lastRepo, pr.URL)
	}

	pr2, err := router.OpenOrUpdatePR(ctx, "agents", "Vapula", "vapula/2", "master", "t", "b")
	if err != nil {
		t.Fatalf("forgejo OpenOrUpdatePR: %v", err)
	}
	if fj.lastOwner != "agents" || fj.lastRepo != "Vapula" || !strings.Contains(pr2.URL, "forgejo/agents/Vapula") {
		t.Fatalf("expected forgejo routing, got owner=%q repo=%q url=%q", fj.lastOwner, fj.lastRepo, pr2.URL)
	}

	noGH := NewForgeRouter(fj, nil)
	if _, err := noGH.GetRepo(ctx, "github.com/Yalton", "pageslop"); err == nil {
		t.Fatalf("expected error when github forge is unconfigured")
	}
}
