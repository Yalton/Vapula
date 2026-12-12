package server

import (
	"context"
	"strings"
	"time"

	"vapula.dev/vapula/internal/adapters"
	"vapula.dev/vapula/internal/store"
)

// prState asks the forge whether a thread's pull request is open, merged or
// closed, so a caller can tell "PR delivered" from "work finished" (vap-3eu9).
// The thread's own state says only that a PR exists. It answers "unknown"
// when the forge cannot be read.
func (s *Server) prState(ctx context.Context, th store.Thread) string {
	reader, ok := s.forge.(adapters.PRReader)
	if !ok || th.PRNumber <= 0 {
		return "unknown"
	}
	target, err := adapters.ParseRepoTarget(th.Repo, "", "", "")
	if err != nil {
		return "unknown"
	}
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	pr, err := reader.GetPR(ctx, target.ForgeOwner(), target.Name, th.PRNumber)
	switch {
	case err != nil:
		return "unknown"
	case pr.Merged:
		return "merged"
	case strings.EqualFold(pr.State, "closed"):
		return "closed"
	}
	return "open"
}
