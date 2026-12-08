"""Regenerate backend/tests/fixtures/mail_crypto_vector.json (test vector for the mail crypto format v1).

Run from backend/:  .venv/bin/python scripts/make_mail_vector.py

The vector is committed so that Phase 12.2's WebCrypto code can be tested against exactly the
same bytes as the Python reference. The password and plaintexts here are throwaway test data.
"""

import base64
import json
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.mail import crypto  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "mail_crypto_vector.json"
PASSWORD = "correct horse battery staple"
META = json.dumps({"from": "alerts@bank.example", "subject": "Test vector", "snippet": "hello"}).encode()
RAW = b"From: alerts@bank.example\r\nSubject: Test vector\r\n\r\nhello\r\n"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def main() -> None:
    bundle = crypto.generate_user_key(PASSWORD, iterations=600_000)
    message_id = uuid.uuid4()
    vector = {
        "version": 1,
        "password": PASSWORD,
        "key_id": str(bundle.key_id),
        "salt": b64(bundle.salt),
        "iterations": bundle.iterations,
        "wrapped": b64(bundle.wrapped),
        "public_key": b64(bundle.public_key),
        "message_id": str(message_id),
        "meta_plaintext": b64(META),
        "meta_sealed": b64(crypto.seal(bundle.public_key, message_id, crypto.PART_META, META)),
        "raw_plaintext": b64(RAW),
        "raw_sealed": b64(crypto.seal(bundle.public_key, message_id, crypto.PART_RAW, RAW)),
    }
    OUT.write_text(json.dumps(vector, indent=2) + "\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
