package scheduler

import (
	"os"
	"path/filepath"
	"testing"
)

func TestStagedBinaryWatcherDetectsReleaseSwap(t *testing.T) {
	root := t.TempDir()
	rel1 := filepath.Join(root, "releases", "aaa111", "bin")
	rel2 := filepath.Join(root, "releases", "bbb222", "bin")
	if err := os.MkdirAll(rel1, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.MkdirAll(rel2, 0o755); err != nil {
		t.Fatal(err)
	}
	bin1 := filepath.Join(rel1, "vapulad")
	bin2 := filepath.Join(rel2, "vapulad")
	_ = os.WriteFile(bin1, []byte("v1"), 0o755)
	_ = os.WriteFile(bin2, []byte("v2"), 0o755)

	curLink := filepath.Join(root, "current")
	if err := os.Symlink(filepath.Join(root, "releases", "aaa111"), curLink); err != nil {
		t.Fatal(err)
	}

	w := NewStagedBinaryWatcher(filepath.Join(curLink, "bin", "vapulad"))
	if w.HasNewerBinary() {
		t.Fatalf("expected HasNewerBinary=false before swap")
	}

	// Atomically swap current -> releases/bbb222.
	nextLink := filepath.Join(root, "current.next")
	if err := os.Symlink(filepath.Join(root, "releases", "bbb222"), nextLink); err != nil {
		t.Fatal(err)
	}
	if err := os.Rename(nextLink, curLink); err != nil {
		t.Fatal(err)
	}

	if !w.HasNewerBinary() {
		t.Fatalf("expected HasNewerBinary=true after atomic symlink swap")
	}
}

func TestStagedBinaryWatcherIgnoresNonReleasePath(t *testing.T) {
	w := NewStagedBinaryWatcher("/tmp/vapulad")
	if w.HasNewerBinary() {
		t.Fatalf("expected false for non-release binary path")
	}
}
