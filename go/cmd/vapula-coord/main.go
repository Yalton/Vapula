package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"

	"vapula.dev/vapula/internal/config"
	"vapula.dev/vapula/internal/coordclient"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapula-coord config error: %v\n", err)
		os.Exit(1)
	}
	baseURL := cfg.PublicURL
	if baseURL == "" {
		baseURL = "http://" + cfg.ListenAddr
	}
	var in coordclient.HookInput
	_ = json.NewDecoder(os.Stdin).Decode(&in)
	res := coordclient.HandleHook(context.Background(), coordclient.NewClient(baseURL, ""), in)
	_ = json.NewEncoder(os.Stdout).Encode(res)
}
