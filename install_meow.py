"""Install the optional MeoW receiver for the signed-in Windows user."""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PACKAGE = Path(__file__).resolve().parent / "extras" / "meow-agent-reply"
FILES = ("SKILL.md", "scripts/meow_agent.py", "scripts/meow_account.py", "scripts/shared_receiver.py")


def install(home):
    skills = home / "skills"
    target = skills / PACKAGE.name
    skills.mkdir(parents=True, exist_ok=True)
    script = target / "scripts/shared_receiver.py"
    if target.exists():
        differences = [
            name
            for name in FILES
            if (target / name).exists()
            and (target / name).read_bytes().splitlines() != (PACKAGE / name).read_bytes().splitlines()
        ]
        if differences:
            if script.is_file() and (script.parent / "meow_agent.py").is_file():
                # An independently maintained receiver owns this directory.
                return script, False
            raise ValueError(
                f"Incomplete custom receiver at {target}. Back it up and move it aside before installing."
            )
    with TemporaryDirectory(dir=skills) as temp:
        staged = Path(temp) / PACKAGE.name
        for name in FILES:
            copy = staged / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(PACKAGE / name, copy)
        if not target.exists():
            try:
                staged.rename(target)
                return script, True
            except FileExistsError:
                pass
        # Repair a partial copy of this package. Never replace a user's existing file.
        for name in FILES:
            dest = target / name
            if not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    (staged / name).rename(dest)
                except FileExistsError:
                    pass
    return script, True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--configure", action="store_true", help="Prompt locally for nickname and API key"
    )
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("The shared receiver requires Windows.")
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        script, bundled = install(home)
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if not bundled:
        print(f"Existing custom receiver preserved: {script}")
        if args.configure:
            print("Use that receiver's own local account configuration.", file=sys.stderr)
            return 1
        return 0
    print(f"MeoW receiver installed: {script}", flush=True)
    if args.configure:
        return subprocess.call([sys.executable, str(script), "configure"])
    print("To enable phone replies, run python install_meow.py --configure in your own terminal.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
