"""Local checks for the encrypted Auth.js cookie; never authenticate or decrypt it."""

import base64
import binascii
import json
import re


def validate_session_token(value: str) -> str:
    """Return the cookie value or a secret-free, actionable validation error.

    This checks compact JWE structure, not signature, expiry, or account access.
    """
    value = value.strip()
    if not value:
        raise ValueError("Paste your session cookie.")
    if value.startswith(("http://", "https://")):
        raise ValueError("Paste the cookie value, not the website address.")
    if ";" in value or "session-token=" in value or value.lower().startswith("cookie:"):
        raise ValueError("Paste only the cookie value.")
    if "%" in value:
        raise ValueError("Copy the original cookie value from your browser.")
    if any(c.isspace() for c in value) or '"' in value or "'" in value:
        raise ValueError("Copy the cookie value again, without spaces or quotes.")
    parts = value.split(".")
    if len(parts) != 5 or any(not parts[i] for i in (0, 2, 3, 4)):
        raise ValueError("Cookie looks incomplete. Copy the full value again.")

    def decode(part: str) -> bytes:
        if not re.fullmatch(r"[A-Za-z0-9_-]*", part) or len(part) % 4 == 1:
            raise ValueError
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))

    try:
        header, key, iv, ciphertext, tag = (decode(p) for p in parts)
        metadata = json.loads(header)
        if not isinstance(metadata, dict) or metadata.get("alg") != "dir" or key:
            raise ValueError
        lengths = {"A256CBC-HS512": (16, 32), "A256GCM": (12, 16)}
        enc = metadata.get("enc")
        if not isinstance(enc, str) or enc not in lengths:
            raise ValueError
        if (len(iv), len(tag)) != lengths[enc] or not ciphertext:
            raise ValueError
        if enc == "A256CBC-HS512" and len(ciphertext) % 16:
            raise ValueError
    except (ValueError, TypeError, UnicodeError, binascii.Error):
        raise ValueError("Cookie format isn’t recognized. Copy the value again.") from None
    return value
