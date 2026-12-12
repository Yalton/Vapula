package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
)

// Agent pictures (vap-dqju.8): POST /api/agents/{id}/avatar takes a WebP or
// PNG as base64 (a data: URL prefix is allowed). The browser crops it to
// 256x256, but the server trusts none of that: it checks the picture's own
// header and caps its size. The picture is stored under the state
// directory's avatars/ as <id>-<12 hex of its SHA-256>.<kind>, so a new
// picture gets a new name and busts caches; the agent's avatar is set to that
// name and the pictures no agent names any more are removed.

const (
	maxAvatarBytes = 512 * 1024
	maxAvatarSide  = 1024
	// The upload is base64 in JSON: 4/3 of the picture plus room for the wrapper.
	maxAvatarBody = maxAvatarBytes*4/3 + 1024
)

// avatarName matches an uploaded picture's file name; anything else in the
// avatars directory is never served from it or removed.
var avatarName = regexp.MustCompile(`^[a-z][a-z0-9-]{0,31}-[0-9a-f]{12}\.(webp|png)$`)

var pngMagic = []byte("\x89PNG\r\n\x1a\n")

// avatarMu serialises picture uploads with their settings save and prune.
var avatarMu sync.Mutex

// avatarDir is where uploaded pictures are kept.
func (s *Server) avatarDir() string { return filepath.Join(s.cfg.StateDir, "avatars") }

// decodeAvatar is the picture in an upload body's image field.
func decodeAvatar(image string) ([]byte, error) {
	if image == "" {
		return nil, errors.New("image must be a base64 picture")
	}
	if strings.HasPrefix(image, "data:") {
		_, image, _ = strings.Cut(image, ",")
	}
	raw, err := base64.StdEncoding.DecodeString(image)
	if err != nil {
		return nil, errors.New("image is not valid base64")
	}
	if len(raw) == 0 {
		return nil, errors.New("the picture is empty")
	}
	if len(raw) > maxAvatarBytes {
		return nil, errors.New("the picture is larger than 512 KB")
	}
	return raw, nil
}

// avatarKind is "webp" or "png" from the picture's own header, checked to be
// at most maxAvatarSide on each side.
func avatarKind(data []byte) (string, error) {
	var kind string
	var w, h int
	switch {
	case len(data) >= 24 && bytes.Equal(data[:8], pngMagic) && string(data[12:16]) == "IHDR":
		kind = "png"
		w, h = int(binary.BigEndian.Uint32(data[16:20])), int(binary.BigEndian.Uint32(data[20:24]))
	case len(data) >= 30 && string(data[:4]) == "RIFF" && string(data[8:12]) == "WEBP":
		kind = "webp"
		var err error
		if w, h, err = webpSize(data); err != nil {
			return "", err
		}
	default:
		return "", errors.New("only WebP or PNG pictures are accepted")
	}
	if w < 1 || h < 1 || w > maxAvatarSide || h > maxAvatarSide {
		return "", fmt.Errorf("the picture must be at most %dx%d", maxAvatarSide, maxAvatarSide)
	}
	return kind, nil
}

func webpSize(d []byte) (int, int, error) {
	le24 := func(b []byte) int { return int(b[0]) | int(b[1])<<8 | int(b[2])<<16 }
	bad := errors.New("not a valid WebP picture")
	switch string(d[12:16]) {
	case "VP8X":
		return 1 + le24(d[24:27]), 1 + le24(d[27:30]), nil
	case "VP8 ":
		if !bytes.Equal(d[23:26], []byte{0x9d, 0x01, 0x2a}) {
			return 0, 0, bad
		}
		return int(binary.LittleEndian.Uint16(d[26:28]) & 0x3fff), int(binary.LittleEndian.Uint16(d[28:30]) & 0x3fff), nil
	case "VP8L":
		if len(d) < 25 || d[20] != 0x2f {
			return 0, 0, bad
		}
		bits := binary.LittleEndian.Uint32(d[21:25])
		return int(bits&0x3fff) + 1, int((bits>>14)&0x3fff) + 1, nil
	}
	return 0, 0, bad
}

func (s *Server) handleAvatarUpload(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	var body struct {
		Image string `json:"image"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxAvatarBody)).Decode(&body); err != nil {
		writeError(w, r, http.StatusBadRequest, "the upload must be JSON {\"image\": \"<base64>\"} of at most 512 KB", "avatar", nil)
		return
	}
	data, err := decodeAvatar(body.Image)
	if err == nil {
		_, err = avatarKind(data)
	}
	if err != nil {
		writeError(w, r, http.StatusBadRequest, err.Error(), "avatar", nil)
		return
	}
	kind, _ := avatarKind(data)

	avatarMu.Lock()
	defer avatarMu.Unlock()
	cfg, err := s.settings.Load()
	if err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	idx := -1
	for i, a := range cfg.Agents {
		if a.ID == id {
			idx = i
		}
	}
	if idx < 0 {
		writeError(w, r, http.StatusNotFound, "no such agent", "id", nil)
		return
	}
	sum := sha256.Sum256(data)
	name := fmt.Sprintf("%s-%s.%s", id, hex.EncodeToString(sum[:])[:12], kind)
	if !avatarName.MatchString(name) {
		writeError(w, r, http.StatusBadRequest, "this agent's id cannot name a picture", "id", nil)
		return
	}
	if err := writeFileAtomic(filepath.Join(s.avatarDir(), name), data); err != nil {
		writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
		return
	}
	cfg.Agents[idx].Avatar = name
	saved, version, err := s.settings.Save(cfg, cfg.Version)
	if err != nil {
		s.pruneAvatars(nil) // the picture this upload wrote, when the save failed
		status := http.StatusInternalServerError
		if errors.Is(err, ErrVersionConflict) {
			status = http.StatusConflict
		}
		writeError(w, r, status, err.Error(), "", &version)
		return
	}
	s.pruneAvatars(&saved)
	writeJSON(w, http.StatusOK, map[string]any{"avatar": name, "version": version})
}

// pruneAvatars removes the uploaded pictures no agent names. cfg is the
// settings just saved, or nil to read them.
func (s *Server) pruneAvatars(cfg *FleetSettings) {
	if cfg == nil {
		cur, err := s.settings.Load()
		if err != nil {
			return
		}
		cfg = &cur
	}
	keep := map[string]bool{}
	for _, a := range cfg.Agents {
		keep[a.Avatar] = true
	}
	entries, err := os.ReadDir(s.avatarDir())
	if err != nil {
		return
	}
	for _, e := range entries {
		if avatarName.MatchString(e.Name()) && !keep[e.Name()] {
			_ = os.Remove(filepath.Join(s.avatarDir(), e.Name()))
		}
	}
}

// writeFileAtomic writes data to path, mode 0644, through a temporary file.
func writeFileAtomic(path string, data []byte) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(filepath.Dir(path), "."+filepath.Base(path)+".*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	if err := os.Chmod(tmp.Name(), 0o644); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), path)
}
