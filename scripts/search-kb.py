#!/usr/bin/env python3
"""Search reviewed local Markdown in this chamber only. Output stays private."""
import argparse
import os
from pathlib import Path
import stat


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", help="literal phrase")
    parser.add_argument("--limit", type=int, default=10, choices=range(1, 51), metavar="1..50")
    args = parser.parse_args()
    query = args.text.strip().casefold()
    if not query:
        parser.error("a non-empty phrase is required")
    root = Path(__file__).resolve().parents[1] / "knowledge"
    if not root.is_dir() or root.is_symlink():
        parser.error("create a local knowledge directory with reviewed Markdown")
    count = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith(".") or not name.endswith(".md"):
                continue
            path = Path(directory) / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
                continue
            with path.open(encoding="utf-8", errors="replace") as fh:
                for number, line in enumerate(fh, 1):
                    if query in line.casefold():
                        print(f"{path.relative_to(root)}:{number}: {' '.join(line.split())[:240]}")
                        count += 1
                        if count == args.limit:
                            return


if __name__ == "__main__":
    main()
