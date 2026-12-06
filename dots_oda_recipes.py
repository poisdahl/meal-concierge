"""Read-only Oda recipe evidence for a separately enrolled Dots planning home."""
from contextlib import ExitStack, contextmanager
import argparse
from pathlib import Path
import os

import hosted_oda
import install
from core import HouseholdError, StateStore
from dots_onboarding import ODA_PAIR_BUSY, ODA_PAIR_PENDING, ODA_RECIPE_OFF, ODA_RECIPE_SEARCH
from on_demand import _private_directory, _read_file, _json
from runtime_ownership import OwnershipLockBusy, file_lock


PAIR = "dots-oda-recipe-source.json"
PAGES = "dots_oda_recipe_pages"
MAX_PAGES = 8


class HostedHomeBusy(HouseholdError):
    """The original hosted Oda home is in use during a planning read."""


def _ledger(state, *, create=False):
    from foreground import receipt_directory, request_id

    directory = receipt_directory(state, create=create)
    marker = _json(_read_file(state / ".foreground-receipts.json", 4096))
    if marker.get("phase") != "ready":
        raise ValueError("restore the original foreground receipt ledger")
    return directory, request_id(marker["ledger_id"])


@contextmanager
def hosted_home(home, build):
    from build_identity import read as read_build
    from foreground import original_path

    home = Path(home)
    if not home.is_absolute() or home != home.resolve(strict=True):
        raise ValueError("use the canonical private hosted Oda home")
    _private_directory(home)
    with ExitStack() as locks:
        try:
            locks.enter_context(file_lock(home / ".installer.lock", read_only=True))
        except OwnershipLockBusy as exc:
            raise HostedHomeBusy(ODA_PAIR_BUSY) from exc
        meta = install.completed_manifest(home)
        root, release = Path(meta["code_root"]), Path(meta["release"])
        paths = {k: Path(meta["paths"][k]) for k in ("state", "config")}
        if (meta["home"] != str(home) or meta["manager"] != "external"
                or root.resolve(strict=True) != root or release.parent != root
                or release != (root / "current").resolve(strict=True)
                or install.bounded_json(root / "owner.json").get("home") != str(home)
                or any(not path.is_relative_to(home) or path.resolve(strict=True) != path for path in paths.values())):
            raise ValueError("restore the original hosted Oda installation")
        _private_directory(paths["state"])
        original_path(paths["config"])
        settings = install.bounded_json(paths["config"])
        plugin = install.hosted_oda_plugin(meta, settings)
        installed = read_build(release)
        declared = meta.get("runtime_identity") or {}
        if (not plugin or installed.get("identity_status") != "recorded"
                or not {"source_commit", "source_sha256", "installed_runtime_sha256"} <= declared.keys()
                or any(installed.get(k) != v for k, v in declared.items())
                or any(installed.get(k) != build[k] for k in ("source_commit", "source_sha256"))):
            raise ValueError("use matching verified planning and hosted Oda program releases")
        # Every hosted foreground command holds the exclusive installer lock.
        # These two immutable ledgers need no browser, service socket or cart lock.
        directory, ledger = _ledger(paths["state"])
        yield {"home": str(home), "ledger": ledger, "plugin": plugin}, directory, installed


def _receipt(directory, identifier, binding, tool):
    from foreground import read_receipt, request_id

    try:
        identifier = request_id(identifier)
    except argparse.ArgumentTypeError as exc:
        raise ValueError("use the original completed Oda receipt UUID") from exc
    receipt = read_receipt(directory, identifier) or {}
    frame, result = receipt.get("hosted_read", {}), receipt.get("response", {})
    expected = "historical_cart_read" if tool == "get_cart" else "historical_catalog_read"
    if (receipt.get("exit_code") != 0 or result.get("ok") is not True or result.get("status") != expected
            or result.get("evidence") != hosted_oda.EVIDENCE or frame.get("tool") != tool
            or frame.get("plugin_id") != binding["plugin"]):
        raise ValueError("use the completed original Oda receipt for the indicated operation")
    return receipt


def _prove_pair(record, home, state, remote, directory):
    if (remote != record.get("hosted") or record.get("planning_home") != str(home)
            or record.get("planning_ledger") != _ledger(state)[1]):
        raise ValueError("the linked Oda or planning household changed; restore the original pair")
    cart = _receipt(directory, record["cart_receipt"], remote, "get_cart")
    if hosted_oda.arguments_digest(cart) != record.get("cart_sha256"):
        raise ValueError("the original completed Oda receipt changed")
    return cart


def bind(home, state, settings, build, hosted, receipt_id, *, enable=False):
    if settings["provider"] != "none" or Path(hosted) == home:
        raise ValueError("link a separate original planning home and hosted Oda home")
    store = StateStore(state, settings)
    if store.read()["setup"].get("store_choice") not in (None, "oda"):
        raise ValueError("choose Oda in this planning household before connecting its recipe source")
    with hosted_home(hosted, build) as (remote, directory, installed):
        existing = None
        if os.path.lexists(home / PAIR):
            existing = _json(_read_file(home / PAIR, 16384))
            _prove_pair(existing, home, state, remote, directory)
        cart = _receipt(directory, receipt_id, remote, "get_cart")
        if not (existing and existing["cart_receipt"] == receipt_id) and (
                cart.get("runtime_sha256") != installed["installed_runtime_sha256"]
                or cart.get("source_sha256") != installed["source_sha256"]
                or cart.get("build", {}).get("source_commit") != installed["source_commit"]):
            raise ValueError("complete a cart read with the installed hosted Oda program")
        _, ledger = _ledger(state, create=True)
        record = {"planning_home": str(home), "planning_ledger": ledger, "hosted": remote,
                  "cart_receipt": receipt_id, "cart_sha256": hosted_oda.arguments_digest(cart)}
        install.write_json(home / PAIR, record)
        with store.locked() as saved:
            if enable:
                saved["profile"]["recipes"]["sources"]["oda"] = True
            enabled = saved["profile"]["recipes"]["sources"]["oda"]
    return {"ok": True, "provider": "oda", "status": "verified", "recipe_source_enabled": enabled,
            "request_id": receipt_id, "observed_at": cart["response"]["observed_at"],
            "next": ODA_RECIPE_SEARCH if enabled else ODA_RECIPE_OFF}


def pair_status(home, state, build):
    from foreground import hosted_shopping_discovery

    if not os.path.lexists(home / PAIR):
        return {"status": "unpaired", "next": ODA_PAIR_PENDING}
    try:
        record = _json(_read_file(home / PAIR, 16384))
        with hosted_home(record["hosted"]["home"], build) as (remote, directory, installed):
            cart = _prove_pair(record, home, state, remote, directory)
            try:
                shopping = hosted_shopping_discovery(directory.parent, installed)
            except (KeyError, OSError, TypeError, ValueError, RuntimeError):
                shopping = {"cart_write_unavailable": "Recover the original Oda shopping journal"}
            return {"status": "verified", "request_id": record["cart_receipt"], "observed_at": cart["response"]["observed_at"],
                    "hosted_home": remote["home"], "plugin_id": remote["plugin"], "shopping": shopping}
    except HostedHomeBusy:
        return {"status": "busy", "next": ODA_PAIR_BUSY}
    except (argparse.ArgumentTypeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
        return {"status": "unavailable", "next": "Reopen the original private planning and hosted Oda homes on matching program releases and restore their original registration."}


class RecipeSource:
    def __init__(self, home, state, store, build):
        self.home, self.state, self.store, self.build = home, state, store, build
        self.record = _json(_read_file(home / PAIR, 16384))
        self.identity = hosted_oda.arguments_digest(self.record["hosted"])
        saved = store.read()
        self.enabled = saved["setup"].get("store_choice") in (None, "oda") and saved["profile"]["recipes"]["sources"]["oda"]

    def pages(self):
        cache = self.store.read().get(PAGES, {})
        if cache.get("source") != self.identity:
            return []
        return [p for p in cache["pages"] if "evidence" in p]

    def selection_queries(self, preferred):
        # The attached app has no synchronous recipe search from this household.
        # Try already submitted matching queries first, then other observed dishes.
        known = [p["catalog"]["query"] for p in reversed(self.pages())]
        return list(dict.fromkeys([*(q for q in preferred if q in known), *known])) or preferred

    def candidates(self, app, request):
        page = request.get("catalog")
        if not isinstance(page, dict):
            raise HouseholdError("supply the result of the completed hosted Oda catalog recipe search as catalog")
        with hosted_home(self.record["hosted"]["home"], self.build) as (remote, directory, _):
            _prove_pair(self.record, self.home, self.state, remote, directory)
            receipt = _receipt(directory, request.get("receipt"), remote, "recipe_search")
            if receipt.get("recipe_catalog_sha256") != hosted_oda.arguments_digest(page):
                raise HouseholdError("supply the exact verified Oda recipe results; rerun an older search if necessary")
        query = page["query"]
        evidence = {"request_id": receipt["request_id"], "observed_at": receipt["response"]["observed_at"]}
        observed_at = hosted_oda.response_time(evidence["observed_at"])
        with self.store.locked() as state:
            cache = state.setdefault(PAGES, {})
            if cache.get("source") != self.identity:
                cache.update(source=self.identity, pages=[])
            pages = [p for p in cache["pages"] if "evidence" in p]
            previous = next((p for p in pages if p["catalog"]["query"] == query), None)
            if previous:
                prior = previous["evidence"]
                if (prior["request_id"] != evidence["request_id"]
                        and observed_at <= hosted_oda.response_time(prior["observed_at"])):
                    raise HouseholdError("a newer or simultaneous Oda search for this query is already recorded; use its receipt or search again")
                pages.remove(previous)
            elif len(pages) >= MAX_PAGES and observed_at <= hosted_oda.response_time(pages[0]["evidence"]["observed_at"]):
                raise HouseholdError("this Oda search predates the retained catalog pages; search again")
            pages.append({"catalog": page, "evidence": evidence})
            pages.sort(key=lambda p: hosted_oda.response_time(p["evidence"]["observed_at"]))
            cache["pages"] = pages[-MAX_PAGES:]
        # An authenticated empty search is evidence as well.
        result = app._selection_page("oda", query, None, max(1, len(page["recipes"])), float("inf"))
        return {**result, "source": "oda", "query": query, "original_observed_at": receipt["response"]["observed_at"],
                "more_reported_by_store": page["has_more"],
                "next": "Call recipes detail with the exact discovery_ref for each selected dish."}

    def search(self, query, limit, page):
        observed = next((p for p in self.pages() if p["catalog"]["query"] == query), None) if page == 1 else None
        if observed is None:
            raise HouseholdError("complete a hosted Oda catalog recipe search and supply its result to recipes oda_candidates")
        catalog, evidence = observed["catalog"], observed["evidence"]
        with hosted_home(self.record["hosted"]["home"], self.build) as (remote, directory, _):
            _prove_pair(self.record, self.home, self.state, remote, directory)
            receipt = _receipt(directory, evidence["request_id"], remote, "recipe_search")
            if (receipt.get("recipe_catalog_sha256") != hosted_oda.arguments_digest(catalog)
                    or receipt["response"]["observed_at"] != evidence["observed_at"]):
                raise HouseholdError("the cached Oda catalog does not match its original receipt; search again")
        # An earlier first page cannot establish current exhaustion or authorize
        # generation. Hosted search does not offer page two.
        return {"recipes": catalog["recipes"][:limit], "catalog_evidence": {
            "scope": "historical_hosted_oda_recipe_search", "request_id": receipt["request_id"],
            "observed_at": receipt["response"]["observed_at"]}}
