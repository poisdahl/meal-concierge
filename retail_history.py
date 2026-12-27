"""Bounded order-history reads for managed checkout attribution."""
from collections.abc import Mapping
from copy import deepcopy
import time

from core import HouseholdError
from retail_order_evidence import PAGE_SIZE, listed_ids


MAX_PAGES = 20
MAX_CANDIDATES = PAGE_SIZE * MAX_PAGES


def _has_more(page, number):
    for field, expected in (("page", number), ("size", PAGE_SIZE)):
        if field in page and (type(page[field]) is not int or page[field] != expected):
            raise HouseholdError("Merchant order history returned the wrong page or size")
    flags = [page[key] for key in ("hasMore", "has_more", "hasNext") if key in page]
    if "nextPage" in page:
        following = page["nextPage"]
        if following is not None and (type(following) is not int or following != number + 1):
            raise HouseholdError("Merchant order history did not advance by one page")
        flags.append(following is not None)
    if any(type(flag) is not bool or flag != flags[0] for flag in flags):
        raise HouseholdError("Merchant order history has inconsistent continuation markers")
    # Older readers return a short first list without pagination metadata.
    # Once pagination starts, every page must state whether another follows.
    if not flags and (number != 1 or len(page["orders"]) == PAGE_SIZE):
        raise HouseholdError("Merchant order history may be incomplete")
    return bool(flags and flags[0])


def possible_ids(page):
    """A rejected page can still show competitors. Never use it to rule one out."""
    rows = page.get("orders") if isinstance(page, Mapping) else None
    visible = set()
    if not isinstance(rows, list):
        return visible, True
    ambiguous = len(rows) > MAX_CANDIDATES
    for row in rows[:MAX_CANDIDATES]:
        try:
            visible.update(listed_ids({"orders": [row]}))
        except HouseholdError:
            # Neither alias of a conflicting row is an exact order number.
            ambiguous = True
    return visible, ambiguous


def complete_history(client, first, deadline, *, baseline=False, before_next=None, full_record=False):
    """Complete a fresh history. Compact later pages only for a pre-dispatch baseline."""
    page = first
    rows = []
    seen = set()
    for number in range(1, MAX_PAGES + 1):
        try:
            if (isinstance(page, Mapping) and isinstance(page.get("orders"), list)
                    and len(page["orders"]) > PAGE_SIZE):
                raise HouseholdError("Merchant order history returned an invalid page length")
            identities = listed_ids(page, require_complete=False)
            more = _has_more(page, number)
            if not identities and (more or number > 1):
                raise HouseholdError("Merchant order history returned an invalid page length")
            if seen.intersection(identities):
                raise HouseholdError("Merchant order history overlaps between pages")
        except HouseholdError:
            if before_next is not None:
                visible, ambiguous = possible_ids(page)
                if not full_record and (not isinstance(page, Mapping) or not isinstance(page.get("orders"), list)):
                    ambiguous = False  # A failed read alone did not name a competitor.
                before_next(seen | visible, ambiguous=ambiguous)
            raise
        seen.update(identities)
        if number == 1 and not more:
            return first
        if baseline and number > 1:
            rows.extend({"orderNumber": str(row.get("orderNumber") or row.get("order_number"))}
                        for row in page["orders"])
        else:
            rows.extend(deepcopy(page["orders"]))
        if not more:
            return {"orders": rows, "hasMore": False}
        if before_next is not None:
            # Persist possible new orders even if a limit or a read failure interrupts pagination.
            before_next(seen.copy())
        if number == MAX_PAGES:
            raise HouseholdError("Merchant order history exceeds the checkout page limit")
        if deadline is not None and time.monotonic() >= deadline:
            raise HouseholdError("Merchant order history deadline reached")
        page = client.call("get_orders", {"page": number + 1, "size": PAGE_SIZE}, deadline=deadline)
