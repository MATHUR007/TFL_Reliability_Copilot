"""One-off: copy your locally collected raw data (data/raw) to the Cloudflare R2 bucket.

    uv run python scripts/upload_local_raw_to_r2.py --dry-run     # see what would happen
    uv run python scripts/upload_local_raw_to_r2.py               # do it (safe to re-run)

It only READS data/raw; it never changes or deletes local files, and it never overwrites objects
already in the bucket. Needs R2_ACCOUNT_ID, R2_BUCKET, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY
in your .env (use the WRITE token). See docs/DEPLOY.md.
"""

import sys

from tfl_copilot.cloud.upload import main

if __name__ == "__main__":
    sys.exit(main())
