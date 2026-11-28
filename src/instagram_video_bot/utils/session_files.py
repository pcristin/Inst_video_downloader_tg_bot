"""Maintain the top-level session JSON files used by the bot."""

import argparse
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile


def maintain(action: str, sessions: Path) -> None:
    backup = sessions / "backup"
    if backup.is_symlink():
        raise ValueError("Expected a local backup directory")
    source = backup if action == "restore" else sessions
    destination = backup if action == "backup" else sessions
    if action == "restore" and not backup.exists():
        print("No session backup found")
        return

    count = 0
    for path in source.iterdir():
        if path.suffix != ".json" or path.name.startswith("."):
            continue
        if action == "clean":
            path.unlink()
        else:
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Expected a regular session file: {path.name}")
            destination.mkdir(mode=0o700, exist_ok=True)
            with NamedTemporaryFile(dir=destination, delete=False) as temp:
                staged = Path(temp.name)
            try:
                shutil.copyfile(path, staged)
                staged.replace(destination / path.name)
            finally:
                staged.unlink(missing_ok=True)
        count += 1
    print(f"Session {action} processed {count} file(s)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("backup", "restore", "clean"))
    maintain(parser.parse_args().action, Path("/app/sessions"))
