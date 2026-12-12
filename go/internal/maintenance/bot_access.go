package maintenance

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"vapula.dev/vapula/internal/adapters"
)

// OwnerForge is what the bot grant needs from the forge, called with the
// owner's token: only an owner can add collaborators.
type OwnerForge interface {
	CurrentLogin(ctx context.Context) (string, error)
	ListUserRepos(ctx context.Context, page, limit int) ([]adapters.UserRepo, error)
	HasCollaborator(ctx context.Context, fullName, user string) (bool, error)
	AddCollaborator(ctx context.Context, fullName, user, permission string) error
}

// Bot grant limits per pass; the next pass carries on where one stopped.
const (
	botGrantPageSize  = 50
	botGrantMaxPages  = 20
	botGrantMaxPerRun = 10
)

// DefaultBotGrantSkip are repositories the bot is never added to:
// Vapula's own repository, where the fleet must not develop itself.
var DefaultBotGrantSkip = []string{"agents/Vapula"}

// ErrOwnerTokenRefused means the owner token cannot read the account or
// add collaborators; no grant is possible until it is replaced.
var ErrOwnerTokenRefused = errors.New("the owner forge token was refused; it needs read:user and write:repository")

// BotAccess gives the bot write access on each of the owner's repositories
// it is not a collaborator on, so a job on a new repository can push its
// branch. The owner's repositories are those the owner account owns and
// those of the organisations orgOwners names it the owner of. A repository
// where the bot already has any permission is left as it is (one the owner
// gave it read on stays read), as are archived, empty and skipped ones.
type BotAccess struct {
	Owner OwnerForge
	Bot   string
	Skip  []string
}

// BotGrantReport is one pass's result.
type BotGrantReport struct {
	Granted []string
	// Failed holds the repositories whose grant failed, with the reason.
	Failed map[string]string
	// More is set when the pass stopped at its limit with repositories left.
	More bool
}

// Grant runs one pass. orgOwners maps an organisation to the login that
// owns it (settings fleet.org_owners).
func (b BotAccess) Grant(ctx context.Context, orgOwners map[string]string) (BotGrantReport, error) {
	rep := BotGrantReport{Failed: map[string]string{}}
	if strings.TrimSpace(b.Bot) == "" {
		return rep, errors.New("no bot login")
	}
	owner, err := b.Owner.CurrentLogin(ctx)
	if err != nil {
		return rep, ownerTokenErr(err)
	}
	owned := map[string]bool{strings.ToLower(owner): true}
	for org, login := range orgOwners {
		if strings.EqualFold(strings.TrimSpace(login), owner) {
			owned[strings.ToLower(org)] = true
		}
	}
	skip := map[string]bool{}
	for _, name := range b.Skip {
		skip[strings.ToLower(name)] = true
	}
	var candidates []string
	for page := 1; page <= botGrantMaxPages; page++ {
		repos, err := b.Owner.ListUserRepos(ctx, page, botGrantPageSize)
		if err != nil {
			return rep, ownerTokenErr(err)
		}
		for _, r := range repos {
			if !owned[strings.ToLower(r.Owner)] || r.Archived || r.Empty || skip[strings.ToLower(r.FullName)] {
				continue
			}
			candidates = append(candidates, r.FullName)
		}
		if len(repos) < botGrantPageSize {
			break
		}
	}
	for _, repo := range candidates {
		if ctx.Err() != nil {
			return rep, ctx.Err()
		}
		has, err := b.Owner.HasCollaborator(ctx, repo, b.Bot)
		if err != nil {
			if refused(err) {
				return rep, ErrOwnerTokenRefused
			}
			rep.Failed[repo] = err.Error()
			continue
		}
		if has {
			continue
		}
		if len(rep.Granted) >= botGrantMaxPerRun {
			rep.More = true
			break
		}
		if err := b.Owner.AddCollaborator(ctx, repo, b.Bot, "write"); err != nil {
			if refused(err) {
				return rep, ErrOwnerTokenRefused
			}
			rep.Failed[repo] = err.Error()
			continue
		}
		rep.Granted = append(rep.Granted, repo)
	}
	return rep, nil
}

func refused(err error) bool {
	var se *adapters.StatusError
	return errors.As(err, &se) && (se.Code == http.StatusUnauthorized || se.Code == http.StatusForbidden)
}

func ownerTokenErr(err error) error {
	if refused(err) {
		return ErrOwnerTokenRefused
	}
	return fmt.Errorf("forge: %w", err)
}
