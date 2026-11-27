"""The default work order matches grouped display order without changing the catalog."""

import unittest

from soundbooth_backup.library_order import ordered_library
from soundbooth_backup.models import LibraryEntry


class LibraryOrderTests(unittest.TestCase):
    def test_casefold_ties_keep_groups_contiguous_and_episode_ties_stable(self):
        entries = (
            LibraryEntry(id="upper_two", title="Two", series="Alpha", ordinal="2"),
            LibraryEntry(id="lower_one", title="One", series="alpha", ordinal="1"),
            LibraryEntry(id="upper_one", title="First", series="Alpha", ordinal="1"),
            LibraryEntry(id="upper_tie", title="Second", series="Alpha", ordinal="1"),
        )
        result = ordered_library(entries)
        self.assertEqual([entry.id for entry in result], ["lower_one", "upper_one", "upper_tie", "upper_two"])
        self.assertEqual(entries[0].id, "upper_two")
        self.assertEqual(ordered_library(result), result)
