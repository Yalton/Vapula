package server

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"golang.org/x/crypto/scrypt"
	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/hostconfig"
	"vapula.dev/vapula/internal/runner"
	"vapula.dev/vapula/internal/store"
)

func TestScryptAuthAndComputePoolV2Ticket(t *testing.T) {
	salt := []byte("0123456789abcdef")
	dk, err := scrypt.Key([]byte("s3cr3t-pass"), salt, 16384, 8, 1, 32)
	if err != nil {
		t.Fatal(err)
	}
	stored := hex.EncodeToString(salt) + ":" + hex.EncodeToString(dk)
	if !CheckScryptPassword(stored, "s3cr3t-pass") {
		t.Fatalf("expected valid scrypt password to pass")
	}
	if CheckScryptPassword(stored, "wrong-pass") {
		t.Fatalf("expected wrong scrypt password to fail")
	}

	runnerTok := "runner-secret-tok"
	rSum := sha256.Sum256([]byte(runnerTok))
	clientTok := "client-secret-tok"
	cSum := sha256.Sum256([]byte(clientTok))

	st, err := store.Open(t.TempDir() + "/vapula.db")
	if err != nil {
		t.Fatal(err)
	}
	defer st.Close()

	cfg := config.Config{StateDir: t.TempDir()}
	srv := New(cfg, st, func(s *Server) {
		s.vapulaCfg = hostconfig.VapulaConfig{
			PasswordScrypt: stored,
			APIClients:     []hostconfig.VapulaAPIClient{{Name: "cli", TokenSHA256: hex.EncodeToString(cSum[:]), MayRunCompute: true}},
			Compute: hostconfig.VapulaComputeConfig{
				Enabled: true,
				Runners: []hostconfig.VapulaComputeRunner{{
					Name:         "pool-1",
					TokenSHA256:  hex.EncodeToString(rSum[:]),
					TicketSecret: "0123456789abcdef0123456789abcdef",
				}},
			},
		}
		s.auth.SetPasswordScrypt(stored)
		s.auth.AddBearerHash(hex.EncodeToString(cSum[:]), "cli")
	})

	// 1. Register compute runner
	regReq := httptest.NewRequest(http.MethodPost, "/api/v1/compute/hosts/register",
		bytes.NewBufferString(`{"data_url":"http://pool-1:8788","cores":8,"memory_mb":16384}`))
	regReq.Header.Set("Authorization", "Bearer "+runnerTok)
	regW := httptest.NewRecorder()
	srv.Handler().ServeHTTP(regW, regReq)
	if regW.Code != http.StatusOK {
		t.Fatalf("register status = %d body=%s", regW.Code, regW.Body.String())
	}

	// 2. Lease a compute run with API client bearer token -> returns valid v2 ticket
	runBody := `{"command":["pytest","-q"],"tree":"abc123"}`
	runReq := httptest.NewRequest(http.MethodPost, "/api/v1/compute/runs", bytes.NewBufferString(runBody))
	runReq.Header.Set("Authorization", "Bearer "+clientTok)
	runW := httptest.NewRecorder()
	srv.Handler().ServeHTTP(runW, runReq)
	if runW.Code != http.StatusCreated {
		t.Fatalf("runs status = %d body=%s", runW.Code, runW.Body.String())
	}
	var reply struct {
		RunID  string `json:"run_id"`
		Host   string `json:"host"`
		Ticket string `json:"ticket"`
	}
	if err := json.Unmarshal(runW.Body.Bytes(), &reply); err != nil {
		t.Fatal(err)
	}
	if reply.Host != "pool-1" || reply.Ticket == "" {
		t.Fatalf("unexpected compute run reply: %+v", reply)
	}
	if _, err := runner.VerifyTicket("0123456789abcdef0123456789abcdef", reply.RunID, reply.Ticket, time.Now().Unix(), runner.MaxLifetime); err != nil {
		t.Fatalf("VerifyTicket failed: %v", err)
	}
}
