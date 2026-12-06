"""Mathem saved-card checkout observations from a Dot's registered native browser."""
from copy import deepcopy
import hashlib
import re
import time
import unicodedata

from core import CancellationPreconditionError, HouseholdError, money_cents
from oda_browser import (CheckoutPreconditionError, MATHEM_CHECKOUT_AMOUNT_LABELS, MathemBrowser,
                         OdaCheckoutMismatchError, cancellation_delivery_matches, delivery_signature, oda_checkout_amount_minor,
                         require_order_binding)
from retail_mcp import RetailPreDispatchError
from service_common import canonical, require_provider_identity, safe_order_id


SITE = "https://www.mathem.se/se/"
ACCOUNT = SITE + "account/delivery/"
CHECKOUT = MathemBrowser.checkout_url
ADDRESS_LINK = re.compile(re.escape(ACCOUNT) + r"edit/([1-9][0-9]{0,18})/")
BANK_PAGE = re.compile(re.escape(SITE) + r"checkout/threeDS/\?paymentId=([1-9][0-9]{0,19})")

REVIEW_GUIDE = (
    "In the registered Mathem browser, read the signed-in delivery-account page and its visible address edit "
    "links. Keep the account read in a companion view when revisiting an existing checkout. Open the ordinary cart, select new order if asked, continue to checkout, expand Visa varor and "
    "Visa sammanfattning. Read every item as {product_id,title,subtitle,quantity}; use null for an unavailable "
    "product ID, or a string for the observed ID. Under Vi levererar din beställning read the street address and the displayed delivery window. "
    "Read the selected saved-card radio's masked last four digits only (•••• 1234). Return all displayed "
    "summary rows as {label,value} and every enabled Bekräfta och betala button label. Stop before payment. "
    "Return {account_url,address_edit_urls,url,signed_in,new_order,available,address,delivery,items,masked_card,"
    "amount_rows,pay_controls}. If private sign-in or card setup is needed, hand it to the owner."
)
HANDOFF_RETURN = (
    "Tell the owner to select Return control after the private step. "
    "Only if the chat still shows Waiting for you, ask them to send Klar (Ferdig/Done). "
    "Resume immediately when control returns."
)
SUBMIT_GUIDE = (
    "Use the original checkout tab within this single permit. Recheck every field of approved_observation "
    "against the currently visible page and same verified account, including every item, delivery, card, "
    "complete SEK summary and unique enabled payment button. Only if identical, click that exact button once "
    "or let the owner do so in an exclusive private takeover when the host requires it. Never replay a click. "
    f"For a private takeover: {HANDOFF_RETURN} "
    "Return {clicked:true,before_click:<fresh complete observation>,url:<original tab's resulting URL>}; "
    "return null for url if unavailable or external. If the host definitively rejected the protected action before "
    "dispatch, no click was sent and no private handoff started, return {clicked:false,before_click:<fresh complete "
    "observation>,url:<unchanged checkout>,host_result:'blocked_before_dispatch',owner_handoff_started:false}. "
    "Never report this for a timeout, failed response, live handoff or unknown outcome. Never return bank details. "
    "If you cannot prove "
    "the click outcome, stop and reconcile the original order. Keep a Swedish bank challenge private."
)
RECEIPT_GUIDE = (
    "Read the signed-in receipt for this exact order, keeping any active bank challenge intact. Return "
    "{url,order_number,signed_in,address,total_label,total,account_url,address_edit_urls}. Use only the "
    "displayed order number, unique delivery address, exact Totalt inkl. moms row and account edit links. "
    "Keep IDs and addresses inside this private exchange."
)


CANCEL_OPENER = {"label": "Avbryt beställningen", "haspopup": "dialog", "expanded": "false"}
CANCEL_BUTTONS = ["Nej, avboka inte", "Avboka min beställning"]
CANCEL_CONSEQUENCE = "Är du säker på att du vill avbryta din beställning? Du kan inte ångra detta " + " ".join(CANCEL_BUTTONS)
CANCEL_REVIEW_GUIDE = (
    "Open only this signed-in Swedish order receipt on the registered tab. Return {receipt,delivery_lines,"
    "openers,dialog,buttons}. For receipt observe {url,order_number,signed_in,address,total_label,total,"
    "account_url,address_edit_urls} using the unique delivery address, exact Totalt inkl. moms row and the "
    "account's actual delivery address edit links. Read every delivery window line. List all visible enabled "
    "Avbryt beställningen controls as {label,haspopup,expanded} from their text and aria attributes. "
    "Only open a unique closed control explicitly declaring a dialog. Read the unique dialog's full text "
    "and all visible enabled button labels in order. Dismiss only via Nej, avboka inte. Never confirm "
    "cancellation in this read. If the opener is absent return openers:[], dialog:null, buttons:[]."
)
CANCEL_SUBMIT_GUIDE = (
    "On this exact original signed-in order tab recheck every receipt field, the account, delivery window, "
    "closed dialog opener, consequence and both enabled buttons against approved_observation. Open only the "
    "unique Avbryt beställningen dialog opener. Immediately before the final click verify the complete "
    "observation and the same dialog. Only if all match within this permit click Avboka min beställning "
    "once or hand that one click to the owner privately when required. " + HANDOFF_RETURN +
    " Never repeat a click or initiate a refund. Return {clicked:true,before_click:<complete fresh observation>} "
    "only when that single click is known. Only if the host definitively blocks before dispatch with no click "
    "and no owner takeover, return {clicked:false,before_click:<fresh observation>,url:<unchanged receipt URL>,"
    "host_result:'blocked_before_dispatch',owner_handoff_started:false}. For a timeout, live handoff or other "
    "unknown outcome stop and reconcile this cancellation."
)


def fields(value, names):
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise HouseholdError("Mathem's native browser observations are incomplete or unexpected")


def literal(value):
    if not isinstance(value, str) or not value or len(value) > 650:
        raise HouseholdError("Mathem's displayed text is unavailable")
    return " ".join(unicodedata.normalize("NFC", value).split())


def amount(label, value):
    normalized = re.sub(r"(?<=\d)(kr|SEK)$", r" \1", literal(value), flags=re.IGNORECASE)
    return oda_checkout_amount_minor(label, normalized, provider="mathem")


def checked_amounts(rows, product_count, expected_total):
    product_label = "1 vara" if product_count == 1 else f"{product_count} varor"
    labels = {label: key for key, label in MATHEM_CHECKOUT_AMOUNT_LABELS.items()}
    labels[product_label] = "product_subtotal"
    if not isinstance(rows, list) or not 3 <= len(rows) <= len(labels):
        raise HouseholdError("Read the entire Mathem checkout summary")
    seen = {}
    for row in rows:
        fields(row, "label value")
        label = literal(row["label"])
        key = labels.get(label)
        if key is None or key in seen:
            raise HouseholdError("Mathem checkout has an ambiguous or unexpected price row")
        seen[key] = amount(label, row["value"])
    if not {"product_subtotal", "discounted_subtotal", "provider_total"} <= seen.keys():
        raise HouseholdError("Mathem checkout required amount rows are missing")
    subtotal = seen["product_subtotal"] + seen.get("discounts", 0)
    payable = subtotal + sum(seen.get(key, 0) for key in ("bags", "delivery_price", "delivery_discount", "other_fee"))
    if (seen["discounted_subtotal"] != subtotal or seen["provider_total"] != payable or payable != expected_total
            or ("delivery_discount" in seen and seen.get("delivery_price") != -seen["delivery_discount"])):
        raise OdaCheckoutMismatchError("Mathem's SEK total or price breakdown changed")

    def major(key):
        return seen[key] / 100 if key in seen else None

    discounts = seen.get("discounts", 0) + seen.get("delivery_discount", 0)
    return ({"product_subtotal": major("product_subtotal"), "bags": major("bags"), "deposits": None,
             "delivery_price": major("delivery_price"), "provider_total": major("provider_total"),
             "discounts": discounts / 100 if "discounts" in seen or "delivery_discount" in seen else None,
             "other_fees": {MATHEM_CHECKOUT_AMOUNT_LABELS["other_fee"]: major("other_fee")} if "other_fee" in seen else None},
            {"product_discount": major("discounts"), "delivery_discount": major("delivery_discount")})


def bound_address(rows, address, observation, *, selected):
    if (observation["account_url"] != ACCOUNT or observation["signed_in"] is not True
            or not isinstance(observation["address_edit_urls"], list) or not isinstance(rows, list)):
        raise HouseholdError("Verify the signed-in Mathem account in the registered browser")
    links = observation["address_edit_urls"]
    if (not links or any(not isinstance(url, str) or not ADDRESS_LINK.fullmatch(url) for url in links)
            or len(set(links)) != len(links)):
        raise HouseholdError("Mathem's visible delivery-address links are ambiguous")
    selected_rows = [row for row in rows if isinstance(row, dict) and row.get("isSelected") is True]
    if selected and len(selected_rows) != 1:
        raise HouseholdError("Select a single Mathem delivery address")
    candidates = [row for row in (selected_rows if selected else rows)
                  if isinstance(row, dict) and isinstance(row.get("address"), str)
                  and literal(row["address"]).casefold() == literal(address).casefold()]
    if len(candidates) != 1:
        raise HouseholdError("The Mathem receipt or cart address differs from the attached app")
    reference = candidates[0].get("id")
    if type(reference) is not int or reference < 1 or f"{ACCOUNT}edit/{reference}/" not in links:
        raise HouseholdError("The attached app and registered Mathem browser account do not match")
    return hashlib.sha256(str(reference).encode()).hexdigest()


class DotsMathemBrowser:
    """The shared Application owns confirmation, single submission and reconciliation."""

    def __init__(self, provider_client, exchange, *, tab_id):
        if getattr(provider_client, "provider", None) != "mathem" or not isinstance(tab_id, str) or not tab_id:
            raise HouseholdError("Mathem checkout requires a bound app and registered browser tab")
        self.provider_client = provider_client
        self.exchange = exchange
        self.tab_id = tab_id

    def addresses(self, deadline):
        response = self.provider_client.call("get_delivery_addresses", {}, deadline=deadline)
        if not isinstance(response, dict) or not isinstance(response.get("result"), list):
            raise HouseholdError("Mathem's attached delivery addresses are unavailable")
        return response["result"]

    def review_checkout(self, cart, *, deadline=None, identity_review=None):
        expected = MathemBrowser._cart_expectation(cart)
        if delivery_signature(expected["delivery_text"], provider="mathem") is None:
            raise HouseholdError("Select a Mathem delivery window before checkout")
        rows = self.addresses(deadline)
        observation = self.exchange("mathem_checkout_review", {"url": CHECKOUT, "account_url": ACCOUNT,
                                                               "instructions": REVIEW_GUIDE}, deadline=deadline)
        fields(observation, "account_url address_edit_urls url signed_in new_order available address delivery items "
                            "masked_card amount_rows pay_controls")
        reference = bound_address(rows, expected["delivery_address"], observation, selected=True)
        observed_address = literal(observation["address"])
        if (observation["new_order"] is not True or observation["url"] != CHECKOUT
                or observed_address.casefold() != literal(expected["delivery_address"]).casefold()):
            raise OdaCheckoutMismatchError("The Mathem checkout destination or address changed")
        items = observation["items"]
        if not isinstance(items, list) or len(items) != len(expected["lines"]):
            raise OdaCheckoutMismatchError("Mathem checkout product rows are incomplete")
        for item in items:
            fields(item, "product_id title subtitle quantity")
        controls = observation["pay_controls"]
        if not isinstance(controls, list) or len(controls) != 1:
            raise HouseholdError("Mathem checkout requires one enabled saved-card payment control")
        label = literal(controls[0])
        prefix = "Bekräfta och betala "
        if not label.startswith(prefix) or amount("Totalt inkl. moms", label[len(prefix):]) != expected["total_minor"]:
            raise OdaCheckoutMismatchError("Mathem's payment button differs from the reviewed SEK total")
        surface = {"url": observation["url"], "authenticated": True, "available": observation["available"],
                   "address_matches": True, "items": items, "delivery_roots": [literal(observation["delivery"])],
                   "payment_display": observation["masked_card"], "submit_controls": 1}
        result = MathemBrowser._checked_surface(expected, surface, identity_review=identity_review, account_digest=reference)
        amounts, discounts = checked_amounts(observation["amount_rows"], expected["product_count"], expected["total_minor"])
        # Retain literal, independently observed values for the host's final same-tab check.
        return {**result, "amounts": amounts, "discount_breakdown": discounts, "account_reference_digest": reference,
                "native_observation": deepcopy(observation)}

    def submit_checkout(self, cart, review, before_click=None, *, deadline=None):
        try:
            current = self.review_checkout(cart, deadline=deadline, identity_review=review.get("identity_review"))
            if canonical(current) != canonical(review) or before_click is None:
                raise HouseholdError("Mathem checkout changed or lacks its original approval")
            if deadline is not None and time.monotonic() >= deadline:
                raise HouseholdError("Mathem checkout review expired")
            before_click()
        except HouseholdError as exc:
            raise CheckoutPreconditionError(str(exc)) from exc
        # The Application's 'clicking' journal now fences unknown outcomes, including an interrupted exchange.
        observation = current["native_observation"]
        try:
            result = self.exchange("mathem_checkout_submit", {"approved_observation": observation, "instructions": SUBMIT_GUIDE},
                                   deadline=deadline, write=True)
        except RetailPreDispatchError as exc:
            raise CheckoutPreconditionError(str(exc)) from exc
        if (isinstance(result, dict) and set(result) == {"clicked", "before_click", "url", "host_result", "owner_handoff_started"}
                and result["clicked"] is False and result["owner_handoff_started"] is False
                and result["host_result"] == "blocked_before_dispatch" and result["url"] == CHECKOUT
                and canonical(result["before_click"]) == canonical(observation)):
            self.provider_client.finish_browser_frame()
            raise CheckoutPreconditionError("The Mathem host blocked payment before dispatch; prepare a fresh checkout")
        fields(result, "clicked before_click url")
        if result["clicked"] is not True or canonical(result["before_click"]) != canonical(observation):
            raise HouseholdError("Mathem submission has an uncertain outcome; reconcile the original checkout")
        self.provider_client.finish_browser_frame()
        url = result["url"] if isinstance(result["url"], str) else ""
        auth = BANK_PAGE.fullmatch(url)
        if auth:
            return {"authentication_context": {"tab_id": self.tab_id, "payment_id": auth[1]}}
        return {} if url == SITE + "checkout/success/" else {"authentication_unresolved": True}

    def checkout_payment_authentication(self, context, *, deadline=None):
        if (not isinstance(context, dict) or set(context) != {"tab_id", "payment_id"} or context["tab_id"] != self.tab_id
                or not isinstance(context["payment_id"], str) or re.fullmatch(r"[1-9][0-9]{0,19}", context["payment_id"]) is None):
            return None
        result = self.exchange("mathem_card_status", {
            "instructions": "Read the original tab in place. Return {url,challenge_visible}. Use null for an external URL. "
                            "Never enter or return BankID, bank credentials or other bank details."},
            deadline=deadline)
        fields(result, "url challenge_visible")
        if (result["url"] != SITE + "checkout/threeDS/?paymentId=" + context["payment_id"]
                or type(result["challenge_visible"]) is not bool):
            return None
        return {"active": True, "challenge": result["challenge_visible"]}

    def read_order_binding(self, order_id, order, *, deadline=None, expected_binding=None):
        safe_order_id(order_id)
        require_provider_identity(order, order_id)
        if order.get("currency") != "SEK":
            raise HouseholdError("The Mathem order currency differs from SEK")
        if expected_binding is not None:
            require_order_binding(expected_binding)
        url = MathemBrowser._order_url(order_id)
        rows = self.addresses(deadline)
        result = self.exchange("mathem_receipt", {"url": url, "instructions": RECEIPT_GUIDE}, deadline=deadline)
        return self._receipt_binding(order_id, order, rows, result, expected_binding)

    def _receipt_binding(self, order_id, order, rows, result, expected_binding=None):
        url = MathemBrowser._order_url(order_id)
        fields(result, "url order_number signed_in address total_label total account_url address_edit_urls")
        if (result["url"] != url or result["order_number"] != order_id or result["total_label"] != "Totalt inkl. moms"
                or amount(result["total_label"], result["total"]) != money_cents(order.get("grossAmount"))):
            raise HouseholdError("The Mathem receipt identity or SEK total differs from the attached app")
        address = literal(result["address"])
        reference = bound_address(rows, address, result, selected=False)
        binding = {"account_reference_digest": reference, "receipt_address": address}
        if expected_binding is not None and binding != expected_binding:
            raise HouseholdError("The Mathem receipt is for a different account or delivery address")
        return binding

    def review_cancellation(self, order_id, order, *, deadline=None):
        require_provider_identity(order, order_id)
        if order.get("currency") != "SEK":
            raise HouseholdError("Mathem cancellation requires the original SEK order")
        expected = MathemBrowser._order_expectation(order_id, order)
        tracking = self.provider_client.call("order_tracking", {"order_number": order_id}, deadline=deadline)
        require_provider_identity(tracking, order_id, tracking=True)
        if tracking.get("status") != "paid_and_modifiable":
            return {"available": False, "reason": "Mathem does not report this order as paid and modifiable"}
        rows = self.addresses(deadline)
        observation = self.exchange("mathem_cancel_review", {
            "order_id": order_id, "url": MathemBrowser._order_url(order_id), "instructions": CANCEL_REVIEW_GUIDE,
        }, deadline=deadline)
        fields(observation, "receipt delivery_lines openers dialog buttons")
        binding = self._receipt_binding(order_id, order, rows, observation["receipt"])
        address = order.get("deliveryAddress", order.get("delivery_address"))
        if address is not None and literal(address).casefold() != binding["receipt_address"].casefold():
            raise HouseholdError("Mathem cancellation receipt address differs from the original order")
        if not cancellation_delivery_matches(expected["delivery_text"], observation["delivery_lines"], provider="mathem"):
            raise HouseholdError("Mathem cancellation delivery differs from the original order")
        if observation["openers"] == [] and observation["dialog"] is None and observation["buttons"] == []:
            return {"available": False, "reason": "Mathem does not offer cancellation on this order receipt"}
        if (observation["openers"] != [CANCEL_OPENER] or observation["buttons"] != CANCEL_BUTTONS
                or literal(observation["dialog"]) != CANCEL_CONSEQUENCE):
            raise HouseholdError("The Mathem cancellation controls or consequence changed")
        return {"available": True, "binding": binding, "consequence": CANCEL_CONSEQUENCE,
                "native_observation": deepcopy(observation)}

    def submit_cancellation(self, order_id, order, review, before_click=None, *, deadline=None):
        try:
            current = self.review_cancellation(order_id, order, deadline=deadline)
            if current.get("available") is not True or current != review or before_click is None:
                raise HouseholdError("Mathem cancellation changed after the original approval")
            fresh = self.provider_client.call("get_order", {"order_number": order_id}, deadline=deadline)
            tracking = self.provider_client.call("order_tracking", {"order_number": order_id}, deadline=deadline)
            require_provider_identity(tracking, order_id, tracking=True)
            if fresh != order or tracking.get("status") != "paid_and_modifiable":
                raise HouseholdError("Mathem order is no longer the same paid and modifiable order")
            if deadline is not None and time.monotonic() >= deadline:
                raise HouseholdError("The Mathem cancellation approval expired")
            before_click()
        except HouseholdError as exc:
            raise CancellationPreconditionError(str(exc)) from exc
        observation = current["native_observation"]
        try:
            result = self.exchange("mathem_cancel_submit", {"order_id": order_id,
                "approved_observation": observation, "instructions": CANCEL_SUBMIT_GUIDE}, deadline=deadline, write=True)
        except RetailPreDispatchError as exc:
            raise CancellationPreconditionError(str(exc)) from exc
        if (isinstance(result, dict) and set(result) == {"clicked", "before_click", "url", "host_result", "owner_handoff_started"}
                and result["clicked"] is False and result["owner_handoff_started"] is False
                and result["host_result"] == "blocked_before_dispatch" and result["url"] == MathemBrowser._order_url(order_id)
                and canonical(result["before_click"]) == canonical(observation)):
            self.provider_client.finish_browser_frame()
            raise CancellationPreconditionError("Mathem blocked cancellation before dispatch; prepare a fresh cancellation")
        fields(result, "clicked before_click")
        if result["clicked"] is not True or canonical(result["before_click"]) != canonical(observation):
            raise HouseholdError("Mathem cancellation has an uncertain outcome; reconcile the original request")
        self.provider_client.finish_browser_frame()

    def order_followup(self, order_id, order, *, deadline=None):
        # A confirmed checkout notice may ask the browser about available corrections.
        return {"edit_availability": "manual_provider_review",
                "message": "Use orders.cancel_prepare to check cancellation on the original Mathem receipt. Other edits require merchant review."}
