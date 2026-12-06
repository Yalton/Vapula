package runner

import (
	"archive/tar"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"time"
)

// RunRequestPayload is the canonical JSON object carried in the Vapula-Run header.
type RunRequestPayload struct {
	Command  []string `json:"cmd"`
	Requires string   `json:"requires,omitempty"`
	Repo     string   `json:"repo,omitempty"`
	Tree     string   `json:"tree,omitempty"`
}

// Server serves the vapula-runner HTTP data port and capacity endpoint.
type Server struct {
	secret   string
	executor Executor
	caches   *CacheManager
	active   atomic.Int64
	mux      *http.ServeMux
}

// NewServer constructs a runner Server authenticated with ticket secret.
func NewServer(secret string, exec Executor) *Server {
	if exec == nil {
		exec = DockerExecutor{}
	}
	s := &Server{
		secret:   secret,
		executor: exec,
		caches:   NewCacheManager(),
		mux:      http.NewServeMux(),
	}
	s.mux.HandleFunc("GET /healthz", s.handleHealthz)
	s.mux.HandleFunc("GET /v1/capacity", s.handleCapacity)
	s.mux.HandleFunc("POST /v1/runs/{id}", s.handleRun)
	return s
}

// Handler returns the runner http.Handler.
func (s *Server) Handler() http.Handler {
	return s.mux
}

func (s *Server) handleHealthz(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": true})
}

func (s *Server) handleCapacity(w http.ResponseWriter, _ *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"cores":      runtime.NumCPU(),
		"active":     s.active.Load(),
		"warm_slots": s.caches.ActiveSlots(),
	})
}

func (s *Server) handleRun(w http.ResponseWriter, r *http.Request) {
	runID := r.PathValue("id")
	tok := strings.TrimSpace(strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer "))
	ticket, err := VerifyTicket(s.secret, runID, tok, time.Now().Unix(), MaxLifetime)
	if err != nil {
		writeRunnerErr(w, http.StatusUnauthorized, err.Error())
		return
	}
	rawReqB64 := strings.TrimSpace(r.Header.Get("Vapula-Run"))
	rawReq, err := base64.RawURLEncoding.DecodeString(rawReqB64)
	if err != nil {
		writeRunnerErr(w, http.StatusBadRequest, "invalid Vapula-Run header")
		return
	}
	if err := CheckRequest(ticket, rawReq); err != nil {
		writeRunnerErr(w, http.StatusForbidden, err.Error())
		return
	}
	var payload RunRequestPayload
	if err := json.Unmarshal(rawReq, &payload); err != nil || len(payload.Command) == 0 {
		writeRunnerErr(w, http.StatusBadRequest, "invalid run request payload")
		return
	}

	workDir, err := os.MkdirTemp("", "vapula-run-"+runID+"-")
	if err != nil {
		writeRunnerErr(w, http.StatusInternalServerError, "workspace creation failed")
		return
	}
	defer os.RemoveAll(workDir)

	if r.Body != nil && r.ContentLength != 0 {
		if err := extractTarSafe(r.Body, workDir); err != nil {
			writeRunnerErr(w, http.StatusBadRequest, "invalid workspace archive: "+err.Error())
			return
		}
	}

	runCfg, err := LoadRunConfig(workDir, payload.Requires)
	if err != nil {
		writeRunnerErr(w, http.StatusBadRequest, err.Error())
		return
	}

	if payload.Repo != "" && payload.Tree != "" {
		s.caches.TouchSlot(SlotKey(ticket.Client, payload.Repo, payload.Tree), time.Now())
	}

	s.active.Add(1)
	defer s.active.Add(-1)

	var outBuf strings.Builder
	res := s.executor.Execute(r.Context(), ExecSpec{
		RunID:        runID,
		WorkspaceDir: workDir,
		Repo:         payload.Repo,
		Config:       runCfg,
		Command:      payload.Command,
	}, &outBuf, &outBuf)

	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"run_id":    runID,
		"exit_code": res.ExitCode,
		"outcome":   res.Outcome,
		"error":     res.ErrorText,
		"output":    outBuf.String(),
	})
}

func extractTarSafe(r io.Reader, dst string) error {
	tr := tar.NewReader(r)
	cleanDst := filepath.Clean(dst) + string(os.PathSeparator)
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			return nil
		}
		if err != nil {
			return err
		}
		target := filepath.Join(dst, filepath.Clean(hdr.Name))
		if !strings.HasPrefix(target, cleanDst) && target != filepath.Clean(dst) {
			return errors.New("path traversal in archive")
		}
		switch hdr.Typeflag {
		case tar.TypeDir:
			if err := os.MkdirAll(target, 0o755); err != nil {
				return err
			}
		case tar.TypeReg:
			if err := os.MkdirAll(filepath.Dir(target), 0o755); err != nil {
				return err
			}
			f, err := os.OpenFile(target, os.O_CREATE|os.O_WRONLY|os.O_TRUNC, os.FileMode(hdr.Mode)&0o755)
			if err != nil {
				return err
			}
			_, copyErr := io.Copy(f, io.LimitReader(tr, 64*1024*1024))
			closeErr := f.Close()
			if copyErr != nil {
				return copyErr
			}
			if closeErr != nil {
				return closeErr
			}
		}
	}
}

func writeRunnerErr(w http.ResponseWriter, status int, msg string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": msg})
}
