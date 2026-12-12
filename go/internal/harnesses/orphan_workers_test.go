package harnesses

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// fakeDocker lists the containers in $FAKE_DOCKER/containers (name<TAB>the
// directory it mounts at /workspace), answers inspect from it, and records
// every rm in $FAKE_DOCKER/removed.
const fakeDocker = `#!/bin/sh
st="$FAKE_DOCKER"
case "$1" in
ps)
  prefix=$(echo "$*" | sed 's/.*name=^\([a-z-]*\).*/\1/')
  cut -f1 "$st/containers" | grep "^$prefix" ;;
inspect)
  name=$(eval echo \${$#})
  line=$(grep "^$name	" "$st/containers") || exit 1
  printf '%s\n' "$line" | cut -f2 ;;
rm)
  echo "$3" >> "$st/removed" ;;
esac
`

// vap-rv2y: a vapulad starting on a Docker host another vapulad uses removes
// only its own leftover workers, the ones mounting a job directory under its
// jobs directory, and spares the workers it reattaches.
func TestOrphanCleanupRemovesOnlyThisVapuladsWorkers(t *testing.T) {
	st := t.TempDir()
	bin := filepath.Join(t.TempDir(), "docker")
	if err := os.WriteFile(bin, []byte(fakeDocker), 0o755); err != nil {
		t.Fatal(err)
	}
	t.Setenv("FAKE_DOCKER", st)
	mine := "/srv/a/state/jobs"
	containers := strings.Join([]string{
		"fleet-worker-0000000000000001\t" + mine + "/d-1/repo",      // our leftover
		"fleet-worker-0000000000000002\t" + mine + "/d-2/repo",      // reattached
		"fleet-worker-0000000000000003\t/srv/b/state/jobs/d-3/repo", // another vapulad's live worker
		"fleet-worker-0000000000000004\t/srv/a/state/jobs-old/d-4/repo",
		"vapula-worker-x\t" + mine + "/d-5/repo",
		"fleet-worker-0000000000000006\t",
	}, "\n") + "\n"
	if err := os.WriteFile(filepath.Join(st, "containers"), []byte(containers), 0o600); err != nil {
		t.Fatal(err)
	}

	CleanupOrphanWorkers(bin, mine, "fleet-worker-0000000000000002")

	raw, _ := os.ReadFile(filepath.Join(st, "removed"))
	removed := strings.Fields(string(raw))
	slices.Sort(removed)
	if want := []string{"fleet-worker-0000000000000001", "vapula-worker-x"}; !slices.Equal(removed, want) {
		t.Fatalf("removed %v, want %v", removed, want)
	}

	if err := os.Remove(filepath.Join(st, "removed")); err != nil {
		t.Fatal(err)
	}
	CleanupOrphanWorkers(bin, "")
	if _, err := os.Stat(filepath.Join(st, "removed")); err == nil {
		t.Fatal("cleanup without a jobs directory removed containers")
	}
}
