"""Guard against personal/homelab hostnames, models, paths, and project names leaking into the public repo."""

from __future__ import annotations

import os
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

# Keep the forbidden tokens split so this test file itself stays clean in grep searches.
FORBIDDEN_SUBSTRINGS = (
    "orn" + "ith",
    "nemo" + "tron",
    "dev" + "host",
    "llm" + "host",
    "ml" + "box",
    "media" + "host",
    "bee" + "lze",
    "anc" + "illa",
    "sun" + "dering",
    "her" + "mes",
    "home" + "lab",
    "bill" + "bert",
    "/data/" + "fast",
    "/home/" + "yalt",
    "MassTranscribe" + "Gradio",
)

FORBIDDEN_WORDS = (
    "ya" + "lt",
)

PATTERN = re.compile(
    "(" + "|".join(re.escape(s) for s in FORBIDDEN_SUBSTRINGS) + ")|\\b("
    + "|".join(re.escape(w) for w in FORBIDDEN_WORDS) + ")\\b",
    re.IGNORECASE,
)

SKIP_PREFIXES = (
    ".beads/",
    ".git/",
    "controller/vapula-ui/src/openhands/",
    "controller/vapula-ui/node_modules/",
    "controller/vapula-ui/dist/",
)

SKIP_FILES = frozenset({
    "controller/tests/test_public_hygiene.py",
    "controller/tests/test_install_config.py",
})

SKIP_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".pdf", ".pyc", ".db", ".sqlite",
})


def _tracked_files() -> list[Path]:
    try:
        out = subprocess.check_output(["git", "ls-files"], cwd=REPO_ROOT, text=True, stderr=subprocess.DEVNULL)
        return [REPO_ROOT / line for line in out.splitlines() if line]
    except (OSError, subprocess.CalledProcessError):
        found = []
        for root, dirs, names in os.walk(REPO_ROOT):
            rel_root = Path(root).relative_to(REPO_ROOT).as_posix()
            dirs[:] = [d for d in dirs if not any((f"{rel_root}/{d}/" if rel_root != "." else f"{d}/").startswith(p)
                                                  for p in SKIP_PREFIXES) and d not in (".git", "__pycache__", "node_modules")]
            for name in names:
                found.append(Path(root) / name)
        return found


class PublicHygieneTests(unittest.TestCase):
    def test_no_personal_or_homelab_identifiers_in_repository(self):
        offenders = []
        for path in _tracked_files():
            if not path.is_file():
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in SKIP_FILES or any(rel.startswith(p) for p in SKIP_PREFIXES) or path.suffix.lower() in SKIP_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), 1):
                if "github.com/Yalton/Eyesol8" in line:
                    continue
                match = PATTERN.search(line)
                if match:
                    offenders.append(f"{rel}:{lineno}: matched {match.group(0)!r} -> {line.strip()[:100]}")
                    if len(offenders) >= 30:
                        break
            if len(offenders) >= 30:
                break
        self.assertEqual(offenders, [], "Personal/homelab identifiers found:\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
