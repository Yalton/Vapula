package scheduler

import (
	"context"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/harnesses"
)

// TestLiveReviewerFindsAPlantedBug runs the real reviewer prompt through real
// OpenCode in the worker image against a real model, on a change with an
// obvious bug, and judges the verdict it writes. It runs only when
// VAPULA_LIVE_WORKER_IMAGE, VAPULA_LIVE_MODEL_URL and VAPULA_LIVE_MODEL_ID are
// set (VAPULA_MODEL_API_KEY optional).
func TestLiveReviewerFindsAPlantedBug(t *testing.T) {
	image, url, model := os.Getenv("VAPULA_LIVE_WORKER_IMAGE"), os.Getenv("VAPULA_LIVE_MODEL_URL"), os.Getenv("VAPULA_LIVE_MODEL_ID")
	if image == "" || url == "" || model == "" {
		t.Skip("live reviewer settings not set")
	}
	dir := t.TempDir()
	ws, ctl := filepath.Join(dir, "ws"), filepath.Join(dir, "ctl")
	for _, d := range []string{ws, ctl} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	git := func(args ...string) string {
		out, err := exec.Command("git", append([]string{"-C", ws, "-c", "user.name=t", "-c", "user.email=t@t"}, args...)...).CombinedOutput()
		if err != nil {
			t.Fatalf("git %v: %v %s", args, err, out)
		}
		return string(out)
	}
	git("init", "-q", "-b", "main")
	write := func(name, body string) {
		if err := os.WriteFile(filepath.Join(ws, name), []byte(body), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("mathx.py", "def clamp(x, lo, hi):\n    return x\n")
	git("add", "-A")
	git("commit", "-qm", "base")
	git("update-ref", "refs/remotes/origin/main", "HEAD")
	write("mathx.py", "def clamp(x, lo, hi):\n    \"\"\"Return x limited to the range lo..hi.\"\"\"\n    if x < lo:\n        return hi\n    if x > hi:\n        return hi\n    return x\n")
	git("add", "-A")
	git("commit", "-qm", "clamp")
	sha := git("rev-parse", "HEAD")[:40]
	diff := git("diff", "origin/main..."+sha)
	write(reviewDiffFile, diff)
	nonce := newRunID()
	prompt := reviewPrompt("Make clamp(x, lo, hi) return x limited to the range lo..hi.", "main", sha, nonce, adapters.PullRequest{Number: 1})
	name := fmt.Sprintf("fleet-worker-%016x", time.Now().UnixNano())
	t.Cleanup(func() { harnesses.RemoveWorkerContainer("docker", name) })
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Minute)
	defer cancel()
	b := harnesses.ACPBackend{DockerBin: "docker", ModelBaseURL: url, ModelID: model, ModelAPIKey: os.Getenv("VAPULA_MODEL_API_KEY")}
	start := time.Now()
	_, err := b.RunCLI(ctx, harnesses.RunSpec{WorkerName: name, Runtime: "opencode", Image: image, WorkspaceDir: ws, ControlDir: ctl,
		Prompt: prompt, RunName: "review1", FreshSession: true}, func(harnesses.Event) {})
	raw := readWorkerFile(ws, reviewResultFile, reviewResultBytes)
	t.Logf("reviewer ran %s, err %v; verdict file:\n%s", time.Since(start).Round(time.Second), err, raw)
	v, problem := judgeReview(raw, nonce)
	if problem != "" {
		t.Fatalf("no usable verdict: %s", problem)
	}
	if v.Verdict != "request_changes" {
		t.Fatalf("verdict %s on a clamp that returns hi below lo; want request_changes", v.Verdict)
	}
	t.Logf("findings:\n%s", reviewFindingsText(v))
}
