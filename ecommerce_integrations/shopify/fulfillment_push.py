"""Shipping confirmation ERPNext -> Shopify for the dropship model (B2C).

There is no Delivery Note in the dropship flow, so the upstream connector never tells the
shop that an order shipped. This module creates the Shopify fulfillment when the B2C sales
order reaches "Versendet" (tracking from Oro/Marello via the feedback channel), which closes
the order in the shop. Whether Shopify then sends its own shipping mail is the account's
`notify_customer_on_fulfillment` switch (on by default).

Guarded by the account's `sync_delivery_note` switch ("erzeugt Fulfillments im Shop", README
§2): off in dev, where the token is read-only anyway. Idempotent: the fulfillment id is kept
on the sales order, and fulfillment orders the shop already closed are left alone.

A failed attempt leaves a row in the Ecommerce Integration Log (method RETRY_METHOD, status
"Queued") with the tracking data, and an hourly job works through these rows. The row is the only
way into the job: an order that was never attempted - switch off, or never reported by the hook -
has none, so turning the switch on later reports no old orders.
"""

import json

import frappe
from frappe.utils import add_days, cint, get_datetime, now_datetime

from ecommerce_integrations.shopify.constants import (
	MODULE_NAME,
	ORDER_FULFILLMENT_ID_FIELD,
	ORDER_ID_FIELD,
)

FULFILLMENT_ID_FIELD = ORDER_FULFILLMENT_ID_FIELD

LOG_DOCTYPE = "Ecommerce Integration Log"
RETRY_METHOD = "ecommerce_integrations.shopify.fulfillment_push.retry_from_log"
RETRY_MAX_AGE_DAYS = 7
RETRY_LIMIT = 50  # orders per run

# Shopify answers a missing scope with an empty list, not with an error.
NO_FULFILLMENT_ORDERS = (
	"Shopify liefert keine Fulfillment Orders. Vermutlich fehlen der App Berechtigungen "
	"(read_/write_merchant_managed_fulfillment_orders)"
)


def _note(so, text):
	so.add_comment("Info", f"Shopify: {text}")


# Oro/Marello shipping method codes -> the carrier name Shopify shows the customer (tracking link).
CARRIERS = {
	"dhl": "DHL",
	"dhl_intl": "DHL",
	"dhl_express": "DHL Express",
	"wpost": "Deutsche Post",
	"wpost_intl": "Deutsche Post",
	"wpost_intl_prem": "Deutsche Post",
	"post_im": "Deutsche Post",
	"mail": "Deutsche Post",
	"dpd": "DPD",
	"ups": "UPS",
	"ups_express_saver": "UPS",
	"hermes": "Hermes",
	"gls": "GLS",
}


def carrier_name(carrier):
	"""Map a Marello/Oro method code or free text to a Shopify carrier name; unknown text passes through."""
	if not carrier:
		return None
	key = str(carrier).strip().lower().replace("manual_shipping_", "")
	if key in CARRIERS:
		return CARRIERS[key]
	for code, name in CARRIERS.items():
		if key.startswith(code):
			return name
	return str(carrier).strip()


def open_fulfillment_orders(fulfillment_orders):
	"""The fulfillment orders that still accept a fulfillment (open/in progress, not on hold)."""
	result = []
	for fo in fulfillment_orders:
		status = (fo.get("status") or "").lower()
		actions = fo.get("supported_actions") or []
		if status in ("closed", "cancelled", "incomplete"):
			continue
		if actions and "create_fulfillment" not in actions:
			continue
		lines = [
			{"id": line["id"], "quantity": line.get("fulfillable_quantity") or line.get("quantity") or 0}
			for line in fo.get("line_items") or []
			if (line.get("fulfillable_quantity") or line.get("quantity") or 0) > 0
		]
		if lines:
			result.append({"fulfillment_order_id": fo["id"], "fulfillment_order_line_items": lines})
	return result


def unfinished_statuses(fulfillment_orders):
	"""The statuses of the fulfillment orders that are neither closed nor cancelled (e.g. on hold)."""
	statuses = {(fo.get("status") or "unknown").lower() for fo in fulfillment_orders}
	return sorted(statuses - {"closed", "cancelled"})


def fulfillment_payload(fulfillment_orders, tracking_number=None, carrier=None, notify_customer=True):
	"""The FulfillmentV2 body for the open fulfillment orders, or None when nothing is left to ship."""
	lines = open_fulfillment_orders(fulfillment_orders)
	if not lines:
		return None
	payload = {"line_items_by_fulfillment_order": lines, "notify_customer": bool(notify_customer)}
	if tracking_number:
		tracking = {"number": str(tracking_number)}
		company = carrier_name(carrier)
		if company:
			tracking["company"] = company
		payload["tracking_info"] = tracking
	return payload


def notifies_customer(account):
	"""Whether Shopify mails the customer about the fulfillment. A site that has the code but not
	yet the field (before migrate) keeps the behaviour from before the switch: the mail is sent."""
	value = account.get("notify_customer_on_fulfillment")
	return True if value is None else bool(cint(value))


def save_error(fulfillment):
	"""Save the fulfillment; returns None, or the reason Shopify gives for refusing it."""
	try:
		if fulfillment.save():
			return None
		reason = "; ".join(fulfillment.errors.full_messages())
	except AttributeError:
		# ShopifyAPI 12.4.0 cannot parse a plain string under "errors": read it from the answer.
		answer = getattr(type(fulfillment).connection, "response", None)
		if getattr(answer, "code", None) != 422:
			raise
		reason = str(frappe.parse_json(answer.body.decode()).get("errors") or "")
	return reason or "Shopify refused the fulfillment"


def push_fulfillment(so, tracking_number=None, carrier=None):
	"""Create the Shopify fulfillment for a shipped B2C order. Returns the fulfillment id, or
	None with the reason logged on the order. Never raises: the shipment bookkeeping in
	ERPNext must not depend on the shop. A failed attempt is queued for the hourly job."""
	account_name = so.get("shopify_account")
	if not so.get(ORDER_ID_FIELD) or not account_name:
		return None
	if so.get(FULFILLMENT_ID_FIELD):
		return so.get(FULFILLMENT_ID_FIELD)

	account = frappe.get_doc("Shopify Account", account_name)
	if not cint(account.get("sync_delivery_note")):
		_note(so, "Shopify-Fulfillment übersprungen: Schalter „sync_delivery_note“ ist aus")
		return None

	try:
		return _create_fulfillment(so, account, tracking_number, carrier)
	except Exception as exc:  # the shop must never roll back the shipment
		frappe.log_error(title=f"B2C Shopify fulfillment for {so.name}", message=frappe.get_traceback())
		text = f"Shopify-Fulfillment NICHT angelegt: {exc}"
		if queue_retry(so, tracking_number, carrier, str(exc)):
			text += f". Wird {RETRY_MAX_AGE_DAYS} Tage lang stündlich erneut versucht"
		_note(so, text)
		return None


def _create_fulfillment(so, account, tracking_number, carrier):
	"""Talk to the shop and keep the fulfillment id on the order. Raises when the shop refuses;
	returns None when the shop has nothing left to ship."""
	import shopify
	from shopify.resources.fulfillment import FulfillmentV2  # not exported by the package itself

	from ecommerce_integrations.shopify.connection import get_temp_session_context

	with get_temp_session_context(account):
		orders = shopify.FulfillmentOrders.find(order_id=so.get(ORDER_ID_FIELD))
		fulfillment_orders = [fo.to_dict() for fo in orders]
		if not fulfillment_orders:
			raise frappe.ValidationError(NO_FULFILLMENT_ORDERS)
		payload = fulfillment_payload(
			fulfillment_orders, tracking_number, carrier, notify_customer=notifies_customer(account)
		)
		if payload is None:
			if waiting := unfinished_statuses(fulfillment_orders):
				raise frappe.ValidationError(
					f"Die Fulfillment Orders im Shop nehmen gerade kein Fulfillment an (Status: {', '.join(waiting)})"
				)
			_note(so, "Shopify-Fulfillment: im Shop ist nichts mehr offen (bereits erfüllt)")
			so.db_set(FULFILLMENT_ID_FIELD, "already-fulfilled", update_modified=False)
			return None
		fulfillment = FulfillmentV2(payload)
		if error := save_error(fulfillment):
			raise frappe.ValidationError(error)
		fulfillment_id = str(fulfillment.id)

	so.db_set(FULFILLMENT_ID_FIELD, fulfillment_id, update_modified=False)
	_note(
		so,
		f"Shopify-Fulfillment {fulfillment_id} angelegt ({carrier_name(carrier) or '?'} {tracking_number or ''})",
	)
	return fulfillment_id


def queue_retry(so, tracking_number, carrier, reason):
	"""Leave the failed attempt for the hourly job, once per order. Returns whether it is queued;
	never raises. Inserted directly, not with create_log: that one commits, and the shipment of the
	caller is not finished yet."""
	try:
		if frappe.db.exists(
			LOG_DOCTYPE, {"method": RETRY_METHOD, "sales_order": so.name, "status": "Queued"}
		):
			return True
		frappe.get_doc(
			{
				"doctype": LOG_DOCTYPE,
				"integration": MODULE_NAME,
				"shopify_account": so.get("shopify_account"),
				"sales_order": so.name,
				"status": "Queued",
				"method": RETRY_METHOD,
				"message": reason,
				"request_data": json.dumps({"tracking_number": tracking_number, "carrier": carrier}),
			}
		).insert(ignore_permissions=True)
		return True
	except Exception:
		frappe.log_error(title=f"Shopify fulfillment retry for {so.name}", message=frappe.get_traceback())
		return False


def retry_failed():
	"""Hourly: try the failed fulfillments again, the least recently tried first. After
	RETRY_MAX_AGE_DAYS a note on the order replaces the next attempt."""
	names = frappe.get_all(
		LOG_DOCTYPE,
		filters={"method": RETRY_METHOD, "status": "Queued"},
		pluck="name",
		order_by="modified asc",
		limit=RETRY_LIMIT,
	)
	return {"open": len(names), "sent": sum(_retry_and_commit(name, give_up=True) for name in names)}


def retry_from_log(payload=None, request_id=None, shopify_account=None):
	"""The log's "Retry" button (signature of its _retry_job): one attempt whatever the age."""
	_retry_and_commit(request_id)


def _retry_and_commit(name, give_up=False):
	"""One queued row in its own transaction. A failure stays on the row (its message is the latest
	reason) and out of the Error Log, which got the first one."""
	try:
		sent = _retry(name, give_up)
	except Exception as exc:
		frappe.db.rollback()
		frappe.db.set_value(LOG_DOCTYPE, name, "message", str(exc))
		sent = False
	frappe.db.commit()
	return sent


def _retry(name, give_up):
	log = frappe.get_doc(LOG_DOCTYPE, name, for_update=True)
	if log.status != "Queued":  # the button and the job met on the same row
		return False

	so = frappe.get_doc("Sales Order", log.sales_order)
	if so.docstatus != 1:
		log.db_set({"status": "Skipped", "message": "Sales Order is cancelled"})
		return False
	if so.get(FULFILLMENT_ID_FIELD):
		log.db_set({"status": "Success"})
		return False
	if give_up and get_datetime(log.creation) < add_days(now_datetime(), -RETRY_MAX_AGE_DAYS):
		log.db_set({"status": "Error"})
		_note(
			so,
			f"Shopify-Fulfillment nach {RETRY_MAX_AGE_DAYS} Tagen aufgegeben. Bitte die Bestellung im Shop "
			f"von Hand als versendet melden. Letzter Grund: {log.message}",
		)
		return False
	account = frappe.get_doc("Shopify Account", so.get("shopify_account"))
	if not cint(account.get("sync_delivery_note")):
		# Closed for good, so that turning the switch on again reports nothing late.
		log.db_set({"status": "Skipped", "message": "sync_delivery_note is off"})
		_note(so, "Shopify-Fulfillment wird nicht mehr versucht: Schalter „sync_delivery_note“ ist aus")
		return False

	data = json.loads(log.request_data)
	fulfillment_id = _create_fulfillment(so, account, data["tracking_number"], data["carrier"])
	log.db_set({"status": "Success"})
	return bool(fulfillment_id)


def on_shipped(so, tracking_number=None, carrier=None):
	"""Listener registered under the B2C app's hook `sales_channel_order_shipped` (a name, no
	import): only a Shopify order concerns this module, the others are somebody else's."""
	if not so.get("shopify_account"):
		return None
	# Closes the order in the shop; the account decides whether Shopify mails the customer.
	return push_fulfillment(so, tracking_number=tracking_number, carrier=carrier)
