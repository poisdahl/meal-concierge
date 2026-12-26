"""Offline checks at the shared state limit and the native upgrade boundary."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
from clients import dots_meny_library, dots_meny_upgrade, dots_session
from core import StateStore, require_managed_recovery_reader
import dots_mathem
import duet_checkpoints
import hosted_oda_menu
import on_demand
import test_dots_meny_upgrade
import test_duet


class HouseholdCompatibilityTests(unittest.TestCase):
    def test_idle_native_meny_upgrade_preserves_v15_and_rejects_managed_v16(self):
        init = dots_session.init

        def managed_init(root, config, *args, **kwargs):
            result = init(root, config, *args, **kwargs)
            # Stamp before enrollment so the checkpoint and local bytes agree.
            store = StateStore(root / "state", {"provider": "meny", "household": config["household"]})
            with store.locked() as state:
                require_managed_recovery_reader(state)
            return result

        for version, initializer in ((15, init), (16, managed_init)):
            with self.subTest(version=version):
                transfer = test_dots_meny_upgrade.NativeProgramTransferTests()
                try:
                    with patch.object(dots_session, "init", initializer):
                        transfer.setUp()
                    path = transfer.case.root / "state/state.json"
                    before = path.read_bytes()
                    self.assertEqual(json.loads(before)["version"], version)
                    if version == 15:
                        self.assertFalse(transfer.transfer()["dispatch"])
                    else:
                        prior = transfer.case.winner, transfer.pin_path.read_bytes()
                        with self.assertRaisesRegex(ValueError, "original idle MENY household"):
                            transfer.transfer()
                        self.assertEqual((transfer.case.winner, transfer.pin_path.read_bytes()), prior)
                    self.assertEqual(path.read_bytes(), before)
                finally:
                    transfer.doCleanups()

    def test_shared_household_limit_includes_exact_size_only(self):
        limit = on_demand.MAX_HOUSEHOLD_STATE
        self.assertEqual(limit, 64 * 1024 * 1024)
        for host_limit in (duet_checkpoints.MAX_STATE, dots_mathem.MAX_STATE, hosted_oda_menu.MAX_HOUSEHOLD_STATE,
                           dots_meny_library.MAX_HOUSEHOLD_STATE, dots_meny_upgrade.MAX_HOUSEHOLD_STATE):
            self.assertEqual(host_limit, limit)
        # The same readers run on a smaller fixture in CI.
        with patch.object(duet_checkpoints, "MAX_STATE", 64 * 1024), \
                patch.object(hosted_oda_menu, "MAX_HOUSEHOLD_STATE", 64 * 1024):
            self.assert_host_limit()

    def assert_host_limit(self):
        fixture = test_duet.Checkpoints()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        path = fixture.backup / "state/state.json"
        limit = duet_checkpoints.MAX_STATE
        # Whitespace keeps the exact-sized and oversized documents valid JSON.
        with path.open("ab") as stream:
            remaining = limit - stream.tell()
            self.assertGreater(remaining, 0)
            while remaining:
                chunk = min(remaining, 1024 * 1024)
                stream.write(b" " * chunk)
                remaining -= chunk
        self.assertEqual(path.stat().st_size, limit)
        duet_checkpoints.validate_backup(fixture.backup)
        read = hosted_oda_menu.read_private_json
        self.assertEqual(read(path, hosted_oda_menu.MAX_HOUSEHOLD_STATE)["household"], fixture.config["household"])
        with path.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(path.stat().st_size, limit + 1)
        with self.assertRaises(duet_checkpoints.CheckpointError):
            duet_checkpoints.validate_backup(fixture.backup)
        with self.assertRaisesRegex(ValueError, "bounded"):
            read(path, hosted_oda_menu.MAX_HOUSEHOLD_STATE)
