"""Time a synthetic offline household without reading installation or user data."""
from pathlib import Path
import argparse
import json
import sys
import tempfile
from time import perf_counter
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core import StateStore
import duet_checkpoints as checkpoints
from install import write_json
from recipes import RecipeStore
from service import Application


def seed(store, count):
    with store.locked() as state:
        for index in range(count):
            token = f"confirmation-{index}"
            order = f"synthetic-{index}"
            items = [{"product_id": str(product), "name": f"Test product {product}",
                      "quantity": 1 + (product % 3), "price": 10 + product % 17}
                     for product in range(index, index + 24)]
            result = {"confirmed": True, "confirmation_id": token, "order_id": order,
                      "summary": {"items": items, "total": sum(line["price"] for line in items)}}
            Application._bind_protected_request(state, "checkout", order, token)
            Application._store_protected_result(state, token, "checkout", result, target_id=order)


def measure(count, *, compact_writes=True):
    metrics = {"receipts": count, "format": "compact" if compact_writes else "indented"}

    def timed(key, function, *args):
        start = perf_counter()
        result = function(*args)
        metrics[key + "_ms"] = round((perf_counter() - start) * 1000, 2)
        return result

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        backup, project = root / "backup", root / "project"
        project.mkdir()
        config = {"household": "Synthetic kitchen", "provider": "none"}

        # Keep the store-free backup contract while exercising the connected
        # service's encoding on the same synthetic receipt workload.
        def open_store(path):
            return StateStore(path, config, compact_writes=compact_writes)

        store = open_store(backup / "state")
        write_json(backup / "config.json", config)
        write_json(backup / "backup.json", {"format": 1, "complete": True})
        RecipeStore(store.directory / "recipes.sqlite3", config["household"]).search(limit=1)
        seed(store, count)
        store = timed("reopen", open_store, store.directory)
        before = timed("read", store.read)

        def mutate():
            with store.locked() as state:
                state["profile"]["meals"]["maximum_active_minutes"] = 75

        timed("mutation", mutate)
        metrics["state_bytes"] = store.path.stat().st_size

        def publish():
            archive, manifest = root / "archive.zip", root / "manifest.json"
            digest = checkpoints.create_archive(backup, archive)
            record = {"format": 1, "household_id": str(uuid.uuid4()), "parent": None,
                      "archive": digest, "build": {"source_commit": "a" * 40,
                                                 "source_sha256": "b" * 64, "release_tag": None}}
            name = checkpoints.manifest_id(record)
            manifest.write_bytes(checkpoints.encode(record))
            checkpoints.publish_file(project, f"backup-{digest}.zip", archive, digest)
            checkpoints.publish_file(project, f"checkpoint-{name}.json", manifest, name)
            metrics["archive_bytes"] = archive.stat().st_size
            return name

        name = timed("publish", publish)

        def restore():
            records = checkpoints.history(project)
            head = checkpoints.latest(records, expected=name)
            checkpoints.extract(project, records[head], root / "restored")
            return open_store(root / "restored/state").read()

        after = timed("restore", restore)
        if (before["profile"]["meals"]["maximum_active_minutes"] == 75
                or after["profile"]["meals"]["maximum_active_minutes"] != 75 or len(after["protected_results"]) != count
                or any(before[key] != after[key] for key in ("protected_results", "protected_requests"))
                or after != store.read()
                or (root / "restored/state/state.json").read_bytes() != store.path.read_bytes()):
            raise AssertionError("Round trip changed household history or lost the mutation")
        return metrics


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", action="store_true", help="also run each size with the previous indented writes")
    parser.add_argument("counts", nargs="*", type=int, default=[50, 500, 2000])
    args = parser.parse_args()
    for count in args.counts:
        if count < 1:
            parser.error("Receipt counts must be positive")
        if args.compare:
            print(json.dumps(measure(count, compact_writes=False)), flush=True)
        print(json.dumps(measure(count)), flush=True)
