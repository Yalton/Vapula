"""Copy OpenHands' event renderers and their import closure at a pinned commit.

Usage: python3 scripts/harvest.py /path/to/OpenHands-checkout
The checkout must be at PINNED. Files go to src/openhands/<same path under src/>.
Run `node scripts/make-i18n-translations.cjs` in the checkout first (generates i18n/declaration.ts).
Imports listed in SHIMMED are not followed; vite.config.ts aliases them to src/shims/.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PINNED = "a8c8fb377761fc7c562f19db1d9da75bba413cb9"
ENTRIES = [
    "src/components/conversation-events/chat/event-message.tsx",
    "src/components/conversation-events/chat/group-events.ts",
    "src/components/conversation-events/chat/event-message-components/index.ts",
    "src/components/conversation-events/chat/event-content-helpers/should-render-event.ts",
    "src/components/conversation-events/chat/event-content-helpers/get-event-content.tsx",
    "src/components/conversation-events/chat/index.ts",
]
SHIMMED = {
    "#/stores/conversation-store", "#/stores/model-store", "#/hooks/use-conversation-id",
    "#/i18n", "#/utils/custom-toast-handlers",
    "#/components/shared/buttons/conversation-confirmation-buttons",
    "#/components/features/chat/model-messages",
    # Added after the closure first exceeded LIMIT: each pulled in the API client,
    # websocket context, query hooks and settings stores of the full app.
    "#/hooks/query/use-config", "#/hooks/query/use-settings", "#/hooks/use-agent-state",
    "#/context/navigation-context", "#/contexts/active-backend-context",
    "#/hooks/mutation/use-fork-conversation",
    "#/api/conversation-service/conversation-service.api",
    "#/hooks/query/use-workspace-files", "#/services/canvas-ui",
    # Imported only for a type (WebSocketConnectionState, SlashCommandItem) or three
    # goal-control calls; following them reaches the websocket context and cloud API.
    "#/contexts/conversation-websocket-context", "#/hooks/chat/use-slash-command",
    "#/hooks/mutation/conversation-mutation-utils",
}
IMPORT = re.compile(r"""(?:import|export)[^'"]*?from\s+['"]([^'"]+)['"]|import\(['"]([^'"]+)['"]\)""")
EXTS = ["", ".ts", ".tsx", ".d.ts", "/index.ts", "/index.tsx"]
LIMIT = 250


def resolve(root, current, spec):
    if spec.startswith("#/"):
        base = root / "src" / spec[2:]
    elif spec.startswith("."):
        base = (current.parent / spec)
    else:
        return None  # npm package
    spec_path = spec.split("?")[0]
    base = Path(str(base).split("?")[0])
    for ext in EXTS:
        candidate = Path(str(base) + ext)
        if candidate.is_file():
            return candidate.resolve()  # normalise ../ so the seen-set dedupes
    raise SystemExit(f"cannot resolve {spec_path} from {current}")


def main():
    root = Path(sys.argv[1]).resolve()
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True,
                          text=True, check=True).stdout.strip()
    if head != PINNED:
        raise SystemExit(f"checkout is at {head}, expected {PINNED}")
    out = Path(__file__).resolve().parent.parent / "src/openhands"
    seen, queue = set(), [root / e for e in ENTRIES]
    while queue:
        path = queue.pop()
        if path in seen:
            continue
        seen.add(path)
        if len(seen) > LIMIT:
            raise SystemExit(f"closure exceeds {LIMIT} files; add the offending import to SHIMMED")
        if not path.name.endswith((".ts", ".tsx")):
            continue  # svg, json: copied, not parsed
        for match in IMPORT.finditer(path.read_text()):
            spec = match.group(1) or match.group(2)
            if spec.split("?")[0] in SHIMMED:
                continue
            found = resolve(root, path, spec)
            if found is not None:
                queue.append(found)
    for path in sorted(seen):
        if ".test." in path.name:
            continue
        target = out / path.relative_to(root / "src")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
    # i18n/translation.json is imported only by the #/i18n shim; declaration.ts is
    # generated upstream (`node scripts/make-i18n-translations.cjs` in the checkout).
    translation = out / "i18n/translation.json"
    translation.parent.mkdir(parents=True, exist_ok=True)
    translation.write_bytes((root / "src/i18n/translation.json").read_bytes())
    print(f"copied {len(seen)} files into {out}")


if __name__ == "__main__":
    main()
