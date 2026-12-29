"""Payment ERPNext -> Shopify: a bank transfer the shop cannot see.

An order paid by bank deposit stays "pending" in the shop until somebody marks it as paid. When the B2C
app finds the money on the bank account it raises `sales_channel_order_paid`; this listener marks the
order as paid in the shop.

Guarded by the account's `sync_payment_status` switch (off by default). Idempotent: the shop itself says
whether the order can still be marked (`canMarkAsPaid`: not paid, not cancelled).
"""

import json

import frappe
from frappe.utils import cint

from ecommerce_integrations.shopify.constants import ORDER_ID_FIELD

STATUS_QUERY = "query OrderPaid($id: ID!) { order(id: $id) { canMarkAsPaid displayFinancialStatus } }"

MARK_MUTATION = """
mutation MarkPaid($input: OrderMarkAsPaidInput!) {
  orderMarkAsPaid(input: $input) {
    order { displayFinancialStatus }
    userErrors { field message }
  }
}
"""


def _note(so, text):
	so.add_comment("Info", f"Shopify: {text}")


def _data(answer, key):
	"""The answer's payload under `key`; GraphQL errors are raised with their messages only."""
	errors = (answer or {}).get("errors")
	if errors:
		messages = [str(e.get("message") or "") if isinstance(e, dict) else str(e) for e in errors] if isinstance(errors, list) else [str(errors)]
		raise frappe.ValidationError("; ".join(messages)[:300])
	return ((answer or {}).get("data") or {}).get(key) or {}


def mark_as_paid(order_id, execute):
	"""Mark one shop order as paid. Returns (changed, financial status in the shop)."""
	gid = f"gid://shopify/Order/{order_id}"
	order = _data(execute(STATUS_QUERY, {"id": gid}), "order")
	if not order.get("canMarkAsPaid"):
		return False, order.get("displayFinancialStatus")
	result = _data(execute(MARK_MUTATION, {"input": {"id": gid}}), "orderMarkAsPaid")
	if result.get("userErrors"):
		raise frappe.ValidationError("; ".join(str(e.get("message") or "") for e in result["userErrors"])[:300])
	return True, (result.get("order") or {}).get("displayFinancialStatus")


def on_paid(so, execute=None):
	"""Listener registered under the B2C app's hook `sales_channel_order_paid` (a name, no import).
	Never raises: the payment is booked in ERPNext whatever the shop says."""
	order_id, account_name = so.get(ORDER_ID_FIELD), so.get("shopify_account")
	if not order_id or not account_name:
		return None
	account = frappe.get_doc("Shopify Account", account_name)
	if not cint(account.get("sync_payment_status")):
		_note(so, "Zahlung nicht an den Shop gemeldet: Schalter „sync_payment_status“ ist aus")
		return None
	try:
		if execute:
			changed, status = mark_as_paid(order_id, execute)
		else:
			import shopify

			from ecommerce_integrations.shopify.connection import get_temp_session_context

			with get_temp_session_context(account):
				client = shopify.GraphQL()
				changed, status = mark_as_paid(order_id, lambda q, v: json.loads(client.execute(q, variables=v)))
	except Exception as exc:
		frappe.log_error(title=f"Shopify mark as paid for {so.name}", message=frappe.get_traceback())
		_note(so, f"Bestellung NICHT als bezahlt markiert: {exc}")
		return None
	_note(so, "Bestellung im Shop als bezahlt markiert" if changed else f"Im Shop nichts zu markieren (Stand: {status or 'unbekannt'})")
	return changed
