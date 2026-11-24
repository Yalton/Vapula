# Vapula

Shared conventions (`base`, `web-service`, `orchestrator`), git authority, and the verify command are declared in `.fleet.json` and auto-loaded by the global `SessionStart` hook.

## Build & Test

```bash
cd controller && python3 -m pytest tests -q
```

## Notes

- Fleet orchestrator, compute offload (`bin/vapula`), controller (`controller/`), and runner (`runner/`) on `devhost`.
- See [README.md](README.md) and `docs/` for controller, runner, and compute-offload specifications.
