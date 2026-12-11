// Package verify holds the worker smoke checks: the per-repo check that the
// agent CLI starts in the worker image, and a repo's post-PR smoke command.
// The repo's verify command itself runs inside the job's worker container
// (scheduler/worker_verify.go).
package verify
