package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"image"
	"image/color"
	"image/png"
	"net/http"
	"net/http/httptest"
	"testing"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/store"
)

func testPNG(t *testing.T) []byte {
	t.Helper()
	img := image.NewRGBA(image.Rect(0, 0, 3, 2))
	img.Set(1, 1, color.RGBA{R: 200, A: 255})
	var buf bytes.Buffer
	if err := png.Encode(&buf, img); err != nil {
		t.Fatal(err)
	}
	return buf.Bytes()
}

// An agent uploads a picture, names it in a question, and the owner sees it in the Inbox and
// can open it; the hands flag reaches the Inbox too (vap-dqju.9).
func TestAQuestionCarriesItsPictureToTheOwner(t *testing.T) {
	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()
	principalSum := sha256.Sum256([]byte("desk-tok"))
	ownerSum := sha256.Sum256([]byte("owner-tok"))
	srv := New(config.Config{StateDir: t.TempDir()}, st, WithPassword("s3cr3t"), func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{Coordination: hostconfig.CoordPrincipalsCfg{Enabled: true, Principals: []hostconfig.CoordPrincipalSpec{
			{ID: "desk", TokenSHA256: hex.EncodeToString(principalSum[:]), Scopes: ownerCoordScopes}}}}
		s.auth.AddBearerHash(hex.EncodeToString(ownerSum[:]), "owner")
	})
	do := func(method, path, token, contentType string, body []byte) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, bytes.NewReader(body))
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		if contentType != "" {
			req.Header.Set("Content-Type", contentType)
		}
		w := httptest.NewRecorder()
		srv.Handler().ServeHTTP(w, req)
		return w
	}
	decode := func(w *httptest.ResponseRecorder) map[string]any {
		var m map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &m)
		return m
	}
	w := do("POST", "/api/v1/coordination/sessions", "desk-tok", "application/json",
		[]byte(`{"agentId":"claude-local","runtime":"claude-code","repository":"agents/Vapula","instanceId":"x:1"}`))
	if w.Code != http.StatusCreated {
		t.Fatalf("register: %d %s", w.Code, w.Body)
	}
	sess := decode(w)["sessionToken"].(string)
	pic := testPNG(t)

	upload := func(body []byte) *httptest.ResponseRecorder {
		return do("POST", "/api/v1/coordination/approvals/images?alt=the+hit+flash", sess, "image/png", body)
	}
	w = upload(pic)
	if w.Code != http.StatusCreated {
		t.Fatalf("upload: %d %s", w.Code, w.Body)
	}
	imageID := decode(w)["id"].(string)
	loose := decode(upload(pic))["id"].(string)
	if w := upload([]byte("not a png")); w.Code != http.StatusBadRequest {
		t.Fatalf("upload of a non-PNG: %d, want 400", w.Code)
	}
	apng := append(append([]byte{}, pic[:33]...), append([]byte{0, 0, 0, 8, 'a', 'c', 'T', 'L', 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0}, pic[33:]...)...)
	if w := upload(apng); w.Code != http.StatusBadRequest {
		t.Fatalf("upload of an animated PNG: %d %s, want 400", w.Code, w.Body)
	}

	ask := func(images string) *httptest.ResponseRecorder {
		return do("POST", "/api/v1/coordination/approvals", sess, "application/json",
			[]byte(`{"items":[{"title":"Does the flash read?","hands":true,"images":`+images+`}]}`))
	}
	if w := ask(`["` + imageID + `"]`); w.Code != http.StatusCreated {
		t.Fatalf("ask: %d %s", w.Code, w.Body)
	}
	if w := ask(`["` + imageID + `"]`); w.Code != http.StatusBadRequest {
		t.Fatalf("a picture used twice: %d %s, want 400", w.Code, w.Body)
	}

	w = do("GET", "/api/inbox", "owner-tok", "", nil)
	var inbox struct {
		Approvals struct {
			Open []struct {
				Items []struct {
					Hands  bool `json:"hands"`
					Images []struct {
						ID  string `json:"id"`
						Alt string `json:"alt"`
					} `json:"images"`
				} `json:"items"`
			} `json:"open"`
		} `json:"approvals"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &inbox); err != nil || len(inbox.Approvals.Open) != 1 {
		t.Fatalf("inbox: %d %s", w.Code, w.Body)
	}
	got := inbox.Approvals.Open[0].Items[0]
	if !got.Hands || len(got.Images) != 1 || got.Images[0].ID != imageID || got.Images[0].Alt != "the hit flash" {
		t.Fatalf("inbox item = %+v", got)
	}

	if w := do("GET", "/api/approvals/images/"+imageID, "", "", nil); w.Code != http.StatusUnauthorized {
		t.Fatalf("picture without login: %d, want 401", w.Code)
	}
	w = do("GET", "/api/approvals/images/"+imageID, "owner-tok", "", nil)
	if w.Code != http.StatusOK || !bytes.Equal(w.Body.Bytes(), pic) || w.Header().Get("Content-Type") != "image/png" ||
		w.Header().Get("Cache-Control") != "private, no-store" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("picture: %d %v", w.Code, w.Header())
	}
	if w := do("GET", "/api/approvals/images/"+loose, "owner-tok", "", nil); w.Code != http.StatusNotFound {
		t.Fatalf("a picture no question names: %d, want 404", w.Code)
	}
}
