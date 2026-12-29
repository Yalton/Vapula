package scheduler

import (
	"context"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/harnesses"
	"vapula.dev/vapula/internal/store"
)

// A reviewer whose provider refuses its model reviews again on the same
// provider's medium-tier model, which finishes the review (vap-m8ue).
func TestARefusedReviewModelReviewsOnTheMediumTierModel(t *testing.T) {
	f, d, _ := novaFixture(t, harnesses.OutcomeModelRefused, harnesses.OutcomeCompleted)
	f.g.Models = &harnesses.ModelSubstitutes{Tiers: harnesses.ModelTiers{Tiers: map[string]map[string][]string{"claude": {"medium": {"sonnet"}}}}}
	f.restart(t)
	if got := f.state(t); got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s; want merged after the medium model approved", got.State, got.Phase, got.ErrorDetail)
	}
	if got := d.reviewModels(); got != "opus,sonnet" {
		t.Fatalf("review runs on %s; want opus, then claude's medium model", got)
	}
	if e := f.g.Models.Entries(); len(e) != 1 || e[0].Named != "opus" || e[0].Use != "sonnet" {
		t.Fatalf("fleet record = %+v", e)
	}
}

// With no medium-tier model the refused reviewer moves to its next provider,
// as before.
func TestARefusedReviewModelWithNoMediumTierMovesOn(t *testing.T) {
	f, d, _ := novaFixture(t, harnesses.OutcomeModelRefused, harnesses.OutcomeCompleted)
	f.g.Models = &harnesses.ModelSubstitutes{}
	f.restart(t)
	if got := f.state(t); got.Phase != "merged" {
		t.Fatalf("item = %s/%s %s", got.State, got.Phase, got.ErrorDetail)
	}
	if got := d.reviewModels(); got != "opus,gpt-x" {
		t.Fatalf("review runs on %s; want claude then codex", got)
	}
}

// The reviewer never runs the model that wrote the work, also when that is
// the medium-tier substitute: the reviewer's codex model was refused and
// codex's only medium model wrote the work, so the review runs on Claude.
func TestAReviewSkipsTheAuthorsSubstituteModel(t *testing.T) {
	eng := harnesses.AgentEngine{AgentID: "nova", Name: "Nova", Runtime: "auto", Provider: "frontier", Order: []string{"codex", "claude"},
		Models: map[string]string{"codex": "gpt-5.6-terra", "claude": "opus"}, FallbackModel: "deep"}
	models := &harnesses.ModelSubstitutes{Tiers: harnesses.ModelTiers{Tiers: map[string]map[string][]string{"codex": {"medium": {"gpt-6.2-sol"}}}}}
	models.Refused("codex", "gpt-5.6-terra", "")
	g := GitPipelineExecutor{ReviewBroker: &fakeGrants{}, DefaultModel: "deep", Models: models,
		ResolveAgent: func(string) harnesses.AgentEngine { return eng }}
	run := &jobRun{item: &store.WorkItem{AgentID: "nova"}, vs: &verifySession{}, dir: t.TempDir(),
		js: &jobState{Engine: eng, Provider: "codex", Model: "gpt-6.2-sol"}}
	rs := &reviewState{Reviewer: "nova"}
	if _, _, err := g.reviewerSpec(run, rs); err != nil {
		t.Fatal(err)
	}
	if got := rs.Provider + "/" + rs.Model; got != "claude/opus" {
		t.Fatalf("reviewer runs on %s, want claude/opus", got)
	}
}

// An author whose model the provider refused is recorded for the fleet, so
// its next start runs the medium-tier model on the same provider.
func TestARefusedAuthorModelIsRecordedForTheFleet(t *testing.T) {
	ctx := context.Background()
	st, err := store.Open(filepath.Join(t.TempDir(), "s.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	if err := st.EnqueueWorkItem(ctx, store.WorkItem{ID: "w-1", SourceKind: "direct", ExternalID: "d-1", Repo: "org/r",
		EpicID: "ep-m", AgentID: "nova", Priority: 1, PayloadJSON: `{"thread_id":"d-1"}`}, time.Now()); err != nil {
		t.Fatal(err)
	}
	res := harnesses.RunResult{Outcome: harnesses.OutcomeModelRefused, ErrorDetail: "model is not supported"}
	models := &harnesses.ModelSubstitutes{Tiers: harnesses.ModelTiers{Tiers: map[string]map[string][]string{"codex": {"medium": {"gpt-6.2-sol"}}}}}
	sched := &Scheduler{OwnerID: "v", Store: st, AgentSlots: map[string]int{"*": 1}, LeaseTTL: time.Minute,
		Executor:     &stubWorkExecutor{fn: func(*store.WorkItem) ExecutionOutcome { return providerFailureOutcome(res, "codex", "gpt-5.6-terra") }},
		NextAgent:    func(a string, _ bool) string { return a },
		ModelRefused: models.Refused}
	if _, err := sched.Tick(ctx, 1); err != nil {
		t.Fatal(err)
	}
	sched.Wait()
	item, _, _ := st.WorkItemByID(ctx, "w-1")
	eng := harnesses.AgentEngine{Runtime: "auto", Order: []string{"codex", "claude"}, Models: map[string]string{"codex": "gpt-5.6-terra", "claude": "opus"}}
	// As prepareAgentRuntime does: the substitute first, then the job's own failures.
	next := models.Apply(eng, "", "").WithoutFailed(providerFailures(item.PayloadJSON), time.Now())
	if _, prov, model := harnesses.ResolveRuntime(next, "deep", true); prov+"/"+model != "codex/gpt-6.2-sol" {
		t.Fatalf("next start runs on %s/%s; want codex's medium model", prov, model)
	}
}
