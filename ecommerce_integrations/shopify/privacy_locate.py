"""Read-only lookup for a privacy request: which orders does each shop hold for an e-mail address?

Provider of the B2C app's hook `sales_channel_privacy_locate` (a name, no import - see hooks.py).
The hub calls `locate(emails)` while it builds a deletion or access plan and gets one answer per
enabled Shopify Account:

    {"system": "Shopify", "account": "<account name>", "orders": ["#1001", ...],
     "customers": ["<customer id>", ...], "error": None | "<status>", "note": None | "<text>"}

Only order names and customer ids leave this module - no names, addresses or line items - and the
e-mail address is never logged or returned. Nothing in the shop is changed; the deletion itself
stays a separate, later step after the plan's approval.

Orders older than 60 days are only visible with the scope `read_all_orders`; an account without it
still answers, with a note saying the search was limited.
"""

import frappe

from ecommerce_integrations.shopify.constants import ACCOUNT_DOCTYPE

SYSTEM = "Shopify"
PAGE = 250
MAX_PAGES = 4  # 1000 orders per address is far beyond any real customer; more is reported, not read

ORDERS_QUERY = """
query PrivacyOrders($q: String!, $after: String) {
  orders(first: PAGE_SIZE, query: $q, after: $after) {
    edges { node { name customer { legacyResourceId } } }
    pageInfo { hasNextPage endCursor }
  }
}
""".replace("PAGE_SIZE", str(PAGE))

SCOPES_QUERY = "{ currentAppInstallation { accessScopes { handle } } }"

NOTE_LIMITED = "Zugang ohne read_all_orders: nur Bestellungen der letzten 60 Tage durchsucht"
NOTE_TRUNCATED = f"mehr als {PAGE * MAX_PAGES} Bestellungen, Rest im Shopify-Admin prüfen"


def search_term(email):
	"""Shopify search syntax for an exact e-mail match; quotes and backslashes escaped."""
	value = (email or "").strip().replace("\\", "\\\\").replace('"', '\\"')
	return f'email:"{value}"'


def parse_orders(data):
	"""(order names, customer ids, has_next, cursor) from one GraphQL answer."""
	orders = ((data or {}).get("data") or {}).get("orders") or {}
	names, customers = [], []
	for edge in orders.get("edges") or []:
		node = edge.get("node") or {}
		if node.get("name"):
			names.append(str(node["name"]))
		cid = (node.get("customer") or {}).get("legacyResourceId")
		if cid:
			customers.append(str(cid))
	info = orders.get("pageInfo") or {}
	return names, customers, bool(info.get("hasNextPage")), info.get("endCursor")


def graphql_errors(data):
	"""Error titles of a GraphQL answer, without the query echo."""
	errors = (data or {}).get("errors") or []
	if isinstance(errors, str):
		return errors[:120]
	return "; ".join(str(e.get("message") or "")[:120] for e in errors if isinstance(e, dict)) or None


def error_status(exc):
	"""HTTP status or the exception type - never the message, which may echo the query."""
	code = getattr(exc, "code", None) or getattr(getattr(exc, "response", None), "status_code", None)
	return str(code) if code else type(exc).__name__


def locate(emails):
	"""Hook entry: one answer per enabled Shopify Account."""
	emails = sorted({(e or "").strip().lower() for e in emails or [] if e and e.strip()})
	if not emails:
		return []
	accounts = frappe.get_all(ACCOUNT_DOCTYPE, filters={"enable_shopify": 1}, pluck="name", order_by="name")
	return [locate_in_account(frappe.get_doc(ACCOUNT_DOCTYPE, a), emails) for a in accounts]


def locate_in_account(setting, emails, execute=None):
	answer = {
		"system": SYSTEM,
		"account": setting.name,
		"orders": [],
		"customers": [],
		"error": None,
		"note": None,
	}
	try:
		if execute is None:
			import json

			import shopify

			from ecommerce_integrations.shopify.connection import get_temp_session_context

			with get_temp_session_context(setting):
				client = shopify.GraphQL()
				return _collect(answer, emails, lambda q, v=None: json.loads(client.execute(q, variables=v)))
		return _collect(answer, emails, execute)
	except Exception as exc:
		# a frappe.throw on the way (missing token) must not pop up over the register's plan
		if hasattr(frappe, "clear_last_message"):
			frappe.clear_last_message()
		answer["error"] = error_status(exc)
		return answer


def _collect(answer, emails, execute):
	scopes = execute(SCOPES_QUERY)
	handles = {
		s.get("handle")
		for s in (((scopes or {}).get("data") or {}).get("currentAppInstallation") or {}).get("accessScopes")
		or []
	}
	notes = []
	if handles and "read_all_orders" not in handles:
		notes.append(NOTE_LIMITED)
	orders, customers = set(), set()
	for email in emails:
		cursor = None
		for page in range(MAX_PAGES):
			data = execute(ORDERS_QUERY, {"q": search_term(email), "after": cursor})
			err = graphql_errors(data)
			if err:
				answer["error"] = f"GraphQL: {err}"
				return answer
			names, cids, more, cursor = parse_orders(data)
			orders.update(names)
			customers.update(cids)
			if not more:
				break
			if page == MAX_PAGES - 1:
				notes.append(NOTE_TRUNCATED)
	answer["orders"] = sorted(orders)
	answer["customers"] = sorted(customers)
	answer["note"] = "; ".join(notes) or None
	return answer
