package server

import (
	"bytes"
	"errors"
	"image/png"
	"io"
	"net/http"
	"time"

	"vapula.dev/vapula/internal/store"
)

// Limits on a picture an agent shows the owner with its questions (docs/coordination-api.md).
const (
	maxApprovalImageBytes = 4 << 20
	maxApprovalImageSide  = 4096
)

// checkApprovalPNG says what is wrong with a picture, or "" for a still PNG within the limits.
func checkApprovalPNG(data []byte) string {
	cfg, err := png.DecodeConfig(bytes.NewReader(data))
	if err != nil {
		return "image is not a valid PNG"
	}
	if cfg.Width < 1 || cfg.Height < 1 || cfg.Width > maxApprovalImageSide || cfg.Height > maxApprovalImageSide {
		return "image dimensions are too large"
	}
	if animatedPNG(data) {
		return "image must be a still PNG"
	}
	if _, err := png.Decode(bytes.NewReader(data)); err != nil {
		return "image is not a valid PNG"
	}
	return ""
}

// animatedPNG reports whether the PNG has an acTL chunk before its image data (an APNG).
func animatedPNG(data []byte) bool {
	for i := 8; i+8 <= len(data); {
		n := int(uint32(data[i])<<24 | uint32(data[i+1])<<16 | uint32(data[i+2])<<8 | uint32(data[i+3]))
		kind := string(data[i+4 : i+8])
		if kind == "acTL" {
			return true
		}
		if kind == "IDAT" || n < 0 || i+12+n > len(data) {
			return false
		}
		i += 12 + n
	}
	return false
}

// registerApprovalImageRoutes takes the pictures an agent's questions carry, and shows them to
// the owner in the Inbox (vap-dqju.9).
func (s *Server) registerApprovalImageRoutes(cv *coordV1State) {
	s.mux.HandleFunc("POST /api/v1/coordination/approvals/images", func(w http.ResponseWriter, r *http.Request) {
		sess, ok := cv.authSession(r)
		if !ok {
			writeError(w, r, http.StatusUnauthorized, "a valid bearer token is required", "", nil)
			return
		}
		data, err := io.ReadAll(io.LimitReader(r.Body, maxApprovalImageBytes+1))
		if err != nil {
			writeError(w, r, http.StatusBadRequest, "could not read the image", "", nil)
			return
		}
		if len(data) > maxApprovalImageBytes {
			writeError(w, r, http.StatusBadRequest, "image is larger than 4 MiB", "", nil)
			return
		}
		if why := checkApprovalPNG(data); why != "" {
			writeError(w, r, http.StatusBadRequest, why, "", nil)
			return
		}
		id, err := s.store.AddApprovalImage(r.Context(), sess.AgentID, data, r.URL.Query().Get("alt"), time.Now())
		if errors.Is(err, store.ErrApprovalRequest) {
			writeError(w, r, http.StatusBadRequest, err.Error(), "", nil)
			return
		}
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, "could not save the image: "+err.Error(), "", nil)
			return
		}
		writeJSON(w, http.StatusCreated, map[string]any{"id": id})
	})

	s.mux.Handle("GET /api/approvals/images/{id}", s.requireAuth(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, ok, err := s.store.ApprovalImagePNG(r.Context(), r.PathValue("id"))
		if err != nil {
			writeError(w, r, http.StatusInternalServerError, err.Error(), "", nil)
			return
		}
		if !ok {
			writeError(w, r, http.StatusNotFound, "image not found", "id", nil)
			return
		}
		w.Header().Set("Content-Type", "image/png")
		w.Header().Set("Cache-Control", "private, no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		_, _ = w.Write(data)
	})))
}
