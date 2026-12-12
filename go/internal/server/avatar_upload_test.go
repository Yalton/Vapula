package server

import (
	"bytes"
	"encoding/base64"
	"encoding/json"
	"image"
	"image/color"
	"image/png"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

func pngOf(t *testing.T, side int, c color.Color) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, side, side))
	for i := range img.Pix {
		img.Pix[i] = 0
	}
	img.Set(0, 0, c)
	var b bytes.Buffer
	if err := png.Encode(&b, img); err != nil {
		t.Fatal(err)
	}
	return b.Bytes()
}

// webpLossless is a VP8L header for a w x h picture: enough for the size check.
func webpLossless(w, h int) []byte {
	bits := uint32(w-1) | uint32(h-1)<<14
	d := []byte("RIFF\x00\x00\x00\x00WEBPVP8L\x00\x00\x00\x00\x2f")
	d = append(d, byte(bits), byte(bits>>8), byte(bits>>16), byte(bits>>24))
	return append(d, make([]byte, 16)...)
}

// vap-dqju.8: Settings uploads an agent's picture; the agent's avatar names
// it, GET /avatars/{name} serves it, and the picture it replaced is removed.
func TestAnAgentPictureUploadIsCheckedStoredAndServed(t *testing.T) {
	srv, url, _ := scopeFixture(t)
	settings := `{"version":3,"agents":[{"id":"anvil","name":"Anvil","engine":{"runtime":"opencode","provider":"local","model":"deep"},"modes":["direct"]}],"fleet":{"usage_threshold":70}}`
	if err := os.WriteFile(filepath.Join(srv.cfg.StateDir, "settings.json"), []byte(settings), 0o600); err != nil {
		t.Fatal(err)
	}
	upload := func(token, agent string, pic []byte, prefix string) (int, map[string]any) {
		t.Helper()
		body, _ := json.Marshal(map[string]string{"image": prefix + base64.StdEncoding.EncodeToString(pic)})
		return avatarCall(t, "POST", url+"/api/agents/"+agent+"/avatar", token, string(body))
	}
	first := pngOf(t, 256, color.White)
	code, out := upload("tok-owner", "anvil", first, "data:image/png;base64,")
	name, _ := out["avatar"].(string)
	if code != http.StatusOK || !regexp.MustCompile(`^anvil-[0-9a-f]{12}\.png$`).MatchString(name) || out["version"] != 4.0 {
		t.Fatalf("upload = %d %v", code, out)
	}
	cfg, _ := srv.settings.Load()
	if cfg.Agents[0].Avatar != name {
		t.Fatalf("agent avatar = %q, want %q", cfg.Agents[0].Avatar, name)
	}
	resp, err := http.Get(url + "/avatars/" + name)
	if err != nil {
		t.Fatal(err)
	}
	served, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || !bytes.Equal(served, first) || resp.Header.Get("Content-Type") != "image/png" {
		t.Fatalf("GET /avatars/%s = %d %s, %d bytes", name, resp.StatusCode, resp.Header.Get("Content-Type"), len(served))
	}
	if code, _ := avatarCall(t, "GET", url+"/api/contacts", "tok-owner", ""); code != http.StatusOK {
		t.Fatalf("contacts = %d", code)
	}

	// A WebP replaces it; the PNG is removed.
	code, out = upload("tok-owner", "anvil", webpLossless(256, 256), "")
	second, _ := out["avatar"].(string)
	if code != http.StatusOK || !strings.HasSuffix(second, ".webp") {
		t.Fatalf("webp upload = %d %v", code, out)
	}
	if _, err := os.Stat(filepath.Join(srv.avatarDir(), name)); !os.IsNotExist(err) {
		t.Fatalf("the replaced picture is still there: %v", err)
	}

	for _, c := range []struct {
		why    string
		token  string
		agent  string
		pic    []byte
		want   int
		inBody string
	}{
		{"not a picture", "tok-owner", "anvil", []byte("\xff\xd8\xff\xe0 a jpeg"), 400, "only WebP or PNG"},
		{"too big a side", "tok-owner", "anvil", webpLossless(2048, 16), 400, "at most 1024x1024"},
		{"no such agent", "tok-owner", "nobody", first, 404, ""},
		{"a scoped client", "tok-pc", "anvil", first, 403, ""},
	} {
		if code, out := upload(c.token, c.agent, c.pic, ""); code != c.want || !strings.Contains(stringOf(out["error"]), c.inBody) {
			t.Errorf("%s: %d %v, want %d", c.why, code, out, c.want)
		}
	}
	if code, _ := avatarCall(t, "POST", url+"/api/agents/anvil/avatar", "tok-owner", `{"image":"not base64!"}`); code != 400 {
		t.Errorf("bad base64 = %d, want 400", code)
	}
	if code, _ := avatarCall(t, "POST", url+"/api/agents/anvil/avatar", "tok-owner", `{"image":"`+strings.Repeat("A", maxAvatarBody)+`"}`); code != 400 {
		t.Errorf("oversized body = %d, want 400", code)
	}
	cfg, _ = srv.settings.Load()
	if cfg.Agents[0].Avatar != second {
		t.Fatalf("a refused upload changed the avatar to %q", cfg.Agents[0].Avatar)
	}
}

func stringOf(v any) string { s, _ := v.(string); return s }

func avatarCall(t *testing.T, method, url, token, body string) (int, map[string]any) {
	t.Helper()
	req, _ := http.NewRequest(method, url, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+token)
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, _ := io.ReadAll(resp.Body)
	var out map[string]any
	_ = json.Unmarshal(raw, &out)
	return resp.StatusCode, out
}
