"""Exercise the application protocol against a versioned, isolated Library fixture."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
from threading import Barrier, Lock
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import hosted_oda_library as library
from test_hosted_oda_cart import PRODUCT, snapshot


class LibraryCartTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = root / "household"
        self.state.mkdir(mode=0o700)
        self.file = "libfile_synthetic"
        self.current = {"library_file_id": self.file, "version_id": "0", "text": library.SEED}
        self.operation = str(uuid.uuid4())
        self.plugin = "plugin_fixture"
        self.build = {"source_commit": "a" * 40, "source_sha256": "b" * 64, "installed_runtime_sha256": "c" * 64,
                      "source_modified": False, "dependencies_sha256": "d" * 64, "python": "3.12.12", "interface_version": 1}
        self.addresses = [{"id": 7, "isSelected": True}]
        self.lock = Lock()
        self.begin = {"action": "begin", "product_id": PRODUCT, "authorized_addresses": self.addresses,
                      "isolated_new_cart": True}
        with patch.object(library, "exchange", self.exchange):
            self.enrolled = self.bind()

    def bind(self, state=None, registration=None):
        return library.bind(state or self.state, self.file, registration, self.plugin, io.BytesIO(), io.StringIO())

    def exchange(self, frame, stdin, stdout):
        self.assertFalse(frame.get("dispatch", False))
        self.assertNotIn("hosted_request", frame)
        with self.lock:
            self.assertEqual(frame["library_file_id"], self.file)
            if frame["kind"] == "read_current_library_file":
                Path(frame["download_path"]).write_text(self.current["text"])
                return {"library_file_id": self.file, "version_id": self.current["version_id"],
                        "sha256": hashlib.sha256(self.current["text"].encode()).hexdigest()}
            self.assertEqual(frame["kind"], "replace_library_file")
            version = int(self.current["version_id"])
            if frame["expected_current_version"] != version:
                return {"status": "failed", "reason": "version_conflict"}
            token = Path(frame["upload_path"]).read_text()
            self.current.update(version_id=str(version + 1), text=token)
            self.assertNotIn(self.plugin, token)
            return {"status": "succeeded", "library_file_id": self.file, "current_version_number": version + 1}

    def step(self, request, *, operation=None, state=None):
        return library.run(state or self.state, operation or self.operation, request, self.plugin, self.build,
                           io.BytesIO(), io.StringIO())

    def observe(self, frame, quantity=0, action="observe"):
        instant = library.cart.now().isoformat()
        return {"action": action, "frame_id": frame["frame_id"], "plugin_id": self.plugin, "addresses": self.addresses,
                "address_observed_at": instant, "cart_observed_at": instant, "cart": snapshot(quantity)}

    def ack(self, frame, quantity):
        return {"action": "acknowledge", **{k: frame[k] for k in ("frame_id", "plugin_id", "tool", "arguments")},
                "dispatched_at": frame["issued_at"], "observed_at": library.cart.now().isoformat(),
                "result_source": "original_attached_mutation_response", "is_error": False, "invocation_id": None,
                "cart": snapshot(quantity)}

    def ready(self):
        frame = self.step(self.begin)["hosted_request"]
        self.assertEqual(self.step(self.observe(frame))["status"], "baseline_verified")
        return self.observe(self.step({"action": "add"})["hosted_request"])

    def test_permits_then_original_replies_and_independent_reads(self):
        with patch.object(library, "exchange", self.exchange):
            add = self.step(self.ready())
            self.assertTrue(add["dispatch"])
            self.assertEqual(add["hosted_request"]["arguments"]["operations"], [{"productId": PRODUCT, "quantity": 1}])
            version = self.current["version_id"]
            prior = self.step(self.begin)
            self.assertEqual(prior["status"], "awaiting_add_response")
            self.assertFalse(prior["dispatch"])
            self.assertNotIn("hosted_request", prior)
            self.assertEqual(self.current["version_id"], version)
            read = self.step(self.ack(add["hosted_request"], 1))
            self.assertEqual(self.step(self.observe(read["hosted_request"], 1))["status"], "added")
            frame = self.step({"action": "remove"})["hosted_request"]
            remove = self.step(self.observe(frame, 1))
            self.assertTrue(remove["dispatch"])
            self.assertEqual(remove["hosted_request"]["arguments"]["operations"], [{"productId": PRODUCT, "quantity": -1}])
            read = self.step(self.ack(remove["hosted_request"], 0))
            end = self.step(self.observe(read["hosted_request"]))
            self.assertEqual(end["status"], "restored")
            self.assertTrue(end["add_acknowledged"] and end["remove_acknowledged"])
            with self.assertRaisesRegex(ValueError, "account"):
                self.step({**self.begin, "authorized_addresses": [{"id": 8, "isSelected": True}]}, operation=str(uuid.uuid4()))
            other = str(uuid.uuid4())
            self.step(self.begin, operation=other)
            self.assertEqual(self.step({"action": "status"})["status"], "restored")
            self.assertFalse(self.step(self.begin)["dispatch"])
            self.step({"action": "abort"}, operation=other)
            self.step({"action": "retire"}, operation=other)
            library.cart.require_idle(self.state)
            with self.assertRaisesRegex(ValueError, "retired"):
                self.step(self.begin, operation=str(uuid.uuid4()))

    def fresh_home(self, name):
        path = self.state.parent / name
        path.mkdir(mode=0o700)
        return path

    def test_concurrent_reopened_installations_only_one_can_dispatch(self):
        homes = [self.fresh_home(str(i)) for i in range(2)]
        with patch.object(library, "exchange", self.exchange):
            request = self.ready()
            for home in homes:
                self.bind(home, self.enrolled["registration"])
        barrier = Barrier(2)

        def simultaneous(frame, stdin, stdout):
            if frame["kind"] == "replace_library_file":
                barrier.wait(timeout=10)
            return self.exchange(frame, stdin, stdout)

        with patch.object(library, "exchange", simultaneous), ThreadPoolExecutor(2) as tasks:
            calls = [tasks.submit(self.step, request, state=home) for home in homes]
            results = [call.exception() or call.result() for call in calls]
        self.assertEqual(sum(isinstance(result, ValueError) for result in results), 1)
        self.assertEqual(sum(isinstance(result, dict) and result["dispatch"] for result in results), 1)
        with patch.object(library, "exchange", self.exchange):
            with self.assertRaisesRegex(ValueError, "no original read"):
                self.step(request)
            self.assertFalse(self.step({"action": "status"})["dispatch"])
            with self.assertRaisesRegex(ValueError, "owns"):
                self.step(self.begin, operation=str(uuid.uuid4()))

    def test_lost_original_finalize_ack_keeps_operation_pending(self):
        with patch.object(library, "exchange", self.exchange):
            request = self.ready()

        def interrupted(frame, stdin, stdout):
            reply = self.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                raise EOFError("lost original finalize response")
            return reply

        with patch.object(library, "exchange", interrupted), self.assertRaises(EOFError):
            self.step(request)
        cold = self.fresh_home("cold")
        with patch.object(library, "exchange", self.exchange):
            with self.assertRaisesRegex(ValueError, "receipt"):
                self.bind(cold)
            self.bind(cold, self.enrolled["registration"])
            pending = self.step({"action": "status"}, state=cold)
            self.assertFalse(pending["dispatch"])
            recheck = self.step({"action": "recheck"}, state=cold)
            observed = self.observe(recheck["hosted_request"], action="observe_recovery")
            result = self.step(observed, state=cold)
            self.assertEqual(result["status"], "awaiting_add_response")
            self.assertFalse(result["add_acknowledged"])
            with self.assertRaisesRegex(ValueError, "settle"):
                self.step({"action": "retire"}, state=cold)
            with self.assertRaisesRegex(ValueError, "retire"):
                library.cart.require_idle(cold)

    def test_duplicate_proposal_and_unpublished_retirement_never_release(self):
        with patch.object(library, "exchange", self.exchange):
            self.ready()
            self.step({"action": "abort"})
        after = deepcopy(self.current)
        losing = {}

        def failed_retirement(frame, stdin, stdout):
            if frame["kind"] == "replace_library_file":
                losing.update(library_file_id=self.file, version_id=str(int(after["version_id"]) + 1),
                              text=Path(frame["upload_path"]).read_text())
                return {"status": "failed"}
            return self.exchange(frame, stdin, stdout)

        with patch.object(library, "exchange", failed_retirement), self.assertRaisesRegex(ValueError, "publication"):
            self.step({"action": "retire"})
        with patch.object(library, "exchange", self.exchange):
            self.step(self.begin, operation=str(uuid.uuid4()))
            self.assertEqual(losing["version_id"], self.current["version_id"])
            self.assertNotEqual(losing["text"], self.current["text"])
            with self.assertRaises(ValueError):
                self.step({"current": losing, "request": {"action": "status"}})
            self.assertFalse(self.step({"action": "status"})["library_retired"])
            with self.assertRaisesRegex(ValueError, "retire"):
                library.cart.require_idle(self.state)

    def test_upload_success_with_substituted_readback_fails_closed(self):
        with patch.object(library, "exchange", self.exchange):
            request = self.ready()
        published = False

        def bad_read(frame, stdin, stdout):
            nonlocal published
            reply = self.exchange(frame, stdin, stdout)
            if frame["kind"] == "replace_library_file":
                published = True
            elif published:
                data = self.current["text"].replace(json.loads(self.current["text"])["attempt"], "0" * 64)
                Path(frame["download_path"]).write_text(data)
                reply["sha256"] = library.digest(data.encode())
            return reply

        with patch.object(library, "exchange", bad_read), self.assertRaisesRegex(ValueError, "this process"):
            self.step(request)
        with patch.object(library, "exchange", self.exchange):
            self.assertEqual(self.step({"action": "status"})["status"], "awaiting_add_response")

    def test_enrollment_race_and_explicit_reopen(self):
        self.current.update(version_id="0", text=library.SEED)
        homes = [self.fresh_home("enroll-" + str(i)) for i in range(2)]
        barrier = Barrier(2)

        def simultaneous(frame, stdin, stdout):
            if frame["kind"] == "replace_library_file":
                barrier.wait(timeout=10)
            return self.exchange(frame, stdin, stdout)

        with patch.object(library, "exchange", simultaneous), ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.bind, home) for home in homes]
            results = [call.exception() or call.result() for call in calls]
        self.assertEqual(sum(isinstance(result, ValueError) for result in results), 1)
        registration = next(result["registration"] for result in results if isinstance(result, dict))
        loser = homes[next(i for i, result in enumerate(results) if isinstance(result, ValueError))]
        with patch.object(library, "exchange", self.exchange):
            with self.assertRaisesRegex(ValueError, "different registration"):
                self.bind(loser)
            self.assertEqual(self.bind(loser, registration)["library_version"], 1)

    def test_pin_version_scope_and_cold_read(self):
        with patch.object(library, "exchange", self.exchange):
            enrolled = deepcopy(self.current)
            self.step(self.begin)
            with self.assertRaisesRegex(ValueError, "reversible"):
                self.step({"action": "begin_checkout"})
            current = deepcopy(self.current)
            self.current = enrolled
            with self.assertRaisesRegex(ValueError, "predates"):
                self.step({"action": "status"})
            self.current = current
            with self.assertRaisesRegex(ValueError, "different registration"):
                self.bind(self.fresh_home("wrong"), "a" * 64)
            self.current["version_id"] = str(int(current["version_id"]) + 1)
            with self.assertRaisesRegex(ValueError, "revision"):
                self.step({"action": "status"})

    def test_cold_reinstall_accepts_only_same_program_and_original_ack(self):
        with patch.object(library, "exchange", self.exchange):
            add = self.step(self.ready())["hosted_request"]
            self.state = self.fresh_home("new-install")
            self.bind(registration=self.enrolled["registration"])
            self.build["installed_runtime_sha256"] = "e" * 64
            ack = self.ack(add, 1)
            with self.assertRaisesRegex(ValueError, "original active"):
                with patch.dict(self.build, dependencies_sha256="f" * 64):
                    self.step(ack)
            with self.assertRaisesRegex(ValueError, "another attached"):
                self.step({**ack, "plugin_id": "other_plugin"})
            read = self.step(ack)
            self.step(self.observe(read["hosted_request"], 1))
            self.assertEqual(self.step({"action": "remove"})["status"], "checking_remove")

    def test_expired_before_release_withdraws_exact_add_or_remove(self):
        with patch.object(library, "exchange", self.exchange):
            request = self.ready()
        original = library.cart.now
        for step, stage in (("add", "baseline_verified"), ("remove", "added")):
            publishes = 0

            def slow_read(frame, stdin, stdout):
                nonlocal publishes
                reply = self.exchange(frame, stdin, stdout)
                if frame["kind"] == "replace_library_file":
                    publishes += 1
                return reply

            with (patch.object(library, "exchange", slow_read),
                  patch.object(library.cart, "now", lambda: original() + timedelta(minutes=3 if publishes else 0))):
                expired = self.step(request)
            self.assertFalse(expired["dispatch"])
            self.assertNotIn("hosted_request", expired)
            self.assertEqual((expired["status"], expired["notice"], publishes), (stage, "permit_expired_before_release", 2))
            quantity = 0 if step == "add" else 1
            with patch.object(library, "exchange", self.exchange):
                check = self.step({"action": step})
                permit = self.step(self.observe(check["hosted_request"], quantity))
                self.assertTrue(permit["dispatch"])
                verify = self.step(self.ack(permit["hosted_request"], 1 - quantity))
                end = self.step(self.observe(verify["hosted_request"], 1 - quantity))
                if step == "add":
                    request = self.observe(self.step({"action": "remove"})["hosted_request"], 1)
        self.assertEqual(end["status"], "restored")

    def test_corrupt_current_history_and_retirement_are_rejected_before_output(self):
        with patch.object(library, "exchange", self.exchange):
            self.step(self.ready())
        prior = json.loads(self.current["text"])
        storage_calls = []

        def inspect(frame, stdin, stdout):
            storage_calls.append(frame["kind"])
            return self.exchange(frame, stdin, stdout)

        scenarios = (
            lambda j: j.update(current=None),
            lambda j: j.update(current=None, history={self.operation: j["current"]}),
            lambda j: j["current"].update(owner="different"),
            lambda j: j["current"].update(menu={}),
            lambda j: j["current"].update(account="a" * 64),
            lambda j: j["current"]["frame"].update(tool="checkout"),
            lambda j: j["current"]["frame"]["arguments"]["operations"][0].update(quantity=2),
            lambda j: j["history"].update({self.operation: j["current"]}),
            lambda j: j.update(retired=True),
            lambda j: j["current"].update(status="restored"),
            lambda j: j["current"].update(recovery_observation={"observed_at": library.cart.now().isoformat(),
                                                                "cart": "unexpected details"}),
            lambda j: j["current"].update(withdrawn_before_release={"frame_id": "a" * 32, "extra": 2}),
        )
        for damage in scenarios:
            journal = deepcopy(prior)
            damage(journal)
            journal["version"] += 1
            self.current.update(text=json.dumps(journal), version_id=str(journal["version"]))
            storage_calls.clear()
            with patch.object(library, "exchange", inspect), self.assertRaises(ValueError):
                self.step({"action": "status"})
            self.assertEqual(storage_calls, ["read_current_library_file"])
