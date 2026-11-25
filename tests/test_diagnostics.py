from contextlib import redirect_stderr
import io
import unittest

from soundbooth_backup.diagnostics import unexpected_failure


class DiagnosticsTests(unittest.TestCase):
    def test_unexpected_error_keeps_stack_locations_without_secret_payload_or_locals(self):
        secret = "private-session-cookie-and-signed-url"
        output = io.StringIO()
        try:
            raise RuntimeError(secret)
        except RuntimeError as error:
            with redirect_stderr(output):
                message = unexpected_failure(error, "test operation")
        diagnostic = output.getvalue()
        self.assertIn("RuntimeError", diagnostic)
        self.assertIn("test_diagnostics.py:", diagnostic)
        self.assertIn("test_unexpected_error", diagnostic)
        self.assertNotIn(secret, diagnostic + message)
        self.assertNotIn("raise RuntimeError", diagnostic)
