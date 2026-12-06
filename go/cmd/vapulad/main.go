package main

import (
	"fmt"
	"os"

	"vapula.dev/vapula/internal/config"
)

func main() {
	cfg, err := config.LoadFromOS()
	if err != nil {
		fmt.Fprintf(os.Stderr, "vapulad config error: %v\n", err)
		os.Exit(1)
	}
	fmt.Printf("vapulad configured (listen=%s)\n", cfg.ListenAddr)
}
