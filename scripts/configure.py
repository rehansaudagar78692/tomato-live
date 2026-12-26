"""Generate local settings without overwriting an existing .env."""

import argparse
import os
import secrets
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument(
    "--eval", action="store_true", help="Enable synthetic actors and the assessment webhook key."
)
args = p.parse_args()
pwd = secrets.token_hex(20)
values = {
    "POSTGRES_PASSWORD": pwd,
    "JWT_SECRET_KEY": secrets.token_hex(32),
    "PAYMENT_WEBHOOK_SECRET": "whsec_aiopen_r2_test" if args.eval else secrets.token_hex(32),
    "ENABLE_EVAL_ENDPOINTS": str(args.eval).lower(),
}
with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
    for line in Path(".env.example").read_text().splitlines():
        k = line.partition("=")[0]
        print(k + "=" + values[k] if k in values else line.replace("CHANGE_ME", pwd), file=f)
