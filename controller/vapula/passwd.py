"""Set the owner's password: python3 -m vapula.passwd"""

from __future__ import annotations

import getpass
import json

from vapula import config


def main() -> None:
    path = config.default_path()
    if not path.exists():
        raise SystemExit(f"{path} does not exist yet; create it with: python3 -m vapula.bootstrap")
    data = json.loads(path.read_text())
    first = getpass.getpass("New Vapula password: ")
    if not first or first != getpass.getpass("Repeat: "):
        raise SystemExit("passwords empty or different; nothing changed")
    data["password_scrypt"] = config.hash_password(first)
    path.write_text(json.dumps(data, indent=2) + "\n")
    path.chmod(0o600)
    print(f"updated {path}")


if __name__ == "__main__":
    main()
