"""Reopen an idle Mathem shopping tab through the actual retained and Library commands."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from pathlib import Path
from unittest.mock import patch
import unittest

from clients import dots_session
import test_dots_mathem as retained
import test_dots_mathem_library as library


STATUS = {"operation": "mathem_browser", "action": "status"}


def replacement(previous, tab):
    return {"operation": "mathem_browser", "action": "replace_tab", "previous_tab_id": previous, "tab_id": tab}


class MathemRebindTests(unittest.TestCase):
    def household(self, fixture_type):
        fixture = fixture_type()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        return fixture

    def interrupt_publication(self, house):
        rename = Path.rename
        def stop_prepared(path, destination):
            if path.name == ".native-mathem-prepared":
                raise OSError("stopped after target claims and before household publication")
            return rename(path, destination)
        with patch.object(Path, "rename", stop_prepared), self.assertRaises(OSError):
            house.connect()
        self.assertFalse((house.home / "native-mathem").exists())
        return house.home / ".native-mathem-prepared", stop_prepared

    def test_closed_first_tab_recovers_claimed_draft_without_reseeding_or_replaying(self):
        house = self.household(retained.MathemTransportTests)
        prepared, stop = self.interrupt_publication(house)
        config = deepcopy(house.config)
        config["browser_binding"]["tab_id"] = "new-tab"
        anchor = house.home / "native-mathem-enrollment.json"
        original_anchor = anchor.read_bytes()
        state = retained.native.read_record(prepared / "state/state.json")
        registry = house.home / ".meal-concierge-dots-targets"
        original_tab = dots_session.tab_target(house.config["browser_binding"], house.config["browser_binding"]["tab_id"])
        original_tab_claim = (registry / (original_tab + ".json")).read_bytes()
        house.host.frames.clear()
        def closed_original(frame, reply):
            if frame.get("operation") == "mathem_connect":
                self.assertEqual(frame["browser_binding"]["tab_id"], "new-tab")
        house.host.reply_filter = closed_original
        with patch("dots_mathem_planning.seed_planning_state", side_effect=AssertionError("must keep original state")):
            house.host.address_id = 8
            with self.assertRaisesRegex(retained.HouseholdError, "enrolled address"):
                house.run_action("init", config)
            self.assertEqual(retained.native.read_record(prepared / "state/state.json"), state)
            self.assertFalse((registry / (dots_session.tab_target(house.config["browser_binding"], "new-tab") + ".json")).exists())
            house.host.address_id = 7
            # If publication fails *again* after recording B, resuming with the
            # original enrollment input verifies B and does not claim it twice.
            with patch.object(Path, "rename", stop), self.assertRaises(OSError):
                house.run_action("init", config)
            self.assertTrue(house.connect()["ok"])
            self.assertTrue(house.run_action("init", config)["ok"])
        root = house.home / "native-mathem"
        saved = retained.native.read_record(root / "state/state.json")
        self.assertEqual(saved.pop(retained.native.dots_mathem_rebind.HISTORY), ["new-tab"])
        self.assertEqual(saved, state)
        self.assertEqual(retained.native.read_record(root / "config.json"), house.config)
        self.assertEqual(anchor.read_bytes(), original_anchor)
        self.assertEqual((registry / (original_tab + ".json")).read_bytes(), original_tab_claim)
        self.assertEqual(house.call(STATUS)["result"]["tab_id"], "new-tab")
        self.assertTrue(all(f["effect"] == "read" for f in house.host.frames))

    def test_claimed_prepared_rebind_requires_original_identity_claims_and_idle_state(self):
        house = self.household(retained.MathemTransportTests)
        prepared, _ = self.interrupt_publication(house)
        requested = deepcopy(house.config)
        requested["browser_binding"]["tab_id"] = "replacement"
        house.host.frames.clear()
        for key in ("browser_id", "account_sha256", "cart_context_sha256"):
            other = deepcopy(requested)
            other["browser_binding"][key] = "d"*64
            with self.subTest(key=key), self.assertRaisesRegex(retained.HouseholdError, "original Mathem"):
                house.run_action("init", other)
        state_path = prepared / "state/state.json"
        state = retained.native.read_record(state_path)
        from core import _atomic_json
        _atomic_json(state_path, {**state, "pending_checkout": {"status": "clicking"}})
        with self.assertRaisesRegex(retained.HouseholdError, "shopping records"):
            house.run_action("init", requested)
        _atomic_json(state_path, state)
        registry = house.home / ".meal-concierge-dots-targets"
        original_claim = registry / (retained.native.cart_target(house.config) + ".json")
        original_claim.unlink()
        with self.assertRaises(FileNotFoundError):
            house.run_action("init", requested)
        self.assertFalse(original_claim.exists())
        dots_session.publish_native_record(original_claim, {"root": "/other", "config_sha256": "f"*64})
        with self.assertRaisesRegex(retained.HouseholdError, "another original"):
            house.run_action("init", requested)
        self.assertEqual(house.host.frames, [])
        self.assertTrue(prepared.is_dir())
        self.assertFalse((house.home / "native-mathem").exists())

    def test_retained_rechecks_active_tab_and_keeps_previous_receipts(self):
        house = self.household(retained.MathemTransportTests)
        house.connect()
        original = house.config["browser_binding"]["tab_id"]
        prior = house.call(STATUS)
        self.assertEqual(prior["result"], {"status": "bound", "tab_id": original, "can_replace": True})
        house.host.frames.clear()
        request = replacement(original, "second")
        rebound = house.call(request)
        self.assertTrue(rebound["ok"], rebound)
        self.assertEqual([f.get("operation", f.get("tool")) for f in house.host.frames],
                         ["get_delivery_addresses", "get_cart", "mathem_connect"])
        self.assertEqual(house.host.frames[-1]["browser_binding"], {**house.config["browser_binding"], "tab_id": "second"})
        self.assertTrue(all(f["effect"] == "read" for f in house.host.frames))
        house.host.frames.clear()
        self.assertEqual(house.call(STATUS)["result"]["tab_id"], "second")
        self.assertTrue(house.call(request, rebound["request_id"])["historical"])
        self.assertEqual(house.run_action("receipt", {"request_id": prior["request_id"]})["result"], prior["result"])
        self.assertFalse(house.call(replacement(original, "stale"))["ok"])
        self.assertFalse(house.call(replacement("second", original))["ok"])
        self.assertEqual(house.host.frames, [])
        self.assertTrue(house.call(replacement("second", "third"))["ok"])
        self.assertFalse(house.call(replacement("third", "second"))["ok"])
        self.assertTrue(house.connect()["ok"])
        self.assertEqual(house.host.frames[-1]["browser_binding"]["tab_id"], "third")

    def test_unverified_or_foreign_tabs_and_unsettled_merchant_requests_leave_current_tab(self):
        house = self.household(retained.MathemTransportTests)
        house.connect()
        original = house.config["browser_binding"]["tab_id"]
        proposed = replacement(original, "next")
        for wrong in ({"address_edit_urls": []}, {"items": [{"product_id": 12, "quantity": 1}]}):
            with self.subTest(wrong=wrong):
                house.host.reply_filter = lambda f, r: r["result"].update(wrong) if f.get("operation") else None
                self.assertFalse(house.call(proposed)["ok"])
                self.assertEqual(house.call(STATUS)["result"]["tab_id"], original)
        def reply_from_old_tab(frame, reply):
            if frame.get("operation"):
                reply["browser_binding"] = deepcopy(house.config["browser_binding"])
        house.host.reply_filter = reply_from_old_tab
        self.assertFalse(house.call(proposed)["ok"])
        house.host.reply_filter = None
        registry = house.home / ".meal-concierge-dots-targets"
        target = dots_session.tab_target(house.config["browser_binding"], proposed["tab_id"])
        claim = registry / (target + ".json")
        self.assertFalse(claim.exists())
        dots_session.publish_native_record(claim, {"root": "/other", "config_sha256": "0"*64})
        house.host.frames.clear()
        self.assertFalse(house.call(proposed)["ok"])
        self.assertEqual(house.host.frames, [])
        house.host.reply_filter = lambda f, r: r.update(reply_to="lost") if f.get("effect") == "write" else None
        change = house.call({"operation": "cart", "action": "change", "operations": [{"productId": 12, "quantity": 1}]})
        self.assertFalse(change["ok"] and change.get("result", {}).get("applied"))
        house.host.reply_filter = None
        house.host.frames.clear()
        self.assertFalse(house.call(STATUS)["result"]["can_replace"])
        self.assertFalse(house.call(replacement(original, "unused"))["ok"])
        self.assertEqual(house.host.frames, [])
        self.assertEqual(house.host.quantity, 1)

    def test_library_cold_and_already_open_scratch_follow_the_winning_tab(self):
        house = self.household(library.LibraryTests)
        bound = house.enroll()
        first = house.config["browser_binding"]["tab_id"]
        other = house.fresh("already-open")
        house.reopen(other, bound)
        prior = house.call(house.home, STATUS)
        request = replacement(first, "new-tab")
        switched = house.call(house.home, request)
        self.assertTrue(switched["ok"], switched)
        house.host.frames.clear()
        self.assertEqual(house.call(other, STATUS)["result"]["tab_id"], "new-tab")
        current_claim = dots_session.tab_target(house.config["browser_binding"], "new-tab") + ".json"
        self.assertTrue((other / ".meal-concierge-dots-targets" / current_claim).is_file())
        cold = house.fresh("cold")
        house.reopen(cold, bound)
        self.assertTrue((cold / ".meal-concierge-dots-targets" / current_claim).is_file())
        self.assertEqual(house.call(cold, STATUS, prior["request_id"])["result"], prior["result"])
        self.assertTrue(house.call(cold, request, switched["request_id"])["historical"])
        self.assertFalse(house.call(cold, replacement(first, "stale"))["ok"])
        self.assertEqual(house.host.frames, [])
        self.assertTrue(house.call(cold, replacement("new-tab", "third"))["ok"])
        self.assertTrue(all(f["effect"] == "read" for f in house.host.frames))
        self.assertFalse(house.call(other, replacement("third", first))["ok"])

    def test_library_competing_replacements_publish_one_current_tab(self):
        house = self.household(library.LibraryTests)
        bound = house.enroll()
        first = house.config["browser_binding"]["tab_id"]
        homes = [house.fresh("left"), house.fresh("right")]
        for home in homes:
            house.reopen(home, bound)
        hosts = [retained.Host(), retained.Host()]
        barrier = Barrier(2)
        first_version = house.version

        def race(frame):
            if frame["kind"] == "replace_library_file" and frame["expected_current_version"] == first_version:
                barrier.wait(timeout=10)

        house.hook = race
        with ThreadPoolExecutor(2) as pool:
            jobs = [pool.submit(house.call, home, replacement(first, home.name), host=host)
                    for home, host in zip(homes, hosts)]
            outcomes = [job.exception() or job.result() for job in jobs]
        self.assertEqual(sum(isinstance(value, ValueError) for value in outcomes), 1, outcomes)
        winner, = [value["result"]["tab_id"] for value in outcomes if isinstance(value, dict) and value["ok"]]
        self.assertTrue(all(f["effect"] == "read" for host in hosts for f in host.frames))
        house.hook = None
        for home in homes:
            self.assertEqual(house.call(home, STATUS)["result"]["tab_id"], winner)


if __name__ == "__main__":
    unittest.main()
