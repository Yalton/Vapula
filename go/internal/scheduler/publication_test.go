package scheduler

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

type fakePublishForge struct {
	hasCI       bool
	ciStates    []adapters.CIState
	ciCalls     int
	mergeErrors []error
	mergeReqs   []adapters.MergeRequest
	prTitles    []string
	prBodies    []string
	ciErrors    []error // returned by the matching GetCIStatus call when not nil
	repoErrors  []error // returned by the matching GetRepo call when not nil
	repoCalls   int
	prs         map[int]adapters.PullRequest // what GetPR returns
	prErrors    []error                      // returned by the matching GetPR call when not nil
	prCalls     int
}

func (f *fakePublishForge) GetPR(_ context.Context, _, _ string, number int) (adapters.PullRequest, error) {
	idx := f.prCalls
	f.prCalls++
	if idx < len(f.prErrors) && f.prErrors[idx] != nil {
		return adapters.PullRequest{}, f.prErrors[idx]
	}
	pr, ok := f.prs[number]
	if !ok {
		return adapters.PullRequest{}, fmt.Errorf("PR #%d not found", number)
	}
	pr.Number = number
	return pr, nil
}

func (f *fakePublishForge) GetRepo(context.Context, string, string) (adapters.RepoMeta, error) {
	idx := f.repoCalls
	f.repoCalls++
	if idx < len(f.repoErrors) && f.repoErrors[idx] != nil {
		return adapters.RepoMeta{}, f.repoErrors[idx]
	}
	return adapters.RepoMeta{DefaultBranch: "main"}, nil
}
func (f *fakePublishForge) HasCIWorkflows(context.Context, string, string, string) (bool, error) {
	return f.hasCI, nil
}
func (f *fakePublishForge) FastForwardBranch(context.Context, string, string, string, string) (bool, error) {
	return false, nil
}
func (f *fakePublishForge) OpenOrUpdatePR(_ context.Context, _, _, _, _, title, body string) (adapters.PullRequest, error) {
	f.prTitles = append(f.prTitles, title)
	f.prBodies = append(f.prBodies, body)
	return adapters.PullRequest{Number: 7, URL: "https://forge.example/pulls/7"}, nil
}
func (f *fakePublishForge) GetCIStatus(context.Context, string, string, string) (adapters.CIState, error) {
	idx := f.ciCalls
	f.ciCalls++
	if idx < len(f.ciErrors) && f.ciErrors[idx] != nil {
		return adapters.CINone, f.ciErrors[idx]
	}
	if idx < len(f.ciStates) {
		return f.ciStates[idx], nil
	}
	if len(f.ciStates) > 0 {
		return f.ciStates[len(f.ciStates)-1], nil
	}
	return adapters.CISuccess, nil
}
func (f *fakePublishForge) MergePR(_ context.Context, _, _ string, req adapters.MergeRequest) error {
	idx := len(f.mergeReqs)
	f.mergeReqs = append(f.mergeReqs, req)
	if idx < len(f.mergeErrors) {
		return f.mergeErrors[idx]
	}
	return nil
}
func (f *fakePublishForge) ListAgentIssues(context.Context, string, string, string) ([]adapters.ForgeIssue, error) {
	return nil, nil
}

func TestPublishAndMergePRWaitsForCIAndMergesWhenAuthorized(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)

	forge := &fakePublishForge{
		hasCI:    true,
		ciStates: []adapters.CIState{adapters.CIPending, adapters.CISuccess},
	}
	g := GitPipelineExecutor{
		Forge:          forge,
		CIPollInterval: 5 * time.Millisecond,
		CIWaitTimeout:  time.Second,
	}
	out := g.publishAndMergePR(
		context.Background(),
		&store.WorkItem{ExternalID: "b-1", Repo: "ancilla/hermes-ancilla"},
		repoDir, "", "ancilla", "hermes-ancilla", "vapula/b-1", "main", loadGitAuthority(repoDir),
		adapters.PullRequest{Number: 330, URL: "https://forge.example/pulls/330", HeadSHA: "abc123"},
		nil,
		nil,
		"",
	)
	if out.FinalState != store.WorkStateDone || out.Phase != "merged" || out.PRNumber != 330 {
		t.Fatalf("outcome = %+v, want done/merged PR #330", out)
	}
	if forge.ciCalls != 2 || len(forge.mergeReqs) != 1 || forge.mergeReqs[0].HeadSHA != "abc123" {
		t.Fatalf("expected 2 CI polls + 1 merge call, got ci=%d merges=%+v", forge.ciCalls, forge.mergeReqs)
	}
}

func TestPublishAndMergePRSkipsAutoMergeForOwnerPolicy(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"pr","default_branch":"main"}}`), 0o644)

	forge := &fakePublishForge{hasCI: true}
	g := GitPipelineExecutor{Forge: forge, CIPollInterval: 5 * time.Millisecond}
	out := g.publishAndMergePR(
		context.Background(),
		&store.WorkItem{ExternalID: "b-2", Repo: "yalt/map"},
		repoDir, "", "yalt", "map", "vapula/b-2", "main", loadGitAuthority(repoDir),
		adapters.PullRequest{Number: 165, URL: "https://forge.example/pulls/165", HeadSHA: "def456"},
		nil,
		nil,
		"",
	)
	if out.FinalState != store.WorkStateDone || out.Phase != "pr_opened" || len(forge.mergeReqs) != 0 {
		t.Fatalf("expected pr_opened with 0 merges for merge=pr repo, got out=%+v merges=%d", out, len(forge.mergeReqs))
	}
}

func TestPublishAndMergePRReturnsFailedOnCIFailure(t *testing.T) {
	repoDir := t.TempDir()
	_ = os.WriteFile(filepath.Join(repoDir, ".fleet.json"), []byte(`{"git_authority":{"merge":"agent","default_branch":"main"}}`), 0o644)

	forge := &fakePublishForge{hasCI: true, ciStates: []adapters.CIState{adapters.CIFailure}}
	g := GitPipelineExecutor{Forge: forge, CIPollInterval: 5 * time.Millisecond}
	out := g.publishAndMergePR(
		context.Background(),
		&store.WorkItem{ExternalID: "b-3", Repo: "ancilla/hermes-ancilla"},
		repoDir, "", "ancilla", "hermes-ancilla", "vapula/b-3", "main", loadGitAuthority(repoDir),
		adapters.PullRequest{Number: 331, URL: "https://forge.example/pulls/331", HeadSHA: "bad123"},
		nil,
		nil,
		"",
	)
	if out.FinalState != store.WorkStateFailed || out.Phase != "ci_failed" || len(forge.mergeReqs) != 0 {
		t.Fatalf("expected failed/ci_failed with 0 merges, got out=%+v merges=%d", out, len(forge.mergeReqs))
	}
}

func TestIsMergeConflictErr(t *testing.T) {
	if !isMergeConflictErr(errors.New("forgejo POST /merge: status 405: Pull request is not mergeable")) {
		t.Fatalf("expected 405 not mergeable to classify as conflict")
	}
	if isMergeConflictErr(errors.New("500 internal server error")) {
		t.Fatalf("did not expect 500 to classify as conflict")
	}
}
