"""Materialize the exact previous public release without touching Run-009."""
import argparse
from pathlib import Path
import subprocess

BASE = "c6520b674988f0ce2be9b4490af35d0d5a004223"

def main():
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", nargs="?", type=Path, default=root.parent / (root.name + "-legacy"))
    target = parser.parse_args().destination.resolve()
    if target.exists() or target.is_relative_to(root):
        parser.error("Choose a new directory outside the Run-009 checkout")
    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True)
    git("cat-file", "-e", BASE + "^{commit}")
    git("worktree", "add", "--detach", str(target), BASE)
    print("Legacy release:", target)
    print("Follow README.md there; use its own environment, database and port.")

if __name__ == "__main__":
    main()
