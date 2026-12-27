"""Connected state uses compact JSON without changing native checkpoint bytes."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import DEFAULT, patch

sys.path[:0] = [str(Path(__file__).resolve().parents[1]), str(Path(__file__).resolve().parent)]
import core
import install
import runtime_rollback
import service
from benchmark_household_state import seed


def encoded(state, *, compact=False):
    style = {"separators": (",", ":")} if compact else {"indent": 2}
    return (json.dumps(state, ensure_ascii=False, sort_keys=True, allow_nan=False, **style) + "\n").encode()


class HouseholdSerializationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.settings = {"household": "Synthetic kjøkken", "provider": "oda"}

    def test_only_connected_service_writes_are_compact(self):
        for provider in ("oda", "mathem", "meny", "none"):
            with self.subTest(provider=provider):
                config = {**self.settings, "provider": provider, "recipe_libraries": []}
                args = service.parser().parse_args([
                    "--config", str(self.root / "config.json"), "--state", str(self.root / provider),
                    "--tokens", str(self.root / "unused"),
                ])
                with patch.multiple(service, RetailMcpClient=DEFAULT, MenyClient=DEFAULT,
                                    OdaBrowser=DEFAULT, MathemBrowser=DEFAULT), \
                        patch.object(service, "Application", side_effect=lambda store, *a, **kw: store):
                    store = service.build_application(args, config)
                self.assertEqual(store.path.read_bytes(), encoded(store.read()))
                seed(store, 1)
                self.assertEqual(store.path.read_bytes(), encoded(store.read(), compact=provider != "none"))
                # Direct constructors are used by native clients, including before enrollment.
                native = core.StateStore(self.root / ("native-" + provider), config)
                seed(native, 1)
                self.assertEqual(native.path.read_bytes(), encoded(native.read()))

    def test_alternating_readers_preserve_exact_receipts_clocks_and_original_bytes(self):
        first = core.StateStore(self.root / "state", self.settings)
        seed(first, 3)
        before = first.path.read_bytes()
        with patch.object(core, "_atomic_json", side_effect=AssertionError("unexpected rewrite")):
            second = core.StateStore(first.directory, self.settings, compact_writes=True)
            with second.locked() as state:
                state["protected_results"] = dict(reversed(state["protected_results"].items()))
        self.assertEqual(first.path.read_bytes(), before)
        with second.locked() as state:
            state["pending_checkout"] = {"status": "uncertain", "confirmation_id": "pending"}
            state["recipe_usage"]["menu"] = {"status": "planned", "count": 1}
        saved = second.read()
        self.assertEqual(first.read(), saved)
        self.assertEqual(saved["version"], 15)
        self.assertEqual(first.path.read_bytes(), encoded(saved, compact=True))
        self.assertLess(first.path.stat().st_size, len(before))
        self.assertIn("menu", saved["history_retention"]["records"]["recipe_usage"])
        signature = runtime_rollback.state_fingerprint(first.directory)
        config = self.root / "config.json"
        install.write_json(config, self.settings)
        backup = self.root / "backup"
        install.backup({"paths": {"state": first.directory, "config": config}}, backup)
        restored = core.StateStore(backup / "state", self.settings)
        self.assertEqual(runtime_rollback.state_fingerprint(restored.directory), signature)
        recovered = restored.read()
        self.assertEqual(recovered, saved)
        result = service.Application._read_protected_result(recovered, "confirmation-1", "checkout")
        self.assertTrue(result["idempotent"])
        key = service.Application._protected_request(recovered, "checkout", "synthetic-1")
        self.assertEqual(key["result"]["order_id"], result["order_id"])
        # JSON types can compare equal in Python while representing different facts.
        with first.locked() as state:
            state["recipe_usage"]["menu"]["count"] = True
        self.assertIs(second.read()["recipe_usage"]["menu"]["count"], True)
        self.assertEqual(second.read()["pending_checkout"], saved["pending_checkout"])
        self.assertEqual(first.path.read_bytes(), encoded(first.read()))

    def test_migration_and_backup_stay_indented_then_first_mutation_compacts(self):
        directory = self.root / "state"
        directory.mkdir()
        original = {**core.initial_state(self.settings), "version": 14}
        (directory / "state.json").write_bytes(encoded(original))
        store = core.StateStore(directory, self.settings, compact_writes=True)
        self.assertEqual(store.path.read_bytes(), encoded(store.read()))
        seed(store, 1)
        self.assertEqual(store.path.read_bytes(), encoded(store.read(), compact=True))
        self.assertEqual((directory / "state-v14.backup.json").read_bytes(), encoded(original))

    def test_simultaneous_writers_keep_both_receipts_and_submit_keys(self):
        first = core.StateStore(self.root / "state", self.settings)
        second = core.StateStore(first.directory, self.settings, compact_writes=True)
        ready = Barrier(2, timeout=10)

        def record(store, token):
            ready.wait()
            with store.locked() as state:
                service.Application._bind_protected_request(state, "checkout", token, token)
                service.Application._store_protected_result(
                    state, token, "checkout", {"order_id": token, "confirmed": True})

        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(record, first, "first"), pool.submit(record, second, "second")]
            for task in tasks:
                task.result()
        state = first.read()
        self.assertEqual(set(state["protected_results"]), {"first", "second"})
        for token in ("first", "second"):
            self.assertEqual(state["protected_requests"]["checkout:" + token]["result"]["order_id"], token)

    def test_compact_write_respects_validation_and_durability_failures(self):
        store = core.StateStore(self.root / "state", self.settings, compact_writes=True)
        before = store.path.read_bytes()
        with self.assertRaises(core.HouseholdError):
            with store.locked() as state:
                state["invalid"] = float("inf")
        with patch.object(core, "_flush_drive_cache", side_effect=OSError("failed sync")):
            with self.assertRaisesRegex(OSError, "failed sync"):
                seed(store, 1)
        self.assertEqual(store.path.read_bytes(), before)
        with patch.object(core, "_flush_drive_cache", side_effect=[None, OSError("lost commit")]):
            with self.assertRaisesRegex(OSError, "lost commit"):
                seed(store, 1)
        after = core.StateStore(store.directory, self.settings).read()
        self.assertEqual(store.path.read_bytes(), encoded(after, compact=True))
        self.assertTrue(service.Application._read_protected_result(after, "confirmation-0", "checkout")["idempotent"])
        self.assertFalse(list(store.directory.glob(".*.tmp")))
