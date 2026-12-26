import argparse
import hmac
import json
import os
import time
import uuid

import httpx
from dotenv import load_dotenv

load_dotenv()


def signed(order_id, amount, event_id=None, timestamp=None):
    raw = json.dumps(
        {
            "id": event_id or "evt_" + uuid.uuid4().hex,
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": amount},
        },
        separators=(",", ":"),
    ).encode()
    t = str(timestamp if timestamp is not None else int(time.time()))
    sig = hmac.digest(
        os.environ["PAYMENT_WEBHOOK_SECRET"].encode(), t.encode() + b"." + raw, "sha256"
    ).hex()
    return {
        "content": raw,
        "headers": {"X-Signature": f"t={t},v1={sig}", "Content-Type": "application/json"},
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("order_id")
    p.add_argument("amount", type=int)
    p.add_argument("--url", default="http://localhost:8000")
    args = p.parse_args()
    r = httpx.post(
        trust_env=False,
        url=args.url + "/api/payments/webhook",
        **signed(args.order_id, args.amount),
    )
    print(r.status_code, r.text)
    r.raise_for_status()
