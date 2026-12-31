"""Offline sandbox entrypoint.

The grading container mounts this repository read-only at ``/bot`` (and may
invoke ``main.py`` from a different working directory). ``main.py`` copies the
signed bind receipt ``PREDICTED.json`` byte-for-byte into the output directory
(``MAKEFUN_OUTPUT_DIR``, default ``/output``), creating it if missing.

The two environment variables are honored when set; otherwise ``MAKEFUN_BOT_DIR``
falls back to this file's own directory and ``MAKEFUN_OUTPUT_DIR`` to ``/output``.
"""

from __future__ import annotations

import os
import shutil
import sys


def main() -> int:
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR") or os.path.dirname(os.path.abspath(__file__))
    output_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"

    source = os.path.join(bot_dir, "PREDICTED.json")
    if not os.path.exists(source):
        print(f"main.py: PREDICTED.json not found at {source} "
              f"(set MAKEFUN_BOT_DIR to the repository directory)", file=sys.stderr)
        return 1
    if not os.path.isfile(source):
        print(f"main.py: {source} is not a regular file "
              f"(check MAKEFUN_BOT_DIR)", file=sys.stderr)
        return 1

    os.makedirs(output_dir, exist_ok=True)
    destination = os.path.join(output_dir, "PREDICTED.json")
    shutil.copyfile(source, destination)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
