package catalog

import (
	"fmt"
	"io"
	"net/http"
	"os"
	"strconv"

	"vapula.dev/vapula/internal/adapters"
)

// spoolAbove is the size limit above which a body is held in a temporary
// file rather than in memory while its size is checked.
var spoolAbove int64 = 4 << 20

// relay sends an upstream body of at most limit bytes, or 413 for a larger
// one. The whole body is read before anything is sent, so a body that turns
// out too large still gets a clean 413 instead of a cut-off 200.
func (h *Handler) relay(w http.ResponseWriter, body adapters.CatalogBody, limit int64, contentType string) error {
	defer body.Close()
	tooLarge := func() error {
		writeJSON(w, http.StatusRequestEntityTooLarge, map[string]string{"error": fmt.Sprintf("larger than %d bytes", limit)})
		return nil
	}
	if body.Length > limit {
		return tooLarge()
	}
	if limit <= spoolAbove {
		data, err := io.ReadAll(io.LimitReader(body, limit+1))
		if err != nil {
			return err
		}
		if int64(len(data)) > limit {
			return tooLarge()
		}
		writeBody(w, http.StatusOK, data, contentType)
		return nil
	}
	spool, err := os.CreateTemp(h.SpoolDir, "vapula-catalog-*")
	if err != nil {
		return err
	}
	defer func() {
		spool.Close()
		os.Remove(spool.Name())
	}()
	n, err := io.Copy(spool, io.LimitReader(body, limit+1))
	if err != nil {
		return err
	}
	if n > limit {
		return tooLarge()
	}
	if _, err := spool.Seek(0, io.SeekStart); err != nil {
		return err
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Length", strconv.FormatInt(n, 10))
	w.WriteHeader(http.StatusOK)
	_, _ = io.Copy(w, spool)
	return nil
}
