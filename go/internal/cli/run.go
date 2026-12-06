package cli

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/runner"
)

const (
	ExitPoolUnavailable = 69
	ExitPoolError       = 70
	ExitWaitTimeout     = 75
)

// RunOptions configures a `vapula run` offload invocation.
type RunOptions struct {
	ControllerURL string
	Token         string
	WorkDir       string
	Repo          string
	Tree          string
	Requires      string
	WaitSeconds   int
	DryRun        bool
	Command       []string
	Stdout        io.Writer
	Stderr        io.Writer
}

type ticketLeaseResponse struct {
	RunID     string `json:"run_id"`
	RunnerURL string `json:"runner_url"`
	Ticket    string `json:"ticket"`
	Host      string `json:"host"`
	RetryIn   int    `json:"retry_in"`
	Reason    string `json:"reason"`
}

// RunOffload requests a compute-pool ticket, streams the workspace archive to the
// assigned vapula-runner, writes output, and returns the exact exit code.
func RunOffload(ctx context.Context, opts RunOptions) int {
	if opts.Stdout == nil {
		opts.Stdout = os.Stdout
	}
	if opts.Stderr == nil {
		opts.Stderr = os.Stderr
	}
	if len(opts.Command) == 0 {
		fmt.Fprintln(opts.Stderr, "vapula run: command is required after --")
		return 2
	}
	reqMap := map[string]any{"cmd": opts.Command}
	if opts.Requires != "" {
		reqMap["requires"] = opts.Requires
	}
	if opts.Repo != "" {
		reqMap["repo"] = opts.Repo
	}
	if opts.Tree != "" {
		reqMap["tree"] = opts.Tree
	}
	canon, err := runner.CanonicalRequest(reqMap)
	if err != nil {
		fmt.Fprintf(opts.Stderr, "vapula run: canonical request error: %v\n", err)
		return ExitPoolError
	}

	client := adapters.NewHTTPClient(60 * time.Second)
	lease, code := acquireLease(ctx, client, opts, canon)
	if code != 0 {
		return code
	}
	if opts.DryRun {
		fmt.Fprintf(opts.Stdout, "dry-run: host=%s runner=%s run_id=%s\n", lease.Host, lease.RunnerURL, lease.RunID)
		return 0
	}

	var tarBuf bytes.Buffer
	if err := packDirectoryTar(opts.WorkDir, &tarBuf); err != nil {
		fmt.Fprintf(opts.Stderr, "vapula run: archive error: %v\n", err)
		return ExitPoolError
	}

	runURL := strings.TrimRight(lease.RunnerURL, "/") + "/v1/runs/" + lease.RunID
	httpReq, err := http.NewRequestWithContext(ctx, http.MethodPost, runURL, &tarBuf)
	if err != nil {
		fmt.Fprintf(opts.Stderr, "vapula run: build runner request: %v\n", err)
		return ExitPoolError
	}
	httpReq.Header.Set("Authorization", "Bearer "+lease.Ticket)
	httpReq.Header.Set("Vapula-Run", base64.RawURLEncoding.EncodeToString(canon))

	resp, err := client.Do(httpReq)
	if err != nil {
		fmt.Fprintf(opts.Stderr, "vapula run: runner unreachable: %v\n", err)
		return ExitPoolUnavailable
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 500 {
		fmt.Fprintf(opts.Stderr, "vapula run: runner returned HTTP %d\n", resp.StatusCode)
		return ExitPoolUnavailable
	}
	if resp.StatusCode >= 400 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 2048))
		fmt.Fprintf(opts.Stderr, "vapula run: runner refused (%d): %s\n", resp.StatusCode, strings.TrimSpace(string(msg)))
		return ExitPoolError
	}

	var runResp struct {
		ExitCode int    `json:"exit_code"`
		Outcome  string `json:"outcome"`
		Error    string `json:"error"`
		Output   string `json:"output"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&runResp); err != nil {
		fmt.Fprintf(opts.Stderr, "vapula run: invalid runner reply: %v\n", err)
		return ExitPoolError
	}
	if runResp.Output != "" {
		_, _ = io.WriteString(opts.Stdout, runResp.Output)
	}
	if runResp.Outcome == "infra_error" {
		fmt.Fprintf(opts.Stderr, "vapula run: %s\n", runResp.Error)
		return ExitPoolUnavailable
	}
	return runResp.ExitCode
}

func acquireLease(ctx context.Context, client *http.Client, opts RunOptions, canon []byte) (ticketLeaseResponse, int) {
	deadline := time.Now().Add(time.Duration(opts.WaitSeconds) * time.Second)
	endpoint := strings.TrimRight(opts.ControllerURL, "/") + "/api/v1/compute/lease"
	payload, _ := json.Marshal(map[string]any{
		"request_b64": base64.RawURLEncoding.EncodeToString(canon),
		"requires":    opts.Requires,
		"repo":        opts.Repo,
		"tree":        opts.Tree,
		"dry_run":     opts.DryRun,
	})

	for {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(payload))
		if err != nil {
			fmt.Fprintf(opts.Stderr, "vapula run: invalid controller url: %v\n", err)
			return ticketLeaseResponse{}, ExitPoolError
		}
		req.Header.Set("Content-Type", "application/json")
		if opts.Token != "" {
			req.Header.Set("Authorization", "Bearer "+opts.Token)
		}
		resp, err := client.Do(req)
		if err != nil {
			fmt.Fprintf(opts.Stderr, "vapula run: controller unreachable: %v\n", err)
			return ticketLeaseResponse{}, ExitPoolUnavailable
		}
		var lease ticketLeaseResponse
		_ = json.NewDecoder(resp.Body).Decode(&lease)
		resp.Body.Close()

		if resp.StatusCode == http.StatusOK && lease.RunID != "" {
			return lease, 0
		}
		if resp.StatusCode == http.StatusServiceUnavailable || resp.StatusCode == http.StatusTooManyRequests {
			if opts.WaitSeconds <= 0 || !time.Now().Before(deadline) {
				fmt.Fprintf(opts.Stderr, "vapula run: no free pool host (%s)\n", lease.Reason)
				return ticketLeaseResponse{}, ExitWaitTimeout
			}
			wait := time.Duration(lease.RetryIn) * time.Second
			if wait <= 0 {
				wait = 2 * time.Second
			}
			select {
			case <-ctx.Done():
				return ticketLeaseResponse{}, ExitWaitTimeout
			case <-time.After(wait):
			}
			continue
		}
		fmt.Fprintf(opts.Stderr, "vapula run: lease failed (HTTP %d): %s\n", resp.StatusCode, lease.Reason)
		return ticketLeaseResponse{}, ExitPoolError
	}
}

func packDirectoryTar(root string, dst io.Writer) error {
	if root == "" {
		return errors.New("empty working directory")
	}
	tw := tar.NewWriter(dst)
	defer tw.Close()
	return filepath.WalkDir(root, func(path string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		rel, err := filepath.Rel(root, path)
		if err != nil || rel == "." {
			return err
		}
		if d.IsDir() && (d.Name() == ".git" || d.Name() == "node_modules" || d.Name() == ".worktrees") {
			return filepath.SkipDir
		}
		if d.Name() == ".env" {
			return nil
		}
		info, err := d.Info()
		if err != nil || !info.Mode().IsRegular() {
			return nil
		}
		hdr, err := tar.FileInfoHeader(info, "")
		if err != nil {
			return err
		}
		hdr.Name = filepath.ToSlash(rel)
		if err := tw.WriteHeader(hdr); err != nil {
			return err
		}
		f, err := os.Open(path)
		if err != nil {
			return err
		}
		defer f.Close()
		_, err = io.Copy(tw, f)
		return err
	})
}
