import base64
import json
import unittest

from soundbooth_backup.session import validate_session_token


def token_fixture(enc="A256CBC-HS512"):
    def encode(value):
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    iv, tag = (16, 32) if enc == "A256CBC-HS512" else (12, 16)
    return ".".join(
        encode(v)
        for v in (
            json.dumps({"alg": "dir", "enc": enc}).encode(),
            b"",
            b"i" * iv,
            b"c" * 4096,
            b"t" * tag,
        )
    )


class SessionTests(unittest.TestCase):
    def test_supported_encrypted_cookie_formats_and_trimmed_paste(self):
        for enc in ("A256CBC-HS512", "A256GCM"):
            token = token_fixture(enc)
            self.assertEqual(validate_session_token(" " + token + "\n"), token)

    def test_rejects_wrong_paste_and_truncation_without_echoing_secret(self):
        token = token_fixture()
        for value in (
            "",
            "https://soundbooth.app/player/library?cookie=secret",
            "Cookie: __Secure-authjs.session-token=" + token,
            "__Secure-authjs.session-token=" + token,
            token + "; other=secret",
            token.replace(".", "%2E"),
            '"' + token + '"',
            token[:100],
            token[:-1],
            token.replace("..", ".key."),
            token.replace("..", ". ."),
            "a.b.c",
            "e30..a.a.a",
        ):
            with self.subTest(length=len(value)), self.assertRaises(ValueError) as caught:
                validate_session_token(value)
            self.assertNotIn(token, str(caught.exception))
            self.assertNotIn("cookie=secret", str(caught.exception))
