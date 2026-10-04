"""Turn a capture.py output directory into a committable fixture.

usage: trim.py <capture-dir> <fixture-dir> [--keep-deltas]

Keeps the events the translator reads, unwraps capture.py's {"t", "event"}
lines, and cuts strings over 1500 chars. message.part.delta events are kept
only with --keep-deltas (they are most of a capture).
"""
import json, shutil, sys
from pathlib import Path

LIMIT = 1500
KEEP = {"message.updated", "message.part.updated", "session.status", "session.idle", "session.error",
        "session.compacted", "session.created"}


def cut(value):
    if isinstance(value, str) and len(value) > LIMIT:
        return value[:LIMIT] + f"...[trimmed {len(value) - LIMIT} chars]"
    if isinstance(value, dict):
        return {key: cut(item) for key, item in value.items()}
    if isinstance(value, list):
        return [cut(item) for item in value]
    return value


def main():
    source, target = Path(sys.argv[1]), Path(sys.argv[2])
    keep = KEEP | ({"message.part.delta"} if "--keep-deltas" in sys.argv[3:] else set())
    target.mkdir(parents=True, exist_ok=True)
    with open(source / "sse.jsonl") as lines, open(target / "sse.jsonl", "w") as out:
        for line in lines:
            event = json.loads(line)["event"]
            if event.get("type") in keep:
                out.write(json.dumps(cut(event)) + "\n")
    for path in source.glob("*.json"):
        if path.name == "meta.json":
            shutil.copy(path, target / path.name)
        else:
            (target / path.name).write_text(json.dumps(cut(json.loads(path.read_text())), indent=1))


if __name__ == "__main__":
    main()
