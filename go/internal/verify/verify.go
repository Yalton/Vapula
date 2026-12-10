package verify

import (
	"bytes"
	"context"
	"fmt"
	"strings"
	"time"

	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

const DefaultVerifyTimeoutSeconds = 300

// Candidate describes a completed worker workspace ready for verification.
type Candidate struct {
	RunID                  string
	Repo                   string
	WorkspaceDir           string
	VerifyCommand          []string
	Requires               string
	ChangedFiles           []string
	AllowStaticArcFastPath bool
	// BaseRef is the git ref of the branch the candidate targets (for example
	// "origin/main"), used to tell pre-existing test failures from new ones.
	BaseRef string
}

// Result is the structured outcome of verifying a Candidate.
type Result struct {
	Outcome        Outcome
	Detail         string
	Output         string
	EnvHash        string
	LearnedTimeout int
}

// Verifier runs offline verification against cached runner environments and
// learns per-repo timeouts in store without charging infra faults to the model.
type Verifier struct {
	Executor     runner.Executor
	Store        *store.Store
	EnvCacheRoot string
}

// Verify executes verification asynchronously under ctx with learned per-repo
// timeouts. When the candidate fails and BaseRef is set, the same check runs
// once on the base commit (cached per base SHA) so tests that already fail
// there do not block the candidate.
func (v Verifier) Verify(ctx context.Context, cand Candidate) Result {
	res := v.verifyDir(ctx, cand, true)
	if res.Outcome == OutcomeCodeFail && strings.TrimSpace(cand.BaseRef) != "" {
		res = v.compareWithBase(ctx, cand, res)
	}
	return res
}

// verifyDir runs the verify command against cand.WorkspaceDir. learnTimeout
// is false for base-branch runs so they never change the repo's learned limit.
func (v Verifier) verifyDir(ctx context.Context, cand Candidate, learnTimeout bool) Result {
	envHash := EnvCacheKey(cand.WorkspaceDir)
	cmd := cand.VerifyCommand
	staticArc := cand.AllowStaticArcFastPath && IsStaticArcOnlyDiff(cand.ChangedFiles)
	if staticArc {
		cmd = []string{"sh", "-c", "arc validate && arc gate"}
	}

	runCfg, err := runner.LoadRunConfig(cand.WorkspaceDir, cand.Requires)
	if err != nil {
		return Result{Outcome: OutcomeEnvError, Detail: err.Error(), EnvHash: envHash}
	}

	var extraMounts []runner.BindMount
	if !staticArc && v.EnvCacheRoot != "" {
		envDir, extraEnv, prepErr := PrepareEnv(ctx, v.Executor, runCfg, v.EnvCacheRoot, cand.Repo, cand.WorkspaceDir, envHash)
		if prepErr != nil {
			return Result{Outcome: OutcomeEnvError, Detail: prepErr.Error(), EnvHash: envHash}
		}
		if envDir != "" {
			extraMounts = append(extraMounts, runner.BindMount{Source: envDir, Target: "/verify-env", ReadOnly: true})
			if runCfg.Env == nil {
				runCfg.Env = map[string]string{}
			}
			for k, val := range extraEnv {
				runCfg.Env[k] = val
			}
			if DetectEnvKind(cand.WorkspaceDir) == "node" {
				cmd = wrapNodeVerifyCommand(cmd)
			}
		}
	}
	runCfg.Network = "none"
	quietPythonCaches(&runCfg)

	timeoutSec := DefaultVerifyTimeoutSeconds
	if runCfg.ExplicitTimeout > timeoutSec {
		timeoutSec = runCfg.ExplicitTimeout
		if timeoutSec > 1800 {
			timeoutSec = 1800
		}
	}
	if v.Store != nil {
		if learned, err := v.Store.GetRepoVerifyTimeout(ctx, cand.Repo); err == nil && learned > timeoutSec {
			timeoutSec = learned
		}
	}

	runCtx, cancel := context.WithTimeout(ctx, time.Duration(timeoutSec)*time.Second)
	defer cancel()

	var out bytes.Buffer
	execRes := v.Executor.Execute(runCtx, runner.ExecSpec{
		RunID:        cand.RunID,
		WorkspaceDir: cand.WorkspaceDir,
		Repo:         cand.Repo,
		Config:       runCfg,
		Command:      cmd,
		ReadOnlyWork: true,
		ExtraMounts:  extraMounts,
	}, &out, &out)

	outcome, detail := ClassifyFailure(execRes.ExitCode, execRes.Outcome, out.String(), false)
	learned := 0
	if outcome == OutcomeTimeout && v.Store != nil && learnTimeout {
		learned, _ = v.Store.RecordRepoVerifyTimeout(ctx, cand.Repo, timeoutSec, time.Now())
	}
	return Result{
		Outcome:        outcome,
		Detail:         detail,
		Output:         out.String(),
		EnvHash:        envHash,
		LearnedTimeout: learned,
	}
}

// quietPythonCaches stops Python and pytest writing caches into the read-only
// workspace, so their "Read-only file system" warnings never reach the output.
func quietPythonCaches(cfg *runner.RunConfig) {
	if cfg.Env == nil {
		cfg.Env = map[string]string{}
	}
	if _, ok := cfg.Env["PYTHONDONTWRITEBYTECODE"]; !ok {
		cfg.Env["PYTHONDONTWRITEBYTECODE"] = "1"
	}
	if opts := cfg.Env["PYTEST_ADDOPTS"]; !strings.Contains(opts, "cacheprovider") {
		cfg.Env["PYTEST_ADDOPTS"] = strings.TrimSpace(opts + " -p no:cacheprovider")
	}
}

func wrapNodeVerifyCommand(cmd []string) []string {
	if len(cmd) == 0 {
		return cmd
	}
	var inner string
	if len(cmd) == 3 && (cmd[0] == "sh" || cmd[0] == "/bin/sh") && cmd[1] == "-c" {
		inner = cmd[2]
	} else {
		quoted := make([]string, len(cmd))
		for i, a := range cmd {
			quoted[i] = "'" + strings.ReplaceAll(a, "'", `'\''`) + "'"
		}
		inner = strings.Join(quoted, " ")
	}
	script := fmt.Sprintf(
		`set -e && mkdir -p /tmp/verify-work && cp -a /workspace/. /tmp/verify-work/ && rm -rf /tmp/verify-work/node_modules && mkdir -p /tmp/verify-work/node_modules && for p in /verify-env/node_modules/* /verify-env/node_modules/.bin; do [ -e "$p" ] && ln -s "$p" /tmp/verify-work/node_modules/; done && cd /tmp/verify-work && %s`,
		inner,
	)
	return []string{"sh", "-c", script}
}
