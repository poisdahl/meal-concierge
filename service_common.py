"""Shared meal-service values and pure normalization/rendering helpers."""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import html
import json
import math
import re
import socket
import struct
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from oda_browser import delivery_signature as oda_delivery_signature, oda_addition_cents, require_order_binding
from payment_attempts import can_discard_expired_review, current_review, review_expired
from core import HouseholdError, cart_contents, cart_summary, money_cents, validate_delivery_slot
from recipe_quantities import quantity_text
from recipes import RecipeError, evidence_inputs, normalize_source_url, validate_week

MAX_REQUEST = 2 * 1024 * 1024

MAX_EMAIL_HTML_BYTES = MAX_REQUEST // 2

MAX_MENU_BYTES = MAX_REQUEST // 2

CANCELLATION_OPERATION_TIMEOUT = 105

MENY_CHECKOUT_OPERATION_TIMEOUT = 600

MENY_VIPPS_EXPIRY_BUFFER = timedelta(minutes=11)

SCHEDULE_OCCURRENCE_LEASE = timedelta(minutes=5)

MAX_EXTERNAL_FAVORITE_SEARCH_PAGES = 10

LIBRARY_SEARCH_CURSOR_PREFIX = "library-search:v1:"

EMAIL_CLAIM_LEASE = timedelta(minutes=5)

EMAIL_AUTOMATION_PROTOCOL = 4

UNRESOLVED_CHECKOUT_STATUSES = {"clicking", "uncertain", "awaiting_user_payment"}

SCHEDULE_WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}

def peer_uid(connection: socket.socket) -> int:
    """Return the effective UID at the other end of a local Unix socket."""
    linux_option = getattr(socket, "SO_PEERCRED", None)
    if linux_option is not None:
        credentials = connection.getsockopt(socket.SOL_SOCKET, linux_option, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", credentials)
        return uid
    darwin_option = getattr(socket, "LOCAL_PEERCRED", None)
    if darwin_option is not None:
        credentials = connection.getsockopt(getattr(socket, "SOL_LOCAL", 0), darwin_option, 256)
        version, uid = struct.unpack_from("@II", credentials)
        if version != 0:
            raise PermissionError("unsupported local peer credential version")
        return uid
    raise RuntimeError("local peer credentials are unavailable")

def now() -> datetime:
    return datetime.now(timezone.utc)

def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def strict_json_loads(value: str | bytes) -> Any:
    def reject_constant(constant: str) -> None:
        raise ValueError(f"non-finite JSON number is not allowed: {constant}")

    def parse_float(number: str) -> float:
        parsed = float(number)
        if not math.isfinite(parsed):
            raise ValueError("non-finite JSON number is not allowed")
        return parsed

    return json.loads(value, parse_constant=reject_constant, parse_float=parse_float)

def validate_request_value(value: Any, depth: int = 0) -> None:
    if depth > 32:
        raise HouseholdError("request nesting is too deep")
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str) or any(0xD800 <= ord(character) <= 0xDFFF for character in key):
                raise HouseholdError("request contains invalid Unicode")
            validate_request_value(child, depth + 1)
    elif isinstance(value, list):
        for child in value:
            validate_request_value(child, depth + 1)
    elif isinstance(value, str):
        if any(0xD800 <= ord(character) <= 0xDFFF for character in value):
            raise HouseholdError("request contains invalid Unicode")
    elif isinstance(value, float) and not math.isfinite(value):
        raise HouseholdError("request numbers must be finite")
    elif not isinstance(value, (int, float, bool, type(None))):
        raise HouseholdError("request contains an unsupported value")

def expired_awaiting_confirmation(value: Any, instant: datetime | None = None) -> bool:
    return review_expired(value, instant)

def scheduled_occurrence(schedule: Mapping[str, Any], current: datetime) -> str:
    weekday = SCHEDULE_WEEKDAYS.get(str(schedule.get("weekday") or "").casefold())
    clock = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", str(schedule.get("time") or ""))
    try:
        zone = ZoneInfo(str(schedule.get("timezone") or ""))
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise HouseholdError("schedule timezone is invalid") from exc
    if weekday is None or clock is None:
        raise HouseholdError("schedule weekday or time is invalid")
    local = current.astimezone(zone)
    # Anchor the key to the scheduled local date, even just after midnight.
    # Count elapsed minutes in UTC. Each real occurrence of a repeated clock
    # time shares one weekly key. A missing spring-forward time never fires.
    day = local.date() - timedelta(days=(local.weekday() - weekday) % 7)
    due = datetime(day.year, day.month, day.day, int(clock[1]), int(clock[2]), tzinfo=zone)
    def admitted(fold):
        instant = due.replace(fold=fold).astimezone(timezone.utc)
        return (instant.astimezone(zone) == due
                and timedelta(0) <= current.astimezone(timezone.utc) - instant < timedelta(minutes=30))
    if not any(admitted(fold) for fold in (0, 1)):
        raise HouseholdError("auto-checkout is not in its configured 30-minute schedule window")
    iso = due.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"

def scheduler_settings_digest(schedule: Mapping[str, Any]) -> str:
    """Effective weekly settings, independent of native registration metadata."""
    return hashlib.sha256(canonical({key: schedule.get(key) for key in (
        "enabled", "weekday", "time", "timezone", "mode", "delivery",
        "maximum_total", "auto_checkout",
    )}).encode()).hexdigest()

def meny_login_lost(error: BaseException) -> bool:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if "MENY login is required" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False

def menu_email_period(menu: Mapping[str, Any]) -> str:
    import menu_planning as mp
    if mp.relative(menu):
        return "relative"
    try:
        return validate_week(menu.get("week"))
    except RecipeError as exc:
        raise HouseholdError("email menu needs a valid ISO week") from exc

def menu_delivery_title(menu: Mapping[str, Any]) -> str:
    """Presentation only: purchase identity remains the exact menu/order reference."""
    english = str(menu.get("output_language") or "").split("-")[0] == "en"
    title = "Menu and recipes" if english else "Meny og oppskrifter"
    delivery = menu.get("delivery_date")
    if isinstance(delivery, str):
        try:
            day = date.fromisoformat(delivery)
            months = ("January February March April May June July August September October November December" if english else
                      "januar februar mars april mai juni juli august september oktober november desember").split()
            return f"{title} – {'delivery' if english else 'levering'} {day.day}. {months[day.month - 1]} {day.year}"
        except ValueError:
            pass
    label = menu.get("title") or menu.get("name")
    if isinstance(label, str) and label.strip():
        return title + " – " + " ".join(label.split())[:200]
    dates = []
    for slot in menu.get("slots", []):
        try:
            dates.append(date.fromisoformat(slot["date"]))
        except (KeyError, TypeError, ValueError):
            continue
    if dates:
        first, last = min(dates).isoformat(), max(dates).isoformat()
        return title + " – " + (first if first == last else first + " – " + last)
    return title


def safe_order_id(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value) is None:
        raise HouseholdError("order_id must be a bounded safe provider identifier")
    return value

def bounded_limit(value: Any, *, default: int, maximum: int = 100) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
        raise HouseholdError(f"limit must be an integer from one to {maximum}")
    return value

def require_provider_identity(value: Any, expected_order_id: str, *, tracking: bool = False) -> None:
    if not isinstance(value, Mapping):
        raise HouseholdError("provider returned no exact order identity")
    primary = ("order_id", "orderNumber", "order_number") if tracking else ("orderNumber", "order_number")
    candidates = [str(value.get(key)) for key in primary if value.get(key) is not None and value.get(key) != ""]
    if not candidates and value.get("id") is not None and value.get("id") != "":
        candidates = [str(value["id"])]
    if not candidates or any(candidate != expected_order_id for candidate in candidates):
        raise HouseholdError("provider response does not match the requested order")
    for candidate in candidates:
        safe_order_id(candidate)


def _unused_cancellation_token(state, token, order_id):
    return (isinstance(token, str) and bool(token) and token not in state.get("protected_results", {})
            and not any(request.get("kind") != "cancellation" or request.get("target_id") != order_id
                        or "result" in request or "completed_at" in request
                        for request in state.get("protected_requests", {}).values()
                        if isinstance(request, Mapping) and request.get("confirmation_id") == token))


def unbound_cancellation_review(state: Mapping[str, Any]) -> bool:
    """Recognize the exact unbound journal written by cancel_prepare."""
    review = state.get("pending_cancellation")
    if (not isinstance(review, Mapping) or review.get("status") != "awaiting_confirmation"
            or set(review) != {"status", "order_id", "confirmation_id", "before", "browser", "expires_at"}
            or state.get("order_change")):
        return False
    token, order_id = review["confirmation_id"], review["order_id"]
    if (not _unused_cancellation_token(state, token, order_id)
            or not isinstance(review["before"], Mapping)
            or not isinstance(review["browser"], Mapping) or review["browser"].get("available") is not True):
        return False
    checkout = state.get("pending_checkout")
    if checkout is not None and (not isinstance(checkout, Mapping) or not checkout.get("confirmation_id")
            or checkout.get("order_change") or checkout.get("recovery")
            or token == checkout["confirmation_id"] or order_id == checkout.get("unpaid_order_id")):
        return False
    try:
        require_provider_identity(review["before"].get("order"), order_id)
        require_provider_identity(review["before"].get("tracking"), order_id, tracking=True)
        return datetime.fromisoformat(review["expires_at"]).tzinfo is not None
    except (HouseholdError, ValueError, TypeError):
        return False


def independent_cancellation_review(state: Mapping[str, Any]) -> bool:
    """Only a plain, unsubmitted preview can yield to a new checkout."""
    return state.get("pending_checkout") is not None and unbound_cancellation_review(state)


def expired_bound_cancellation_review(state: Mapping[str, Any], instant: datetime) -> bool:
    """Recognize only an elapsed Oda preview for the unchanged current checkout."""
    review = state.get("pending_cancellation")
    checkout = state.get("pending_checkout")
    if (state.get("provider") != "oda" or not isinstance(checkout, Mapping)
            or checkout.get("status") not in UNRESOLVED_CHECKOUT_STATUSES
            or checkout.get("automatic_checkout") or checkout.get("candidate_binding_ambiguous")
            or not isinstance(checkout.get("confirmation_id"), str) or not checkout["confirmation_id"]
            or not can_discard_expired_review(review, instant)):
        return False
    change = checkout.get("order_change")
    fields = {"status", "order_id", "confirmation_id", "before", "browser", "expires_at",
              "checkout_confirmation_id", "checkout_digest"}
    if change:
        fields.add("order_change_digest")
    if set(review) != fields or canonical(change) != canonical(state.get("order_change")):
        return False
    attempt = current_review(checkout)
    token, order_id = review["confirmation_id"], review["order_id"]
    if (not _unused_cancellation_token(state, token, order_id)
            or token in (checkout.get("confirmation_id"), attempt.get("confirmation_id"))
            or not isinstance(review["checkout_confirmation_id"], str) or not review["checkout_confirmation_id"]
            or review["checkout_confirmation_id"] != attempt.get("confirmation_id")
            or review["checkout_digest"] != hashlib.sha256(canonical(checkout).encode()).hexdigest()
            or checkout.get("recovery") is not None and (attempt is checkout or attempt.get("order_id") != order_id)
            or checkout.get("unpaid_order_id") not in ((None, order_id) if change else (order_id,))):
        return False
    before, browser = review["before"], review["browser"]
    if (not isinstance(before, Mapping) or set(before) != {"order", "tracking"}
            or not isinstance(browser, Mapping) or set(browser) != {"available", "binding", "consequence"}
            or browser["available"] is not True):
        return False
    try:
        require_provider_identity(before["order"], order_id)
        require_provider_identity(before["tracking"], order_id, tracking=True)
        if change:
            if (change["order_id"] != order_id or change.get("kind") not in {None, "addition"}
                    or change.get("delivery_only") or change.get("requested_delivery")
                    or review["order_change_digest"] != hashlib.sha256(canonical(change).encode()).hexdigest()):
                return False
            binding = change["binding"]
        else:
            binding = {"account_reference_digest": checkout["browser_review"]["account_reference_digest"],
                       "receipt_address": checkout["summary"]["delivery"]["address"]}
        return require_order_binding(browser["binding"]) == binding
    except (HouseholdError, KeyError, TypeError):
        return False


def email_job_provider(value: Mapping[str, Any]) -> str | None:
    provider = value.get("provider")
    return provider if isinstance(provider, str) and provider in {"oda", "meny", "mathem"} else None

def email_automation_key(provider: str, order_id: str) -> str:
    if provider not in {"oda", "meny", "mathem"}:
        raise HouseholdError("email provider is invalid")
    order_id = safe_order_id(order_id)
    return f"meal-concierge-email-{hashlib.sha256(f'{provider}:{order_id}'.encode()).hexdigest()[:16]}"

def email_automation_prompt(provider: str, order_id: str, delivery_date: str, automation_key: str) -> str:
    if provider not in {"oda", "meny", "mathem"}:
        raise HouseholdError("email provider is invalid")
    order_id = safe_order_id(order_id)
    try:
        if date.fromisoformat(delivery_date).isoformat() != delivery_date:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise HouseholdError("delivery_date must be a canonical ISO date") from exc
    if re.fullmatch(r"meal-concierge-email-[a-f0-9]{16}", automation_key) is None:
        raise HouseholdError("email automation key is invalid")
    return (
        f"Opprett eller oppdater den ene automatiseringen {automation_key}. På {delivery_date}: "
        f"kall meal_concierge_email action=due provider={provider} for ordre {order_id}. "
        f"Hvis claim=true, kall begin_send provider={provider} med returnert claim_token rett før senderen. Bare hvis dispatch=true, "
        "send nøyaktig returnert recipient, subject og HTML én gang. Etter vellykket sending: kall mark_sent "
        f"provider={provider} for samme ordre {order_id} med returnert claim_token. Ved en uttrykkelig definitiv sendefeil "
        f"kan samme token frigis med action=release provider={provider}; ikke frigi ved timeout eller usikkert resultat."
    )

def email_automation_ack(provider: str, order_id: str, delivery_date: str, automation_key: str) -> dict[str, Any]:
    prompt = email_automation_prompt(provider, order_id, delivery_date, automation_key)
    return {
        "action": "ack_automation", "order_id": order_id, "delivery_date": delivery_date,
        "provider": provider,
        "automation_key": automation_key, "automation_digest": hashlib.sha256(prompt.encode()).hexdigest(),
        "protocol": EMAIL_AUTOMATION_PROTOCOL,
    }

def menu_digest(menu: Mapping[str, Any]) -> str:
    value = deepcopy(dict(menu))
    for key in ("menu_id", "revision", "digest", "phase", "order_id"):
        value.pop(key, None)
    import hashlib
    return hashlib.sha256(canonical(value).encode()).hexdigest()

def meal_type_label(value: Any, language: str | None = None) -> str:
    if str(language or "").split("-")[0] == "en":
        return str(value or "").replace("_", " ").capitalize()
    return {"breakfast": "Frokost", "brunch": "Brunsj", "lunch": "Lunsj", "dinner": "Middag",
            "starter": "Forrett", "side": "Tilbehør", "dessert": "Dessert", "snack": "Mellommåltid",
            "baking": "Bakst", "bread": "Brød", "drink": "Drikke", "sauce": "Saus",
            "dressing": "Dressing", "condiment": "Smakstilsetning", "preserve": "Konservering"}.get(str(value or ""), str(value or ""))


def format_portions(value: Any) -> str:
    try:
        return quantity_text(value)
    except ValueError:
        # Legacy schedules can contain free-text portion descriptions.
        return str(value or "")


def menu_email_html(menu: Mapping[str, Any], *, test: bool = False, image_cids: Mapping[str, str] | None = None,
                    show_estimate_labels: bool = True, omission_warnings: list[str] | None = None) -> str:
    from recipe_languages import display_recipe
    english = str(menu.get("output_language") or "").split("-")[0] == "en"
    def tr(no, en):
        return en if english else no
    escape = lambda value: html.escape(str(value or ""))

    def display_date(value: Any) -> str:
        if type(value) is int:
            return f"{tr('Dag', 'Day')} {value}"
        try:
            parsed = date.fromisoformat(str(value))
        except (ValueError, TypeError):
            return str(value or "")
        weekdays = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday") if english else ("Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag")
        months = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December") if english else ("januar", "februar", "mars", "april", "mai", "juni", "juli", "august", "september", "oktober", "november", "desember")
        return f"{weekdays[parsed.weekday()]} {parsed.day}{'' if english else '.'} {months[parsed.month - 1]} {parsed.year}"

    def ingredients(values: Any) -> str:
        from recipe_quantities import display_amount
        parts = []
        for value in values if isinstance(values, list) else []:
            if isinstance(value, Mapping):
                amount = (display_amount(value.get("quantity"), value.get("unit"), "en" if english else "nb")
                          or str(value.get("amount") or "").strip())
                item = str(value.get("display_item") or value.get("item") or value.get("name") or "").strip()
                raw = str(value.get("raw") or "").strip()
                if "display_item" in value:
                    raw = item
                display_notes = value.get("display_notes", value.get("notes") if amount else None)
                if display_notes and not amount:
                    item += " (" + str(display_notes) + ")"
                    raw += " (" + str(display_notes) + ")"
                text = " ".join(part for part in (amount, item) if part) if amount else raw or item
                estimates = [e for evidence in value.get("evidence", {}).values() for e in evidence_inputs(evidence) if e.get("basis") == "estimate"]
                if estimates and show_estimate_labels:
                    if all(e.get("acceptance") for e in estimates):
                        text += tr(' (godkjent anslag)', ' (accepted estimate)')
                    elif all(e.get("acceptance") or e.get("project_review") for e in estimates):
                        text += tr(' (anslag fra Meal Concierge)', ' (Meal Concierge estimate)')
                    else:
                        text += tr(' (anslag)', ' (estimate)')
                if amount and display_notes:
                    text += " (" + str(display_notes) + ")"
            else:
                text = str(value).strip()
            if text:
                parts.append(f"<li>{escape(text)}</li>")
        return "".join(parts)

    def steps(values: Any) -> str:
        if not isinstance(values, list):
            return ""
        return "".join(f"<li>{escape(value)}</li>" for value in values if str(value).strip())

    def source(value: Mapping[str, Any]) -> str:
        metadata = value.get("source") if isinstance(value.get("source"), Mapping) else {}
        try:
            url = normalize_source_url(metadata.get("url"))
        except RecipeError:
            url = None
        publisher = str(metadata.get("publisher") or "").strip()
        if not publisher:
            publisher = {
                "host_web_transcript": tr("Nettside lest av verten", "Page read by the host"),
                "pasted_text": tr("Innsendt oppskrift", "Supplied recipe"),
                "user": tr("Innsendt oppskrift", "Supplied recipe"),
                "generated": tr("Generert oppskrift", "Generated recipe"),
                "oda": "Oda",
            }.get(metadata.get("kind"), "")
        source_title = str(metadata.get("title") or value.get("name") or "").strip()
        relationship = str(metadata.get("relationship") or "unknown").casefold()
        labels = {
            "adapted": tr('Tilpasset', 'Adapted'),
            "inspired_by": tr('Inspirert av', 'Inspired by'),
            "generated": tr('Generert oppskrift', 'Generated recipe'),
            "user_supplied": tr('Innsendt oppskrift', 'Supplied recipe'),
            "original": tr('Kilde', 'Source'),
            "unknown": tr('Kilde', 'Source'),
        }
        label = labels.get(relationship, tr('Kilde', 'Source'))
        text = " – ".join(part for part in (publisher, source_title if (metadata.get("publisher") or metadata.get("title")) and source_title.casefold() != publisher.casefold() else "") if part)
        if not text:
            text = urlsplit(url).hostname if url else tr("Kilde ikke registrert", "Source not recorded")
        if relationship == "user_supplied" and publisher.casefold() in {"unknown", "user", "bruker"}:
            text = tr('Innsendt oppskrift', 'Supplied recipe')
        rendered = f'<a href="{escape(url)}">{escape(text)}</a>' if url else escape(text)
        rights = value.get("rights") if isinstance(value.get("rights"), Mapping) else {}
        snapshot = value.get("external_snapshot") if isinstance(value.get("external_snapshot"), Mapping) else {}
        credit = rights.get("credit")
        license_name = str(rights.get("license") or "").strip()
        try:
            license_url = normalize_source_url(rights.get("license_url"))
        except RecipeError:
            license_url = None
        try:
            permanent_url = normalize_source_url(snapshot.get("permanent_url"))
        except RecipeError:
            permanent_url = None
        details = []
        from recipes import recipe_source_provider
        try:
            provider = recipe_source_provider(value)
        except RecipeError:
            provider = None
            details.append(tr('Kildens butikktilknytning er uklar; historisk oppskrift beholdes.', 'The source store binding is unclear; the historical recipe is retained.'))
        if provider:
            details.append(tr("Privat oppskrift fra {store}; nye menyer og innkjøp krever denne butikken.", "Private recipe from {store}; new menus and shopping require this store.").format(store=provider.upper()))
        if metadata.get("author"):
            details.append(escape(metadata["author"]))
        original = metadata.get("original")
        if isinstance(original, Mapping):
            from recipes import normalize_attribution_url
            try:
                original_url = normalize_attribution_url(original.get("url"))
            except RecipeError:
                original_url = None
            original_credit = " – ".join(str(original[key]) for key in ("publisher", "author", "title") if original.get(key)) or original_url
            if original_credit:
                details.append(tr('Opprinnelig kilde: ', 'Original source: ') + (f'<a href="{escape(original_url)}">{escape(original_credit)}</a>' if original_url else escape(original_credit)))
        if credit:
            details.append(escape(credit))
        if license_name:
            details.append(
                f'<a href="{escape(license_url)}">{escape(license_name)}</a>'
                if license_url else escape(license_name)
            )
        if permanent_url:
            details.append(f'<a href="{escape(permanent_url)}">{tr("Frosset kilderevisjon", "Frozen source revision")}</a>')
        if snapshot.get("changes"):
            details.append(tr("Endringer: ", "Changes (source language): ") + escape(snapshot["changes"]))
        suffix = f". {' · '.join(details)}" if details else ""
        return f'<p style="font-size:14px;color:#52645c"><strong>{escape(label)}:</strong> {rendered}{suffix}</p>'

    def cover(value: Mapping[str, Any]) -> str:
        image = value.get("image")
        if not isinstance(image, Mapping):
            return ""
        from recipes import normalize_attribution_url
        details = []
        for field in ("creator", "credit", "changes"):
            if image.get(field):
                label = tr('Endringer: ', 'Changes: ') if field == "changes" else ""
                details.append(label + escape(image[field]))
        for field, label in (("source_url", tr('Bildekilde', 'Image source')), ("license_url", image.get("license") or tr('Bildelisens', 'Image license'))):
            try:
                url = normalize_attribution_url(image.get(field))
            except RecipeError:
                url = None
            if url:
                details.append(f'<a href="{escape(url)}">{escape(label)}</a>')
            elif field == "license_url" and image.get("license"):
                details.append(escape(image["license"]))
        cid = (image_cids or {}).get(image.get("asset_id"))
        rendered = ""
        if isinstance(cid, str) and re.fullmatch(r"recipe-[0-9a-f]{64}@meal-concierge\.local", cid):
            rendered = f'<img src="cid:{cid}" alt="{escape(image.get("alt") or value.get("name"))}" style="max-width:100%;height:auto">'
        if details:
            rendered += tr('<p><strong>Bilde:</strong> ', '<p><strong>Image:</strong> ') + " · ".join(details) + "</p>"
        return rendered

    title = menu_delivery_title(menu)
    parts = [
        tr('<!doctype html><html lang="no"><head><meta charset="utf-8">', '<!doctype html><html lang="en"><head><meta charset="utf-8">'),
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{escape(title)}</title>",
        "<style>body{font-family:Arial,sans-serif}h1,h2{color:#173f35}li{margin:6px 0}.test{background:#fff4ce;border:1px solid #e0b400;border-radius:6px;padding:10px}</style>",
        '</head><body style="margin:0;background:#f3f6f2;color:#243b32;font-family:Arial,sans-serif;line-height:1.65"><div style="max-width:700px;margin:24px auto;background:#ffffff;padding:28px 24px">',
        tr('<p class="test"><strong>TEST:</strong> Denne testmailen endrer ikke den planlagte utsendingen.</p>', '<p class="test"><strong>TEST:</strong> This test email does not change the scheduled delivery.</p>') if test else "",
        f'<p style="font-size:12px;letter-spacing:2px;color:#587364">MEAL CONCIERGE</p><h1 style="font-size:30px;line-height:1.2;color:#173f35;margin:8px 0 28px">{escape(title)}</h1>',
    ]
    import menu_planning as mp
    slots = menu.get("slots") or []
    schedule = menu.get("schedule") or []
    if slots:
        parts.append(tr('<h2>Ukeplan</h2>', '<h2>Weekly schedule</h2>'))
        days = {}
        for slot in sorted(slots, key=mp.slot_day):
            days.setdefault(mp.slot_day(slot), []).append(slot)
        for day, day_slots in days.items():
            parts.append(f'<div style="border-left:3px solid #8aab95;padding:4px 16px;margin:16px 0"><p style="margin:0"><strong>{escape(display_date(day))}</strong></p><ul style="margin:6px 0;padding-left:20px">')
            for slot in day_slots:
                recipe = mp.recipe_for_slot(menu, slot, allow_stale=True)
                if menu.get("output_language"):
                    recipe = display_recipe(recipe, menu["output_language"])
                name = recipe.get("name", "")
                if slot.get("kind") == "leftover":
                    name += tr(" (rester)", " (leftovers)")
                label = meal_type_label(slot.get("meal_type"), menu.get("output_language"))
                portions = format_portions(slot.get("portions"))
                suffix = f" · {portions}{tr(' porsjoner', ' servings')}" if portions else ""
                parts.append(f"<li>{escape(label)}: {escape(name)}{escape(suffix)}</li>")
            parts.append("</ul></div>")
    elif isinstance(schedule, list) and schedule:
        parts.append(tr('<h2>Ukeplan</h2><ul>', '<h2>Weekly schedule</h2><ul>'))
        for item in schedule:
            if isinstance(item, Mapping):
                day = escape(display_date(item.get("day")))
                meal = escape(item.get("meal") or item.get("action"))
                meal_type = escape(meal_type_label(item.get("meal_type"), menu.get("output_language")))
                if meal_type:
                    meal = f"{meal_type}: {meal}"
                portions = escape(format_portions(item.get("portions")))
                suffix = f" ({portions}{tr(' porsjoner', ' servings')})" if portions else ""
                parts.append(f"<li><strong>{day}</strong>: {meal}{suffix}</li>")
        parts.append("</ul>")
    from batch_planning import sources, fraction
    from recipes import scale_recipe
    def batch_guidance(batch):
        guidance = batch.get('storage') or {}
        method = {'refrigerated': tr('Oppbevares i kjøleskap.', 'Keep refrigerated.'), 'frozen': tr('Oppbevares fryst.', 'Keep frozen.')}.get(guidance.get('method'))
        if method:
            details = [method]
            if guidance.get('max_interval_days'):
                details.append(tr("Planlagt oppbevaring: høyst {days} dager.", "Planned storage: at most {days} days.").format(days=guidance["max_interval_days"]))
            if guidance.get('use_by_date'):
                details.append(tr("Bruk innen {date}.", "Use by {date}.").format(date=display_date(guidance["use_by_date"])))
            if guidance.get('basis'):
                details.append(guidance['basis'])
            return ' '.join(details), guidance.get('reheating') or ''
        if guidance.get('basis') == 'unknown':
            return (tr('Holdbarheten for denne retten er ikke fastslått. Følg oppskriftens råd om avkjøling, oppbevaring og oppvarming.', 'The storage life of this dish has not been established. Follow the recipe guidance for cooling, storage and reheating.'),
                    guidance.get('reheating') or '')
        return guidance.get('storage') or '', guidance.get('reheating') or ''

    cooking_batches = {}
    for batch in sources(menu):
        source_slot = next((slot for slot in menu.get('slots', []) if slot['slot_id'] == batch['source_slot_id']), {})
        cooking_batches.setdefault(source_slot.get('slot_id'), []).append((batch, mp.slot_day(source_slot)))
    for heading, recipes in ((tr('Middager', 'Main dishes'), menu.get("dishes")), (tr('Salater', 'Salads'), menu.get("salads"))):
        if not isinstance(recipes, list) or not recipes:
            continue
        parts.append(f"<h2>{heading}</h2>")
        cooking_recipes = []
        for recipe in recipes:
            if not isinstance(recipe, Mapping):
                continue
            batches = cooking_batches.get(recipe.get('preparation_slot_id'), [])
            if not batches and recipe.get('preparation_slot_id') is None and menu.get('slots'):
                batches = [item for slot_id, values in cooking_batches.items()
                           if mp.recipe_for_slot(menu, mp.slot_by_id(menu, slot_id), allow_stale=True) is recipe for item in values]
            if not batches:
                cooking_recipes.append((recipe, '', None))
            for batch, cooking_date in batches:
                try:
                    cooked = scale_recipe(recipe, float(fraction(batch['prepared_portions'])))
                    if not cooked['readiness']['scaling_ready']:
                        raise RecipeError('batch recipe has unscalable quantities')
                    label = tr("Tilbered {portions} porsjoner {date}. Mengdene nedenfor gjelder hele tilberedningen.", "Prepare {portions} servings on {date}. The quantities below cover the whole batch.").format(portions=format_portions(batch["prepared_portions"]), date=display_date(cooking_date))
                except RecipeError:
                    cooked = recipe
                    label = tr("Grunnoppskrift for {base} porsjoner. Planen krever {target} porsjoner {date}, men kildegrunnlaget kan ikke skaleres automatisk.", "Base recipe for {base} servings. The plan requires {target} servings on {date}, but source quantities cannot be scaled automatically.").format(base=format_portions(recipe.get("portions")), target=format_portions(batch["prepared_portions"]), date=display_date(cooking_date))
                cooking_recipes.append((cooked, label, batch))
        for recipe, cooking_label, batch in cooking_recipes:
            omissions = []
            if omission_warnings is not None:
                if (recipe.get("rights") or {}).get("storage") == "link_only":
                    omissions.append(tr("Kilden tillater bare lenke; full oppskrift er ikke tilgjengelig her.",
                                        "Only a link to the source is available for this recipe."))
                else:
                    if not recipe.get("ingredients"):
                        omissions.append(tr("Ingredienser mangler i kilden.", "The source has no ingredient list."))
                    if not recipe.get("steps"):
                        omissions.append(tr("Fremgangsmåte mangler i kilden.", "The source has no instructions."))
                omission_warnings.extend(omissions)
            if menu.get("output_language"):
                recipe = display_recipe(recipe, menu["output_language"])
            content_language = (recipe.get("presentation") or {}).get("resolved_language") or recipe.get("language")
            lang = ""
            if (isinstance(content_language, str) and re.fullmatch(r"[a-z]{2,3}(?:-[A-Z]{2})?", content_language)
                    and content_language.split("-")[0] not in ({"en"} if english else {"no", "nb"})):
                lang = f' lang="{content_language}"'
            batch_storage, batch_reheating = batch_guidance(batch) if batch else ('', '')
            portions_text = f"{format_portions(recipe['portions'])}{tr(' porsjoner', ' servings')}" if recipe.get("portions") else tr('Antall personporsjoner er ukjent', 'Number of servings is unknown')
            if recipe.get("original_batch"):
                portions_text = tr("Én oppskriftsmengde", "One original batch") + " — " + portions_text
            fallback = (recipe.get("presentation") or {}).get("fallback")
            if fallback:
                portions_text += " — " + tr("Ønsket språk er ikke tilgjengelig; viser ", "Requested language unavailable; showing ") + recipe['presentation']['resolved_language']
            portion_evidence = recipe.get("portions_evidence") or {}
            if portion_evidence.get("basis") == "estimate" and show_estimate_labels:
                if portion_evidence.get("acceptance"):
                    portions_text += tr(' (godkjent anslag)', ' (accepted estimate)')
                elif portion_evidence.get("project_review"):
                    portions_text += tr(' (anslag fra Meal Concierge)', ' (Meal Concierge estimate)')
                else:
                    portions_text += tr(' (anslag)', ' (estimate)')
                if portion_evidence.get("assumptions"):
                    portions_text += tr(": ", " (evidence, original language): ") + portion_evidence["assumptions"]
            source_yield = recipe.get("yield") or {}
            current_yield = ""
            if source_yield.get("scalable") is True:
                current_yield = quantity_text(source_yield["quantity"]) + " " + source_yield["unit"]
                estimates = [e for evidence in source_yield.get("evidence", {}).values()
                             for e in evidence_inputs(evidence) if e.get("basis") == "estimate"]
                if estimates and show_estimate_labels:
                    if all(e.get("acceptance") for e in estimates):
                        current_yield += tr(' (godkjent anslag)', ' (accepted estimate)')
                    elif all(e.get("acceptance") or e.get("project_review") for e in estimates):
                        current_yield += tr(' (anslag fra Meal Concierge)', ' (Meal Concierge estimate)')
                    else:
                        current_yield += tr(' (anslag)', ' (estimate)')
            parts.extend([
                '<section class="recipe"><div style="border-top:2px solid #d7e4df;padding-top:20px;margin-top:28px">',
                f"<h2{lang} style=\"font-size:24px;line-height:1.3;color:#173f35\">{escape(recipe.get('name'))}</h2>",
                source(recipe),
                cover(recipe),
                f"<p><strong>{escape(cooking_label)}</strong></p>" if cooking_label else "",
                f"<p>{escape(portions_text)}</p>",
                f"<p>{tr('Utbytte for disse porsjonene:', 'Yield for these servings:')} {escape(current_yield)}</p>" if current_yield else "",
                f"<p>{tr('Kildens utbytte:', 'Source yield:')} {escape(source_yield['original_text'])}</p>" if source_yield.get("original_text") else "",
                tr('<h3>Ingredienser</h3>', '<h3>Ingredients</h3>') + f'<ul{lang}>' if (recipe.get("rights") or {}).get("storage") != "link_only" else "",
                ingredients(recipe.get("ingredients")) if (recipe.get("rights") or {}).get("storage") != "link_only" else "",
                tr('</ul><h3>Fremgangsmåte</h3>', '</ul><h3>Method</h3>') + f'<ol{lang}>' if (recipe.get("rights") or {}).get("storage") != "link_only" else "",
                steps(recipe.get("steps")) if (recipe.get("rights") or {}).get("storage") != "link_only" else "",
                "</ol>" if (recipe.get("rights") or {}).get("storage") != "link_only" else "",
                f"<p{lang}>{escape(recipe.get('notes')).replace(chr(10), '<br>')}</p>" if recipe.get("notes") else "",
                *(f"<p>{escape(notice)}</p>" for notice in omissions),
                f"<p><strong>{tr('Oppbevaring for denne ukens batch:', 'Storage for this batch:')}</strong> {escape(batch_storage)}</p>" if batch_storage else
                f"<p><strong>{tr('Lagring:', 'Storage:')}</strong> {escape(recipe.get('storage'))}</p>" if recipe.get("storage") else "",
                f"<p><strong>{tr('Oppvarming for denne ukens batch:', 'Reheating for this batch:')}</strong> {escape(batch_reheating)}</p>" if batch_reheating else
                f"<p><strong>{tr('Oppvarming:', 'Reheating:')}</strong> {escape(recipe.get('reheating'))}</p>" if recipe.get("reheating") else "",
                "</div></section>",
            ])
    parts.append("</div></body></html>")
    return "".join(parts)

def delivery_matches(
    preference: Mapping[str, Any],
    delivery: Mapping[str, Any] | None,
    *,
    timezone_name: str = "Europe/Oslo",
) -> bool:
    if not delivery:
        return False
    candidate = delivery.get("slot") if isinstance(delivery.get("slot"), Mapping) else delivery
    try:
        slot = validate_delivery_slot(candidate)
        zone = ZoneInfo(timezone_name)
        start_at = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")).astimezone(zone)
        end_at = datetime.fromisoformat(slot["end_at"].replace("Z", "+00:00")).astimezone(zone)
    except (HouseholdError, ValueError, ZoneInfoNotFoundError):
        return False
    weekday = str(preference.get("weekday") or "").casefold()
    if weekday and start_at.weekday() != SCHEDULE_WEEKDAYS.get(weekday):
        return False
    latest = str(preference.get("latest_end") or "")
    if latest and (end_at.date() != start_at.date()
                   or end_at.strftime("%H:%M:%S.%f") > latest + ":00.000000"):
        return False
    return True

def validate_schedule(schedule: Mapping[str, Any], provider: str) -> float | None:
    if not isinstance(schedule.get("enabled"), bool) or not isinstance(schedule.get("auto_checkout"), bool):
        raise HouseholdError("schedule enabled and auto_checkout must be true or false")
    if str(schedule.get("mode") or "") not in {"draft", "cart_ready", "auto_checkout"}:
        raise HouseholdError("schedule mode is invalid")
    weekday = str(schedule.get("weekday") or "").casefold()
    if weekday not in SCHEDULE_WEEKDAYS:
        raise HouseholdError("schedule weekday is invalid")
    if re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(schedule.get("time") or "")) is None:
        raise HouseholdError("schedule time is invalid")
    try:
        ZoneInfo(str(schedule.get("timezone") or ""))
    except ZoneInfoNotFoundError as exc:
        raise HouseholdError("schedule timezone is invalid") from exc
    maximum = schedule.get("maximum_total")
    maximum_value = None
    if maximum is not None:
        try:
            maximum_value = float(maximum)
        except (TypeError, ValueError, OverflowError) as exc:
            raise HouseholdError("schedule maximum total must be a positive finite number") from exc
        if isinstance(maximum, bool) or not isinstance(maximum, (int, float)) or not math.isfinite(maximum_value) or maximum_value <= 0:
            raise HouseholdError("schedule maximum total must be a positive finite number")
    delivery = schedule.get("delivery")
    if not isinstance(delivery, Mapping) or not set(delivery).issubset({"weekday", "preferred_end", "latest_end", "strategy"}):
        raise HouseholdError("schedule delivery preference is invalid")
    if delivery.get("strategy") not in {"keep_selected", "cheapest"}:
        raise HouseholdError("schedule delivery strategy is invalid")
    delivery_weekday = str(delivery.get("weekday") or "").casefold()
    if delivery_weekday and delivery_weekday not in SCHEDULE_WEEKDAYS:
        raise HouseholdError("schedule delivery weekday is invalid")
    for key in ("preferred_end", "latest_end"):
        if delivery.get(key) is not None and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", str(delivery[key])) is None:
            raise HouseholdError(f"schedule delivery {key} is invalid")
    if schedule.get("auto_checkout"):
        if provider not in {"oda", "mathem"}:
            raise HouseholdError(f"{provider.upper()} supports cart_ready scheduling; checkout continues manually in the browser")
        if not (delivery_weekday or delivery.get("latest_end")):
            raise HouseholdError("auto-checkout requires a delivery weekday or latest end")
    return maximum_value

def _checkout_goods(source: Mapping[str, Any], key: str) -> dict[str, int] | None:
    """A receipt cannot inherit the cart reader's default quantity of one."""
    rows = source.get(key)
    if not isinstance(rows, list) or not rows:
        return None
    counts = {field: source[field] for field in ("count", "productQuantityCount")
              if field in source and not (key == "items" and field == "count" and source[field] is None)}
    try:
        lines = cart_contents({"items": rows, **counts}, require_quantities=True)["items"]
    except HouseholdError:
        return None
    quantities = {}
    for raw, line in zip(rows, lines, strict=True):
        product = raw.get("product", raw)
        identity, quantity = line["product_id"], line["quantity"]
        if (not isinstance(product, Mapping) or not identity or not identity[0].isalnum()
                or identity.strip() != identity or identity in quantities or not identity.strip("0")):
            return None
        # An outer line ID can differ from its product ID. All explicit product
        # references, including those on a nested product, must agree.
        identifiers = [identity, product.get("id", identity)]
        identifiers.extend(row[field] for row in (raw, product) for field in ("product_id", "productId") if field in row)
        if not _matching_ids(identifiers):
            return None
        if any(field in raw and (type(raw[field]) is not int or raw[field] != quantity)
               for field in ("uncreditedQuantity", "uncredited_quantity")):
            return None
        if any(str(raw.get(field)).lstrip().startswith("-") for field in ("price", "totalGrossAmount")):
            return None
        quantities[identity] = quantity
    return quantities


def order_matches_checkout(order: Mapping[str, Any], summary: Mapping[str, Any], *, provider: str = "oda") -> bool:
    if order.get("currency") != ("SEK" if provider == "mathem" else "NOK"):
        return False
    goods = _checkout_goods(order, "products")
    gross = order.get("grossAmount")
    total = money_cents(gross.replace(",", ".") if isinstance(gross, str) else gross)
    return (goods is not None and goods == _checkout_goods(summary, "items")
            and total is not None and total == money_cents(summary.get("total"))
            and order_delivery_matches_checkout(order, summary, provider=provider))


def order_proven_unrelated(order: Mapping[str, Any], summary: Mapping[str, Any], *, provider: str) -> bool:
    """Price drift, overlapping goods and incomplete evidence cannot eliminate a candidate."""
    delivery = summary.get("delivery")
    if isinstance(delivery, Mapping):
        bound = _bound_delivery_window(delivery, provider)
        observed = _receipt_delivery_window(order, provider)
        if bound and observed and observed[0] != bound[0]:
            return True
    goods = _checkout_goods(order, "products")
    expected = _checkout_goods(summary, "items")
    return goods is not None and expected is not None and goods.keys().isdisjoint(expected)


def order_history_consistent(listed, detail, provider):
    """Check shared evidence in both directions before accepting or dismissing a receipt."""
    if "products" in listed and _checkout_goods(listed, "products") != _checkout_goods(detail, "products"):
        return False
    for key in ("deliveryDate", "delivery_date"):
        if key in listed and listed[key] != detail.get("deliveryDate"):
            return False
    if "deliverySlotDisplay" in listed or "delivery_slot_display" in listed:
        current = _receipt_delivery_window(detail, provider)
        if not current or _receipt_delivery_window({**detail, **listed}, provider) != current:
            return False
    return True


def _delivery_signature(display: str, provider: str, iso_date: str = "") -> tuple[tuple[int, int], tuple[str, ...]] | None:
    date_keys: set[tuple[int, int]] = set()
    if iso_date:
        try:
            parsed = date.fromisoformat(iso_date)
        except ValueError:
            return None
        date_keys.add((parsed.month, parsed.day))
    for embedded in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", display):
        try:
            parsed = date.fromisoformat(embedded)
        except ValueError:
            return None
        date_keys.add((parsed.month, parsed.day))
    months = {
        "jan": 1, "januar": 1,
        "feb": 2, "februar": 2,
        "mar": 3, "mars": 3,
        "apr": 4, "april": 4,
        "mai": 5,
        "jun": 6, "juni": 6,
        "jul": 7, "juli": 7,
        "aug": 8, "august": 8,
        "sep": 9, "sept": 9, "september": 9,
        "okt": 10, "oktober": 10,
        "nov": 11, "november": 11,
        "des": 12, "desember": 12,
    }
    if provider == "mathem":
        months.update({"januari": 1, "februari": 2, "maj": 5, "augusti": 8, "dec": 12, "december": 12})
    date_pattern = r"\b(\d{1,2})(?:\.\s*|\s+(?=jan|feb|mar|apr|mai|maj|jun|jul|aug|sep|okt|nov|des|dec))([A-Za-zÆØÅæøå]+)"
    for match in re.finditer(date_pattern, display, re.IGNORECASE):
        month = months.get(match.group(2).casefold())
        if not month:
            return None
        try:
            date(2000, month, int(match.group(1)))
        except ValueError:
            return None
        date_keys.add((month, int(match.group(1))))
    if len(date_keys) != 1:
        return None
    date_key = next(iter(date_keys))
    explicit_times = tuple(re.findall(r"\b(?:[01]\d|2[0-3]):[0-5]\d(?=$|\s|[-–,])", display))
    compact_pattern = r"\bmellom\s+(?:kl\.?\s*)?([01]?\d|2[0-3])(?:[:.]([0-5]\d))?(?![:.]\d)\s+og\s+([01]?\d|2[0-3])(?:[:.]([0-5]\d))?(?![:.]\d)\b"
    if provider == "mathem":
        compact_pattern = compact_pattern.replace("mellom", "mellan").replace("og", "och")
    compact = re.search(compact_pattern, display, re.IGNORECASE)
    compact_times = None
    if compact:
        compact_times = (
            f"{int(compact.group(1)):02d}:{compact.group(2) or '00'}",
            f"{int(compact.group(3)):02d}:{compact.group(4) or '00'}",
        )
    if compact_times and explicit_times and explicit_times != compact_times:
        return None
    times = compact_times or explicit_times
    return (date_key, times) if date_key and len(times) == 2 else None


def _matching_ids(values):
    return (all(type(value) in (int, str) and str(value).strip() for value in values)
            and len({str(value) for value in values}) <= 1)


def _bound_delivery_window(delivery, provider):
    display = delivery.get("display")
    if not isinstance(display, str):
        return None
    try:
        slot = validate_delivery_slot(delivery.get("slot"))
        zone = ZoneInfo("Europe/Stockholm" if provider == "mathem" else "Europe/Oslo")
        start = datetime.fromisoformat(slot["start_at"].replace("Z", "+00:00")).astimezone(zone)
        end = datetime.fromisoformat(slot["end_at"].replace("Z", "+00:00")).astimezone(zone)
    except (HouseholdError, TypeError, ValueError, OverflowError):
        return None
    day = start.date()
    slot_ids = [slot["provider_slot_id"]]
    if delivery.get("slot_id") is not None:
        slot_ids.append(delivery["slot_id"])
    if (day != end.date() or delivery.get("date", day.isoformat()) != day.isoformat()
            or slot["slot_ref"] != f"{provider}:{day.isoformat()}:{slot['provider_slot_id']}"
            or not _matching_ids(slot_ids)):
        return None
    times = (start.strftime("%H:%M"), end.strftime("%H:%M"))
    signature = _delivery_signature(display, provider)
    if signature is None:
        normalized = " ".join(unicodedata.normalize("NFC", display).lower().split())
        relative = r"\bi\s?(?:dag|morgon)\b" if provider == "mathem" else r"\bi (?:dag|morgen)\b"
        if len(re.findall(relative, normalized)) != 1:
            return None
        signature = _delivery_signature(re.sub(relative, day.isoformat(), normalized), provider)
    if signature != ((day.month, day.day), times) or not _display_year_matches(display, day):
        return None
    return day, times


def _display_year_matches(display, day):
    return (all(value == day.isoformat() for value in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", display))
            and all(value == str(day.year) for value in re.findall(r"\b\d{1,2}\.?\s*[A-Za-zÆØÅæøå]+\.?\s+(\d{4})\b", display)))


def _receipt_delivery_window(order, provider):
    raw_date = order.get("deliveryDate")
    try:
        day = date.fromisoformat(raw_date)
    except (TypeError, ValueError):
        return None
    if day.isoformat() != raw_date or order.get("delivery_date", raw_date) != raw_date:
        return None
    displays = [order[key] for key in ("deliverySlotDisplay", "delivery_slot_display") if key in order]
    for key in ("deliverySlot", "delivery_slot"):
        slot = order.get(key)
        if isinstance(slot, Mapping):
            if any(slot[field] != raw_date for field in ("date", "deliveryDate", "delivery_date") if field in slot):
                return None
            displays.extend(slot[field] for field in ("name", "display") if field in slot)
    times = None
    for display in displays:
        if not isinstance(display, str) or not _display_year_matches(display, day):
            return None
        signature = _delivery_signature(display, provider, raw_date)
        if not signature or times is not None and signature[1] != times:
            return None
        times = signature[1]
    return day, times


def order_delivery_matches_checkout(order: Mapping[str, Any], summary: Mapping[str, Any], *, provider: str) -> bool:
    """Check the frozen slot, date, display and address independently of goods and price."""
    delivery = summary.get("delivery")
    if not isinstance(delivery, Mapping) or "deliverySlotDisplay" not in order:
        return False
    bound = _bound_delivery_window(delivery, provider)
    if not bound or bound != _receipt_delivery_window(order, provider):
        return False
    slots = [delivery["slot"]["provider_slot_id"]]
    slots.extend(order[key] for key in ("deliverySlotId", "delivery_slot_id", "slot_id") if key in order)
    for key in ("deliverySlot", "delivery_slot"):
        if isinstance(order.get(key), Mapping):
            slots.extend(order[key][field] for field in ("id", "slot_id") if field in order[key])
    address_ids = [source[key] for source in (order, delivery)
                   for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id") if key in source]
    addresses = [delivery.get("address")]
    for key in ("deliveryAddress", "delivery_address"):
        if key not in order:
            continue
        value = order[key]
        if isinstance(value, Mapping):
            if "id" in value:
                address_ids.append(value["id"])
            if not ({"address", "display"} & value.keys()):
                return False
            addresses.extend(value[field] for field in ("address", "display") if field in value)
        else:
            addresses.append(value)
    return (_matching_ids(slots) and _matching_ids(address_ids)
            and len(addresses) > 1 and all(isinstance(value, str) and value.strip() for value in addresses)
            and len({" ".join(unicodedata.normalize("NFC", value).casefold().split()) for value in addresses}) == 1)


def meny_display_day(value: Any) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    months = {
        "jan": 1, "januar": 1, "feb": 2, "februar": 2, "mar": 3, "mars": 3,
        "apr": 4, "april": 4, "mai": 5, "jun": 6, "juni": 6, "jul": 7,
        "juli": 7, "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "okt": 10, "oktober": 10, "nov": 11, "november": 11, "des": 12, "desember": 12,
    }
    dates = set()
    date_matches = list(re.finditer(r"\b(\d{1,2})\.\s*([A-Za-zÆØÅæøå]+)", value))
    for match in date_matches:
        month = months.get(match.group(2).casefold().rstrip("."))
        if not month:
            return None
        try:
            date(2000, month, int(match.group(1)))
        except ValueError:
            return None
        dates.add((month, int(match.group(1))))
    return next(iter(dates)) if len(dates) == 1 else None


def _meny_delivery_signature(value: Any) -> tuple[tuple[int, int], tuple[str, str]] | None:
    day = meny_display_day(value)
    if day is None:
        return None
    times = re.findall(r"\b(?:[01]\d|2[0-3]):[0-5]\d(?=$|\s|[-–,])", value)
    return (day, (times[0], times[1])) if len(times) == 2 else None


def _meny_lines(value: Any, *, require_product_id: bool = False) -> dict[str, int] | None:
    if not isinstance(value, list) or not value:
        return None
    result: dict[str, int] = {}
    identities: dict[str, str] = {}
    for item in value:
        if not isinstance(item, Mapping):
            return None
        identity = re.sub(r"\s+", " ", str(item.get("identity") or item.get("name") or "")).strip().casefold()
        quantity = item.get("quantity")
        if not identity or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            return None
        if require_product_id:
            product_id = str(item.get("product_id") or "")
            if not product_id or (identity in identities and identities[identity] != product_id):
                return None
            identities[identity] = product_id
        result[identity] = result.get(identity, 0) + quantity
    return result


def meny_checkout_duplicate_risk(
    order: Mapping[str, Any], summary: Mapping[str, Any],
) -> Literal["possible", "incomplete", "unrelated"]:
    """A duplicate warning only. Keep incomplete reads open for a later check of the same order."""
    delivery = summary.get("delivery")
    display = delivery.get("display") if isinstance(delivery, Mapping) else None
    observed = order.get("deliverySlotDisplay")
    expected_day, observed_day = meny_display_day(display), meny_display_day(observed)
    if not expected_day or not observed_day:
        return "incomplete"
    if expected_day != observed_day:
        return "unrelated"
    expected_slot = _meny_delivery_signature(display)
    observed_slot = _meny_delivery_signature(observed)
    if expected_slot and expected_slot == observed_slot:
        # Managed MENY exposes the window but no receipt address. Even the
        # entire set of goods can change through substitutions.
        return "possible"
    expected_lines = _meny_lines(summary.get("order_lines"), require_product_id=True)
    observed_lines = _meny_lines(order.get("products"))
    count = order.get("productQuantityCount")
    if expected_lines and observed_lines and not expected_lines.keys().isdisjoint(observed_lines):
        return "possible"
    if (not expected_slot or not observed_slot or not expected_lines or not observed_lines
            or type(count) is not int or count != sum(observed_lines.values())):
        return "incomplete"
    return "unrelated"


def meny_order_matches_checkout(order: Mapping[str, Any], summary: Mapping[str, Any]) -> bool:
    observed_total = money_cents(order.get("grossAmount"))
    if observed_total is None or observed_total != money_cents(summary.get("total")):
        return False

    expected_lines = _meny_lines(summary.get("order_lines"), require_product_id=True)
    observed_lines = _meny_lines(order.get("products"))
    count = order.get("productQuantityCount")
    delivery = summary.get("delivery")
    return (
        expected_lines is not None
        and observed_lines == expected_lines
        and not isinstance(count, bool)
        and isinstance(count, int)
        and count == summary.get("count")
        and isinstance(delivery, Mapping)
        and _meny_delivery_signature(order.get("deliverySlotDisplay")) is not None
        and _meny_delivery_signature(order.get("deliverySlotDisplay")) == _meny_delivery_signature(delivery.get("display"))
        and summary.get("payment") == "vipps"
    )

def oda_order_quantities(order: Mapping[str, Any]) -> dict[str, int] | None:
    products = order.get("products")
    if not isinstance(products, list):
        return None
    try:
        summary = cart_summary({"items": products, "total": order.get("grossAmount", 0)})
    except HouseholdError:
        return None
    result: dict[str, int] = {}
    for item in summary["items"]:
        product_id = item["product_id"]
        if not product_id:
            return None
        result[product_id] = result.get(product_id, 0) + item["quantity"]
    return result

def oda_order_delivery_identity(order: Mapping[str, Any], *, provider: str = "oda") -> tuple[tuple[str, Any], ...] | None:
    identity: list[tuple[str, Any]] = []
    for key in ("deliveryDate", "delivery_date"):
        if key in order:
            value = order.get(key)
            if not isinstance(value, str):
                return None
            try:
                canonical_date = date.fromisoformat(value).isoformat()
            except ValueError:
                return None
            if canonical_date != value:
                return None
            identity.append(("date", canonical_date))
            break
    for key in ("deliverySlotDisplay", "delivery_slot_display"):
        if key in order:
            signature = oda_delivery_signature(str(order.get(key) or ""), provider=provider)
            if signature is None:
                return None
            identity.append(("slot", signature))
            break
    for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id"):
        if key in order:
            value = order.get(key)
            if not isinstance(value, (str, int)) or isinstance(value, bool):
                return None
            identity.append(("address", str(value)))
            break
    kinds = {kind for kind, _value in identity}
    return tuple(identity) if {"date", "slot"}.issubset(kinds) else None

def oda_order_address_identity(order: Mapping[str, Any]) -> str | None:
    for key in ("deliveryAddressId", "delivery_address_id", "addressId", "address_id"):
        if key not in order:
            continue
        value = order.get(key)
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            return None
        normalized = str(value).strip()
        return normalized or None
    return None

def oda_order_matches_addition(before: Mapping[str, Any], after: Mapping[str, Any], additions: Mapping[str, Any], *, provider: str = "oda") -> bool:
    currency = "SEK" if provider == "mathem" else "NOK"
    if before.get("currency") != currency or after.get("currency") != currency:
        return False
    expected = oda_order_quantities(before)
    observed = oda_order_quantities(after)
    if expected is None or observed is None:
        return False
    before_delivery = oda_order_delivery_identity(before, provider=provider)
    after_delivery = oda_order_delivery_identity(after, provider=provider)
    if before_delivery is None or before_delivery != after_delivery:
        return False
    for item in additions.get("items", []):
        if not isinstance(item, Mapping) or not item.get("product_id") or not isinstance(item.get("quantity"), int):
            return False
        product_id = str(item["product_id"])
        expected[product_id] = expected.get(product_id, 0) + item["quantity"]
    cents = oda_addition_cents if provider == "oda" else money_cents
    try:
        before_total = cents(before.get("grossAmount"))
        added_total = cents(additions.get("total"))
        after_total = cents(after.get("grossAmount"))
    except HouseholdError:
        return False
    return (observed == expected and before_total is not None and added_total is not None
            and before_total + added_total == after_total)

def checkout_intent_signature(summary: Mapping[str, Any]) -> str | None:
    items = summary.get("items")
    if not isinstance(items, list):
        return None
    lines = []
    for item in items:
        if not isinstance(item, Mapping):
            return None
        product_id = str(item.get("product_id") or "")
        quantity = item.get("quantity")
        if not product_id or isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            return None
        lines.append((product_id, quantity))
    total = money_cents(summary.get("total"))
    if total is None:
        return None
    delivery = summary.get("delivery") if isinstance(summary.get("delivery"), Mapping) else {}
    identity = {
        "items": sorted(lines), "total_cents": total,
        "delivery": str(delivery.get("display") or ""), "address": str(delivery.get("address") or ""),
    }
    return hashlib.sha256(canonical(identity).encode()).hexdigest()
