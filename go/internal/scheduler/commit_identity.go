package scheduler

import (
	"cmp"

	"vapula.dev/vapula/internal/config"
)

// commitIdentity is the author and committer of the commits vapulad makes.
func (g GitPipelineExecutor) commitIdentity() (name, email string) {
	return cmp.Or(g.CommitName, config.DefaultCommitName), cmp.Or(g.CommitEmail, config.DefaultCommitEmail)
}
