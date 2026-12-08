package scheduler

import (
	"path/filepath"
)

// StagedBinaryWatcher detects when an atomic release symlink swap (e.g.
// ~/agent-fleet/current -> ~/agent-fleet/releases/<new-sha>) has staged a
// newer binary than the currently running executable.
type StagedBinaryWatcher struct {
	runningExe string
	currentBin string
}

// NewStagedBinaryWatcher inspects runningExe (already symlink-resolved) and,
// when it lives under .../releases/<sha>/bin/<name>, tracks the sibling
// .../current/bin/<name> symlink for atomic deploy updates.
func NewStagedBinaryWatcher(runningExe string) *StagedBinaryWatcher {
	if runningExe == "" {
		return &StagedBinaryWatcher{}
	}
	resolved, err := filepath.EvalSymlinks(runningExe)
	if err != nil {
		resolved = runningExe
	}
	binDir := filepath.Dir(resolved)
	relDir := filepath.Dir(binDir)
	releasesDir := filepath.Dir(relDir)
	if filepath.Base(binDir) != "bin" || filepath.Base(releasesDir) != "releases" {
		return &StagedBinaryWatcher{runningExe: resolved}
	}
	rootDir := filepath.Dir(releasesDir)
	return &StagedBinaryWatcher{
		runningExe: resolved,
		currentBin: filepath.Join(rootDir, "current", "bin", filepath.Base(resolved)),
	}
}

// HasNewerBinary returns true when the sibling current/bin/<name> symlink now
// resolves to a different executable path than the running process.
func (w *StagedBinaryWatcher) HasNewerBinary() bool {
	if w == nil || w.runningExe == "" || w.currentBin == "" {
		return false
	}
	target, err := filepath.EvalSymlinks(w.currentBin)
	if err != nil || target == "" {
		return false
	}
	return target != w.runningExe
}
