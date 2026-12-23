"""Live pull from the shop for a dev site without a public URL (parity window, 2026-09-03).

Webhooks cannot reach the dev bench, so this reads the shop with the account's token instead:
orders updated since the last cursor are fetched; unknown ones go through the same
sync_sales_order() the webhook would call, known ones get their refunds, the payment status and a
cancellation applied. It never saves the Shopify Account document - saving with
`enable_shopify = 1` registers webhooks that would point at the dev host (README §1).

Reads only. A payment change updates the raw status and raises `financial_status_changed`
(shopify.events); what follows - the B2C gates, no invoice before shipping (decision
2026-09-03) - is the listener's business. Cursor: a global default value per account.

Run periodically (no scheduler on the dev bench):
    bench --site b2c.local execute ecommerce_integrations.shopify.live_pull.pull
    bench --site b2c.local execute ecommerce_integrations.shopify.live_pull.pull --kwargs "{'minutes': 180}"

Without an account every enabled Shopify Account is pulled in turn, each with its own cursor
(user decision 2026-09-07: all shops run permanently); one shop failing does not stop the next.
"""

import json
from datetime import datetime, timedelta, timezone

import frappe
from frappe.utils import add_to_date, cstr, get_datetime, now_datetime

from ecommerce_integrations.shopify import events
from ecommerce_integrations.shopify.constants import (
	ACCOUNT_DOCTYPE,
	EVENT_MAPPER,
	ORDER_FINANCIAL_STATUS_FIELD,
	ORDER_ID_FIELD,
)
from ecommerce_integrations.shopify.refund import process_refund
from ecommerce_integrations.shopify.utils import create_shopify_log, import_blocked, log_blocked

DEFAULT_WINDOW_MINUTES = 60
OVERLAP_SECONDS = 60  # re-read a minute of overlap so a boundary update is never missed

LOG_DOCTYPE = "Ecommerce Integration Log"
REFUND_METHOD = EVENT_MAPPER["refunds/create"]
REFUND_RETRY_DAYS = 30


def cursor_key(account_name):
	return f"b2c_live_pull_cursor:{account_name}"


def start_key(account_name):
	return f"b2c_live_pull_start:{account_name}"


def get_window_start(account_name):
	value = frappe.db.get_default(start_key(account_name))
	return as_utc(value) if value else None


def as_utc(value):
	"""Any ISO string / datetime -> aware UTC datetime (naive values are taken as UTC)."""
	if value is None:
		return None
	value = get_datetime(value)
	if value.tzinfo is None:
		return value.replace(tzinfo=timezone.utc)
	return value.astimezone(timezone.utc)


def get_cursor(account_name):
	value = frappe.db.get_default(cursor_key(account_name))
	return as_utc(value) if value else None


def set_cursor(account_name, value):
	frappe.db.set_default(cursor_key(account_name), as_utc(value).isoformat())


def enabled_accounts():
	return frappe.get_all(ACCOUNT_DOCTYPE, filters={"enable_shopify": 1}, pluck="name", order_by="name")


def logged_refunds(order_id, sales_order=None):
	"""Ids of the order's refunds that have a log already - whether the webhook or a pull wrote it.
	Without a sales order (its import failed) the logs are not linked yet and only the payload names it."""
	filters = {"method": REFUND_METHOD}
	if sales_order:
		filters["sales_order"] = sales_order
	else:
		filters["request_data"] = ["like", f"%{order_id}%"]
	payloads = frappe.get_all(LOG_DOCTYPE, filters=filters, pluck="request_data")
	return {cstr(json.loads(payload).get("id")) for payload in payloads if payload}


def apply_refunds(order, setting):
	"""Hand every refund of the order not seen before to process_refund(), what the webhook would call.
	Its log is the memory: one row per refund, and a failed one is left to retry_refunds(). Returns how
	many were handed over."""
	refunds = order.get("refunds") or []
	if not refunds:
		return 0
	order_id = cstr(order.get("id"))
	sales_order = frappe.db.get_value("Sales Order", {ORDER_ID_FIELD: order_id}, ["name", "docstatus"], as_dict=True)
	if sales_order and sales_order.docstatus != 1:
		return 0  # cancelled: the cancellation is the whole story
	known = logged_refunds(order_id, sales_order and sales_order.name)
	handed_over = 0
	for refund in refunds:
		refund = {**refund, "order_id": order_id}
		if cstr(refund.get("id")) in known or import_blocked(refund, REFUND_METHOD):
			continue
		log = create_shopify_log(
			method=REFUND_METHOD,
			request_data=json.dumps(refund, default=str),
			make_new=True,
			shopify_account=setting.name,
		)
		process_refund(refund, request_id=log.name, shopify_account=setting)
		handed_over += 1
	return handed_over


def retry_refunds(setting):
	"""Run the account's unfinished refunds again, each on its own log row. The cursor has moved past
	their orders, so nothing else would bring them back. Waits for a missing sales order, and leaves
	a queued row alone for an hour - a webhook worker may be on it."""
	logs = frappe.get_all(
		LOG_DOCTYPE,
		filters={
			"method": REFUND_METHOD,
			"status": ["in", ["Error", "Invalid", "Queued"]],
			"creation": [">", add_to_date(now_datetime(), days=-REFUND_RETRY_DAYS)],
			"shopify_account": setting.name or ["is", "not set"],
		},
		fields=["name", "status", "modified", "request_data"],
		order_by="creation asc",
	)
	for log in logs:
		if not log.request_data:
			continue
		if log.status == "Queued" and log.modified > add_to_date(now_datetime(), hours=-1):
			continue
		refund = json.loads(log.request_data)
		if not frappe.db.exists("Sales Order", {ORDER_ID_FIELD: cstr(refund.get("order_id")), "docstatus": 1}):
			continue
		frappe.db.set_value(LOG_DOCTYPE, log.name, "traceback", None, update_modified=False)
		process_refund(refund, request_id=log.name, shopify_account=setting)


def apply_order(order, setting, window_start=None):
	"""One shop order: sync it, or apply what changed on the known sales order. Orders created
	before the parity window only count as `old`: an update (fulfilment, payout) on an order
	the shop shipped weeks ago must not start a dev production run."""
	from ecommerce_integrations.shopify.order import cancel_order, sync_sales_order

	order_id = cstr(order.get("id"))
	existing = frappe.db.get_value(
		"Sales Order",
		{ORDER_ID_FIELD: order_id},
		["name", "docstatus", "shopify_financial_status"],
		as_dict=True,
	)
	if not existing:
		created = as_utc(order.get("created_at"))
		if window_start and created and created < window_start:
			return "old"
		reason = import_blocked(order, EVENT_MAPPER["orders/create"])
		if reason:
			log_blocked(reason, method=EVENT_MAPPER["orders/create"], shopify_account=setting.name)
			return "blocked"
		log = create_shopify_log(
			method=EVENT_MAPPER["orders/create"],
			request_data=json.dumps(order, default=str),
			make_new=True,
			shopify_account=setting.name,
		)
		sync_sales_order(order, request_id=log.name, shopify_account=setting)
		apply_refunds(order, setting)
		return "created"

	if existing.docstatus != 1:
		return "skipped"

	if order.get("cancelled_at"):
		log = create_shopify_log(
			method=EVENT_MAPPER["orders/cancelled"],
			request_data=json.dumps(order, default=str),
			make_new=True,
			shopify_account=setting.name,
		)
		cancel_order(order, request_id=log.name, shopify_account=setting)
		apply_refunds(order, setting)  # only if the sales order is still open, i.e. already invoiced
		return "cancelled"

	# Before the payment status: that event makes listeners check whether the order may go on.
	refunds = apply_refunds(order, setting)

	status = order.get("financial_status")
	if status and status != existing.shopify_financial_status:
		frappe.db.set_value("Sales Order", existing.name, ORDER_FINANCIAL_STATUS_FIELD, status, update_modified=False)
		events.emit(events.FINANCIAL_STATUS_CHANGED, existing.name, order, setting)
		return "payment"

	return "refund" if refunds else "unchanged"


def pull(account=None, minutes=None, dry_run=False):
	"""Fetch orders updated since the cursor (or the last `minutes`) and apply them. Without
	`account`: every enabled account, results keyed by account name."""
	if account:
		return pull_account(account, minutes=minutes, dry_run=dry_run)
	names = enabled_accounts()
	if not names:
		frappe.throw("No enabled Shopify Account")
	results = {}
	for name in names:
		try:
			results[name] = pull_account(name, minutes=minutes, dry_run=dry_run)
		except Exception as exc:
			frappe.log_error(title=f"B2C live pull {name}", message=frappe.get_traceback())
			results[name] = {"account": name, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
	return results


def pull_account(account, minutes=None, dry_run=False):
	"""One account: fetch orders updated since its cursor (or the last `minutes`) and apply them."""
	import shopify
	from shopify.collection import PaginatedIterator

	from ecommerce_integrations.shopify.connection import get_temp_session_context

	frappe.set_user("Administrator")
	setting = frappe.get_doc(ACCOUNT_DOCTYPE, account)
	if not setting.is_enabled():
		return {"account": account, "skipped": "account disabled"}

	stored = get_cursor(account)
	since = stored
	if minutes or since is None:
		since = datetime.now(timezone.utc) - timedelta(minutes=int(minutes or DEFAULT_WINDOW_MINUTES))
	# The parity window opens with the first real run; earlier orders are never imported here.
	window_start = get_window_start(account)
	if window_start is None and not dry_run:
		window_start = since
		frappe.db.set_default(start_key(account), window_start.isoformat())
	# The cursor only ever moves forward. Seeding it from the overlap-shifted query start made a
	# quiet shop lose a minute per run (mit-bildgravur-de: 176 min behind its window start after
	# two days, 2026-09-11), and a manual `minutes` re-read must not rewind it either.
	newest = max(stored, since) if stored else since
	since = since - timedelta(seconds=OVERLAP_SECONDS)
	since_iso = since.isoformat()

	if not dry_run:
		try:
			retry_refunds(setting)
		except Exception:
			frappe.log_error(title=f"B2C live pull refunds {account}", message=frappe.get_traceback())

	counts = {}
	with get_temp_session_context(setting):
		pages = PaginatedIterator(
			shopify.Order.find(status="any", updated_at_min=since_iso, order="updated_at asc", limit=250)
		)
		for page in pages:
			for shop_order in page:
				order = shop_order.to_dict()
				updated = as_utc(order.get("updated_at"))
				if updated and updated > newest:
					newest = updated
				if dry_run:
					outcome = "dry_run"
				else:
					try:
						outcome = apply_order(order, setting, window_start)
					except Exception:
						frappe.log_error(title=f"B2C live pull {order.get('name')}", message=frappe.get_traceback())
						outcome = "error"
				counts[outcome] = counts.get(outcome, 0) + 1

	if not dry_run:
		set_cursor(account, newest)
		frappe.db.commit()
	return {
		"account": account,
		"window_start": window_start.isoformat() if window_start else None,
		"since": since.isoformat(),
		"cursor": newest.isoformat(),
		**counts,
	}
