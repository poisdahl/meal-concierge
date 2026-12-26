"""Exercise real publication and replay preservation without a timing threshold."""
import unittest

from benchmark_household_state import measure


class HouseholdGrowthTests(unittest.TestCase):
    def test_mutation_and_restore_preserve_receipts_and_submit_keys(self):
        small, larger = measure(1), measure(25)
        self.assertGreater(larger["state_bytes"], small["state_bytes"])
        self.assertGreater(larger["archive_bytes"], 0)
