package maintenance

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"regexp"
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
	// maxCollaborators caps settings fleet.extra_collaborators.
	maxCollaborators = 50
)

// Collaborator is an account given access on the owner's new repositories
// besides the bot (settings fleet.extra_collaborators), such as an agent
// runtime's own account (write) or a read-only service account (read).
type Collaborator struct {
	Login      string `json:"login"`
	Permission string `json:"permission"`
}

// giteaLogin is Gitea's user name syntax.
var giteaLogin = regexp.MustCompile(`^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,38})$`)

// ValidateCollaborators refuses more than maxCollaborators entries, a login
// that is not a Gitea user name, a login listed twice, and any permission
// but read or write: admin is never granted.
func ValidateCollaborators(list []Collaborator) error {
	if len(list) > maxCollaborators {
		return fmt.Errorf("fleet.extra_collaborators: at most %d accounts, got %d", maxCollaborators, len(list))
	}
	seen := map[string]bool{}
	for _, c := range list {
		if !giteaLogin.MatchString(c.Login) {
			return fmt.Errorf("fleet.extra_collaborators: %q is not a valid login", c.Login)
		}
		if seen[strings.ToLower(c.Login)] {
			return fmt.Errorf("fleet.extra_collaborators: %q is listed twice", c.Login)
		}
		seen[strings.ToLower(c.Login)] = true
		if c.Permission != "read" && c.Permission != "write" {
			return fmt.Errorf("fleet.extra_collaborators: permission for %q must be read or write, got %q", c.Login, c.Permission)
		}
	}
	return nil
}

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
// Each account in Extra is granted its permission on the same repositories
// by the same rule: only where it has no access, never changing access it
// has.
type BotAccess struct {
	Owner OwnerForge
	Bot   string
	Skip  []string
	Extra []Collaborator
}

// Grant is one collaborator added on one repository.
type Grant struct {
	Repo, Login, Permission string
}

// BotGrantReport is one pass's result.
type BotGrantReport struct {
	Granted []Grant
	// Failed holds the grants that failed, keyed "login on repo", with the
	// reason.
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
	if err := ValidateCollaborators(b.Extra); err != nil {
		return rep, err
	}
	grantees := []Collaborator{{Login: b.Bot, Permission: "write"}}
	for _, c := range b.Extra {
		if !strings.EqualFold(c.Login, b.Bot) {
			grantees = append(grantees, c)
		}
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
		for _, who := range grantees {
			if ctx.Err() != nil {
				return rep, ctx.Err()
			}
			key := who.Login + " on " + repo
			has, err := b.Owner.HasCollaborator(ctx, repo, who.Login)
			if err != nil {
				if refused(err) {
					return rep, ErrOwnerTokenRefused
				}
				rep.Failed[key] = err.Error()
				continue
			}
			if has {
				continue
			}
			if len(rep.Granted) >= botGrantMaxPerRun {
				rep.More = true
				return rep, nil
			}
			if err := b.Owner.AddCollaborator(ctx, repo, who.Login, who.Permission); err != nil {
				if refused(err) {
					return rep, ErrOwnerTokenRefused
				}
				rep.Failed[key] = err.Error()
				continue
			}
			rep.Granted = append(rep.Granted, Grant{Repo: repo, Login: who.Login, Permission: who.Permission})
		}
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
