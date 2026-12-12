package broker

import (
	"fmt"
	"os"
	"path/filepath"
)

// LoginSources are where each vendor CLI writes its login under the home
// it ran in.
var LoginSources = map[string]string{
	"claude": filepath.Join(".claude", ".credentials.json"),
	"codex":  filepath.Join(".codex", "auth.json"),
}

// InstallLogin moves the login a vendor CLI wrote under scratch into the
// broker's credentials dir, mode 0600, and deletes the source. A login
// without both an access and a refresh token is refused: the broker could
// not keep it fresh.
func InstallLogin(provider, scratch, credentialsDir string) (string, error) {
	src, ok := LoginSources[provider]
	if !ok {
		return "", fmt.Errorf("unknown provider %q", provider)
	}
	source := filepath.Join(scratch, src)
	data, err := readLogin(source)
	if err != nil || !loginUsable(provider, data) {
		return "", fmt.Errorf("%s login produced no usable credential", provider)
	}
	dir := filepath.Join(credentialsDir, provider)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return "", err
	}
	_ = os.Chmod(dir, 0o700)
	_ = os.Chmod(credentialsDir, 0o700)
	target := filepath.Join(dir, loginFiles[provider])
	if err := writeLoginAtomically(target, data); err != nil {
		return "", err
	}
	_ = os.Remove(source)
	return target, nil
}

func loginUsable(provider string, data map[string]any) bool {
	str := func(m map[string]any, k string) bool { s, _ := m[k].(string); return s != "" }
	if provider == "claude" {
		oauth, _ := data["claudeAiOauth"].(map[string]any)
		return oauth != nil && str(oauth, "accessToken") && str(oauth, "refreshToken")
	}
	tokens, _ := data["tokens"].(map[string]any)
	return tokens != nil && str(tokens, "access_token") && str(tokens, "refresh_token")
}
