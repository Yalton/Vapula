#!/usr/bin/env python3
"""The quick way to run hook.py for the tool and mail hooks: same arguments, same result.

Python compiles the file it is told to run on every start and caches only what
that file imports. Running this small file instead of hook.py saves compiling
hook.py each time, and most calls end in early_exit before it loads at all.
"""

import early_exit

early_exit.stop_if_idle(__name__)

import hook  # noqa: E402

if __name__ == "__main__":
    hook.main()
