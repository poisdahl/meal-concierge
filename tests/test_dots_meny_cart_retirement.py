"""Owner acceptance of an empty cart preserves the exact original add as historically unknown."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_dots_meny_library_cart_recovery as fixture
from clients import dots, dots_meny_cart_retirement as retirement, dots_meny_library as library, dots_session as native
from core import HouseholdError


class SingletonRetirementTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.NativeCartLibraryRecoveryTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.root = self.case.library.root
        self.shop = self.case.shop
        self.original = str(uuid4())
        def deadline(frame):
            if frame["operation"] == "manipulate_cart":
                return native.Input().line(0)
            return self.shop.host(frame)
        original_frame = native.prepare_cart_dispatch
        def legacy_frame(state, config, pending, frame):
            # The issuing release persisted only the immutable native dispatch identity and times.
            return original_frame(state, config, pending, {k: v for k, v in frame.items() if k != "click_not_before"})
        with patch.object(native, "prepare_cart_dispatch", side_effect=legacy_frame):
            ended = self.case.ensure(1, self.original, deadline)
        self.assertEqual(ended["error"], retirement.ORIGINAL_ERROR)
        self.case.library.call({"operation": "native_cart_policy", "action": "set", "enabled": False,
                                "browser_binding": self.shop.binding})
        for module in (retirement, native, library, fixture.native_fixture):
            self.enterContext(patch.object(module, "datetime", fixture.ExpiredPermitClock))
        self.operation = self.shop.state()["pending_cart_change"]["operation_id"]
        self.request = {"operation": "cart", "action": "accept_current", "operation_id": self.operation,
                        "original_request_id": self.original, "cart_digest": retirement.EMPTY,
                        **{key: True for key in retirement.OWNER_TERMS}}
        self.config = native.configuration(json.loads((self.root / "config.json").read_bytes()))

    def observe(self, frame):
        return self.shop.replacement_observation_host(frame, tab_id=self.shop.binding["tab_id"])

    def call(self, request=None, host=None):
        command = {"request_id": str(uuid4()), "request": self.request if request is None else request}
        return self.case.execute("library-call", {"command": command}, host or self.observe)

    def registered(self):
        return library.read_record(self.root, self.case.library.identity["library_file_id"],
                                   self.case.library.identity["registration"])

    def evidence(self, record=None):
        return retirement.original_singleton(self.root, self.config, self.shop.state(), record or self.registered(),
                                             self.original, self.operation)

    def test_explicit_acceptance_archives_only_original_operation_and_empty_observation(self):
        evidence = self.evidence()
        run = self.root / "calls" / self.original
        batch = self.root / "state" / "native-cart-dispatch" / evidence["batch_sha256"]
        files = (run / "intent.json", run / "result.json", batch / "frame.json")
        before = [p.read_bytes() for p in files]
        state = self.shop.state()
        count = len(self.case.frames)
        reply = self.call()
        self.assertTrue(reply["ok"], reply)
        result = reply["result"]
        self.assertEqual((result["historical_dispatch"], result["readback"]), ("unknown", "empty_unreserved_ordinary_cart"))
        self.assertFalse(result["writes_enabled"])
        frames = self.case.frames[count:]
        self.assertEqual([f["operation"] for f in frames], ["verify_observation_context", "get_cart"])
        self.assertTrue(all(f["effect"] == "read" and f["command_id"] == self.registered()["request_id"] for f in frames))
        current = self.shop.state()
        archived = retirement.archived_singleton(current, evidence)
        self.assertEqual(archived["observed_at"], result["observed_at"])
        receipt = current["cart_change_receipts"][self.operation]
        self.assertEqual(receipt["original_operation"], state.pop("pending_cart_change"))
        self.assertEqual(receipt["dispatch_outcome"], "unknown")
        restored = deepcopy(current)
        restored.pop("cart_change_receipts")
        state.pop("cart_change_receipts", None)
        self.assertEqual(restored, state)
        self.assertEqual([p.read_bytes() for p in files], before)
        self.assertFalse((batch / "ack.json").exists())
        known = self.call({"operation": "cart", "action": "reconcile_change", "operation_id": self.operation})
        self.assertEqual(known["result"]["historical_dispatch"], "unknown")

    def test_missing_owner_terms_or_fresh_account_and_cart_evidence_keeps_original_pending(self):
        pending = self.shop.state()["pending_cart_change"]
        for key in retirement.OWNER_TERMS:
            with self.subTest(key=key):
                self.assertFalse(self.call({**self.request, key: False})["ok"])
        self.shop.quantity = 1
        self.assertFalse(self.call()["ok"])
        self.shop.quantity = 0
        def wrong_account(frame):
            result = self.observe(frame)
            if frame["operation"] == "get_cart":
                result["result"]["verified_context"]["account_sha256"] = "f" * 64
            return result
        self.assertFalse(self.call(host=wrong_account)["ok"])
        def reserved(frame):
            result = self.observe(frame)
            if frame["operation"] == "get_cart":
                snapshot = result["result"]["observation"]["snapshot"]
                snapshot.update(delivery_count=1, delivery={"display": "Fredag kl. 09:00-12:00"})
            return result
        self.assertFalse(self.call(host=reserved)["ok"])
        self.assertEqual(self.shop.state()["pending_cart_change"], pending)
        self.assertNotIn(self.operation, self.shop.state().get("cart_change_receipts", {}))
        self.assertEqual(self.shop.writes, 0)

    def test_mismatched_private_bytes_conflicting_permit_and_existing_ack_prevent_retirement(self):
        record = self.registered()
        for changes in ({"spent": {"checkout_merchant_submission": {}}}, {"verified_order": {"order_id": "42"}},
                        {"permit": {"effect": "order_cancellation"}}, {"registration": "c" * 64}):
            with self.subTest(changes=changes), self.assertRaises(HouseholdError):
                self.evidence({**record, **changes})
        evidence = self.evidence()
        frame_dir = self.root / "state" / "native-cart-dispatch" / evidence["batch_sha256"]
        (frame_dir / "ack.json").write_bytes(b"{}")
        with self.assertRaises(HouseholdError):
            self.evidence(record)
        (frame_dir / "ack.json").unlink()
        file = self.root / "calls" / self.original / "result.json"
        original = json.loads(file.read_bytes())
        original["error"] = native.HOST_FAILURE
        file.write_bytes(dots.encoded(original))
        with self.assertRaisesRegex(HouseholdError, "private receipt"):
            self.evidence(record)

    def test_expiry_and_exact_singleton_are_required(self):
        record = self.registered()
        with patch.object(retirement, "datetime", datetime), self.assertRaisesRegex(HouseholdError, "expired"):
            self.evidence(record)
        data = self.shop.state()["pending_cart_change"]
        for changes in ({"cart_only": False}, {"before": data["expected"]}, {"dispatch_finished": True}, {"expected": {}}):
            with self.subTest(changes=changes), self.assertRaises(HouseholdError):
                retirement.singleton_product({**data, **changes}, self.operation)

    def test_repeat_of_restricted_acceptance_requires_another_bound_read_and_preserves_first_archive(self):
        evidence = self.evidence()
        self.assertTrue(self.call()["ok"])
        first = self.case.state.read_bytes()
        identifier = str(uuid4())
        record = {**self.registered(), "phase": "command", "request_id": identifier,
                  "program_transfer": {"cart_recovery": evidence}}
        reader = SimpleNamespace(journal=library.Journal(self.root, record),
                                 line=lambda deadline: self.observe(self.case.frames[-1]))
        stack, app = native.application(self.root, self.config, reader, identifier, time.monotonic() + 60)
        with stack:
            self.shop.quantity = 1
            with self.assertRaisesRegex(HouseholdError, "freshly verified empty"):
                retirement.accept(self.root, app, self.config, reader, self.request)
            self.shop.quantity = 0
            result = retirement.accept(self.root, app, self.config, reader, self.request)
        self.assertEqual(result["historical_dispatch"], "unknown")
        self.assertEqual(self.case.state.read_bytes(), first)
        self.assertEqual(self.shop.writes, 0)


if __name__ == "__main__":
    unittest.main()
