package harnesses

import (
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// slowRemoveDocker keeps each container as a file in $FAKE_DOCKER. Like the
// daemon under load, removing one takes $FAKE_RM_SECONDS: the removal goes on
// in the background even when the docker client is killed, and until it is
// done the name is still taken, so a run under it fails with a conflict.
const slowRemoveDocker = `#!/bin/sh
st="$FAKE_DOCKER"
name=
prev=
for a in "$@"; do [ "$prev" = --name ] && name=$a; prev=$a; done
case "$1" in
inspect)
  eval last=\${$#}
  [ -e "$st/$last" ] || { echo "Error: No such object: $last" >&2; exit 1; }
  echo true ;;
rm)
  [ -e "$st/$3" ] || exit 0
  ( sleep "$FAKE_RM_SECONDS"; rm -f "$st/$3" ) &
  wait ;;
run)
  if [ -e "$st/$name" ]; then
    echo "docker: Error response from daemon: Conflict. The container name \"/$name\" is already in use" >&2
    exit 125
  fi
  : > "$st/$name"; echo started >> "$st/runs" ;;
esac
`

func slowDocker(t *testing.T, rmSeconds string) (bin, st string) {
	t.Helper()
	st = t.TempDir()
	bin = filepath.Join(t.TempDir(), "docker")
	if err := os.WriteFile(bin, []byte(slowRemoveDocker), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER", st)
	t.Setenv("FAKE_RM_SECONDS", rmSeconds)
	return bin, st
}

// vap-4xtt: a retry starts its worker under the name of the container its
// first attempt left. When removing that container takes longer than the
// docker client is given, the start waits for the name to come free instead
// of failing with "the container name is already in use".
func TestAWorkerStartsAfterASlowRemovalOfTheLeftoverContainer(t *testing.T) {
	bin, st := slowDocker(t, "1")
	defer func(d time.Duration) { removeClientTimeout = d }(removeClientTimeout)
	removeClientTimeout = 200 * time.Millisecond
	name := WorkerName("bead:yalt/orchestrator:orchestrator-ago")
	if err := os.WriteFile(filepath.Join(st, name), nil, 0o600); err != nil { // left by attempt 1
		t.Fatal(err)
	}
	spec := RunSpec{WorkerName: name, WorkspaceDir: t.TempDir()}
	if err := StartWorkerContainer(context.Background(), bin, spec); err != nil {
		t.Fatalf("start after a leftover container: %v", err)
	}
	if raw, _ := os.ReadFile(filepath.Join(st, "runs")); strings.Count(string(raw), "started") != 1 {
		t.Fatalf("runs = %q", raw)
	}
}

// A leftover container that never goes away fails the start with an error
// that names it, not a docker conflict.
func TestAWorkerStartSaysWhichLeftoverContainerWouldNotGo(t *testing.T) {
	bin, st := slowDocker(t, "30")
	defer func(c, w time.Duration) { removeClientTimeout, removeWait = c, w }(removeClientTimeout, removeWait)
	removeClientTimeout, removeWait = 100*time.Millisecond, 500*time.Millisecond
	name := WorkerName("bead:x:y")
	if err := os.WriteFile(filepath.Join(st, name), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	err := StartWorkerContainer(context.Background(), bin, RunSpec{WorkerName: name, WorkspaceDir: t.TempDir()})
	if err == nil || !strings.Contains(err.Error(), "leftover container "+name) {
		t.Fatalf("err = %v", err)
	}
}
