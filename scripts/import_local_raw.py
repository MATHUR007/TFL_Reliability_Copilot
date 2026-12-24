"""One-off: copy your locally collected data (data/raw) into the data-branch layout.

    uv run python scripts/import_local_raw.py --dry-run     # see what would be written
    uv run python scripts/import_local_raw.py               # write to ./data_branch (re-runnable)

It only READS data/raw; it never changes or deletes local files. Afterwards commit and push the
`data_branch` folder to the `data` branch (exact commands in docs/DEPLOY.md).
"""

import sys

from tfl_copilot.cloud.import_local import main

if __name__ == "__main__":
    sys.exit(main())
