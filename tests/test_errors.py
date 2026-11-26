"""User-facing failure text using synthetic values."""

import unittest

from pydantic import ValidationError

from soundbooth_backup.errors import StorageFailure, describe_error
from soundbooth_backup.models import AudioSettings


class ErrorTests(unittest.TestCase):
    def test_validation_failures_are_described_on_one_line(self):
        with self.assertRaises(ValidationError) as caught:
            AudioSettings(bitrate_kbps=999)
        message = describe_error(caught.exception)
        self.assertEqual(message, "Invalid bitrate_kbps: Input should be less than or equal to 512")

    def test_other_failures_keep_their_message(self):
        self.assertEqual(describe_error(StorageFailure("Disk full")), "Disk full")
