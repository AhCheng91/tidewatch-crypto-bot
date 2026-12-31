"""Sandbox entrypoint: hand in the signed bind receipt.

The make.fun grader runs this file offline in a network-isolated container.
It only copies the signed bind-by-receipt file PREDICTED.json from the
repository mount directory to the output directory, byte for byte; the live
trading engine is bot.py, which runs on the entrant's own infrastructure.
"""

from __future__ import annotations

import os
import shutil
import sys


def main() -> int:
    src_dir = os.environ.get("MAKEFUN_BOT_DIR") or os.path.dirname(os.path.abspath(__file__))
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    src = os.path.join(src_dir, "PREDICTED.json")
    if not os.path.isfile(src):
        print(f"error: PREDICTED.json not found at {src} "
              f"(set MAKEFUN_BOT_DIR to the directory containing it)", file=sys.stderr)
        return 1
    os.makedirs(out_dir, exist_ok=True)
    dst = os.path.join(out_dir, "PREDICTED.json")
    shutil.copyfile(src, dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
