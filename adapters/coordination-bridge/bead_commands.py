"""Read the bd commands out of a shell line."""

import re
import shlex
from pathlib import Path

BEAD_ID = re.compile(r"[A-Za-z][A-Za-z0-9_.-]*-[A-Za-z0-9_.]+")
# bd flags that take no value; any other flag without "=" consumes the next word.
BD_SWITCHES = {"--allow-empty-description", "--claim", "--ephemeral", "--force", "-f", "-h", "--help",
               "--history", "--no-history", "--persistent", "--stdin", "--global", "--ignore-schema-skew",
               "--json", "--no-color", "-q", "--quiet", "--readonly", "--sandbox", "-v", "--verbose",
               "--claim-next", "--continue", "--no-auto", "--suggest-next"}


def bd_commands(command):
    """Yield (subcommand, bead ids, flags) for each plain bd invocation in a shell line."""
    # A newline separates commands like ";" (inside quotes it only edits a value).
    lexer = shlex.shlex(command.replace("\\\n", " ").replace("\n", ";"), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return
    segment = []
    for word in words + [";"]:
        if word and set(word) <= set(";&|()"):
            while segment and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", segment[0]):
                segment.pop(0)
            if segment[:1] and Path(segment[0]).name == "bd":
                args, positional, flags, skip = segment[1:], [], set(), False
                for arg in args:
                    if skip:
                        skip = False
                    elif arg.startswith("-"):
                        flags.add(arg.split("=", 1)[0])
                        skip = "=" not in arg and arg not in BD_SWITCHES
                    else:
                        positional.append(arg)
                if positional:
                    ids = [a for a in positional[1:] if BEAD_ID.fullmatch(a) and len(a) <= 128]
                    yield positional[0], ids, flags
            segment = []
        else:
            segment.append(word)
