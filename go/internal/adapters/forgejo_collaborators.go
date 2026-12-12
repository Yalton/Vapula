package adapters

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
)

// UserRepo is one repository the token's account can see.
type UserRepo struct {
	FullName string
	Owner    string
	Archived bool
	Empty    bool
}

// CurrentLogin is the login of the token's account.
func (f *ForgejoClient) CurrentLogin(ctx context.Context) (string, error) {
	var me struct {
		Login string `json:"login"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, "/user", nil, &me); err != nil {
		return "", err
	}
	return me.Login, nil
}

// ListUserRepos is one page of the repositories the token's account can see.
func (f *ForgejoClient) ListUserRepos(ctx context.Context, page, limit int) ([]UserRepo, error) {
	var raw []struct {
		FullName string `json:"full_name"`
		Owner    struct {
			Login string `json:"login"`
		} `json:"owner"`
		Archived bool `json:"archived"`
		Empty    bool `json:"empty"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, fmt.Sprintf("/user/repos?limit=%d&page=%d", limit, page), nil, &raw); err != nil {
		return nil, err
	}
	out := make([]UserRepo, 0, len(raw))
	for _, r := range raw {
		out = append(out, UserRepo{FullName: r.FullName, Owner: r.Owner.Login, Archived: r.Archived, Empty: r.Empty})
	}
	return out, nil
}

// HasCollaborator reports whether user is a collaborator on fullName with
// any permission. When the collaborator check is not decisive it asks for
// the permission itself and reports false only for "none".
func (f *ForgejoClient) HasCollaborator(ctx context.Context, fullName, user string) (bool, error) {
	path := "/repos/" + fullName + "/collaborators/" + url.PathEscape(user)
	_, err := f.doJSON(ctx, http.MethodGet, path, nil, nil)
	if err == nil {
		return true, nil
	}
	var se *StatusError
	if errors.As(err, &se) && se.Code == http.StatusNotFound {
		return false, nil
	}
	if errors.As(err, &se) && (se.Code == http.StatusUnauthorized || se.Code == http.StatusForbidden) {
		return false, err
	}
	var perm struct {
		Permission string `json:"permission"`
	}
	if _, err := f.doJSON(ctx, http.MethodGet, path+"/permission", nil, &perm); err != nil {
		return false, err
	}
	return perm.Permission != "" && perm.Permission != "none", nil
}

// AddCollaborator gives user permission ("read", "write", "admin") on
// fullName.
func (f *ForgejoClient) AddCollaborator(ctx context.Context, fullName, user, permission string) error {
	path := "/repos/" + fullName + "/collaborators/" + url.PathEscape(user)
	_, err := f.doJSON(ctx, http.MethodPut, path, map[string]string{"permission": permission}, nil)
	return err
}
