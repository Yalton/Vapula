# Vapula

Shared conventions (`base`, `web-service`, `orchestrator`), git authority, and the verify command are declared in `.fleet.json` and auto-loaded by the global `SessionStart` hook.

## Build & Test

```bash
# Go core (the verify command in .fleet.json); run the full suite on the pool:
bin/vapula run --wait 1800 --profile go -- sh -c 'cd go && go test -race ./...'
# Python parts CI also runs:
(cd runner && python3 -m pytest tests -q)
python3 -m pytest bin/tests -q
```

## Notes

- Fleet orchestrator, compute offload (`bin/vapula`), controller (`controller/`), and runner (`runner/`).
- See [README.md](README.md) and `docs/` for controller, runner, and compute-offload specifications.

<!-- arc:begin -->
## Architecture (arc)

The architecture registry is `.arch/registry.yaml`; `ARCHITECTURE.md` has the rendered view.

- Before feature work, run `arc brief <paths>` (or `arc brief` for everything) and follow the owning concept's rules.
- Extend the concept that owns the code; do not build a parallel version of something that exists.
- Before adding a new file, package or concept, run `arc find <what you need>` and extend what exists.
- New concepts, tables, env vars and flags need a registry entry with a reason in the same change.
- Replacing something means deleting the old code in the same change, or adding a `removals` entry.
- Before creating files in a new directory, run `arc place <path>`; unowned files fail `arc gate`.
- After editing the registry, run `arc render` and `arc validate`.
<!-- arc:end -->
