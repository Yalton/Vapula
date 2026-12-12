package harnesses

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// TestLiveOpenCodeOnAModelThatOnlyStreamsSlashes runs real OpenCode in the
// real worker image against a stub model server whose every answer is an
// endless stream of '/' reasoning chunks, the 2026-12-11 failure. The run
// must end with ErrModelDegenerate (after one fresh session), naming the
// model, within minutes. It needs Docker and the image, so it runs only when
// VAPULA_LIVE_WORKER_IMAGE names one (e.g. fleet-worker:latest).
func TestLiveOpenCodeOnAModelThatOnlyStreamsSlashes(t *testing.T) {
	image := os.Getenv("VAPULA_LIVE_WORKER_IMAGE")
	if image == "" {
		t.Skip("VAPULA_LIVE_WORKER_IMAGE not set")
	}
	if err := exec.Command("docker", "image", "inspect", image).Run(); err != nil {
		t.Skipf("image %s not present", image)
	}
	var requests atomic.Int64
	mux := http.NewServeMux()
	mux.HandleFunc("/v1/models", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"object":"list","data":[{"id":"deep","object":"model","context_length":32768,"max_output_tokens":4096}]}`)
	})
	mux.HandleFunc("/v1/chat/completions", func(w http.ResponseWriter, r *http.Request) {
		requests.Add(1)
		w.Header().Set("Content-Type", "text/event-stream")
		fl, _ := w.(http.Flusher)
		for i := 0; ; i++ {
			chunk := fmt.Sprintf(`{"id":"c","object":"chat.completion.chunk","created":1,"model":"deep","choices":[{"index":0,"delta":{"reasoning_content":%q}}]}`,
				[]string{"/", "//", "/////"}[i%3])
			if _, err := fmt.Fprintf(w, "data: %s\n\n", chunk); err != nil {
				return
			}
			if fl != nil {
				fl.Flush()
			}
			select {
			case <-r.Context().Done():
				return
			case <-time.After(2 * time.Millisecond):
			}
		}
	})
	ln, err := net.Listen("tcp", "0.0.0.0:0")
	if err != nil {
		t.Fatal(err)
	}
	srv := &http.Server{Handler: mux}
	go srv.Serve(ln)
	t.Cleanup(func() { srv.Close() })
	port := ln.Addr().(*net.TCPAddr).Port

	dir := t.TempDir()
	ws, ctl := dir+"/ws", dir+"/ctl"
	for _, d := range []string{ws, ctl} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			t.Fatal(err)
		}
	}
	if out, err := exec.Command("git", "-C", ws, "init", "-q").CombinedOutput(); err != nil {
		t.Fatalf("git init: %v %s", err, out)
	}
	name := fmt.Sprintf("fleet-worker-livetest-%d", time.Now().UnixNano())
	t.Cleanup(func() { RemoveWorkerContainer("docker", name) })
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Minute)
	defer cancel()
	b := ACPBackend{DockerBin: "docker", ModelBaseURL: fmt.Sprintf("http://host.docker.internal:%d/v1", port), ModelID: "deep"}
	var retries atomic.Int64
	start := time.Now()
	_, err = b.RunCLI(ctx, RunSpec{WorkerName: name, Runtime: "opencode", Image: image, WorkspaceDir: ws, ControlDir: ctl,
		Prompt: "Write hello.txt containing hi."}, func(ev Event) {
		if ev.Kind == "model_retry" {
			retries.Add(1)
			t.Logf("model_retry: %s", ev.Text)
		}
	})
	t.Logf("ended after %s with %d model requests: %v", time.Since(start).Round(time.Second), requests.Load(), err)
	if !errors.Is(err, ErrModelDegenerate) {
		t.Fatalf("err = %v, want ErrModelDegenerate", err)
	}
	if !strings.Contains(err.Error(), "model deep") || retries.Load() != 1 {
		t.Fatalf("err = %v, model_retry events %d; want the model named and one fresh session", err, retries.Load())
	}
	if got := failedRunResult(err).Outcome; got != OutcomeModelDegenerate {
		t.Fatalf("outcome = %s", got)
	}
}
