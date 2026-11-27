# Copyright (c) 2021, Frappe and contributors
# For license information, please see LICENSE

import json

import frappe
from frappe import _, _dict
from frappe.utils import cstr

from ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_integration_log.ecommerce_integration_log import (
	create_log,
)
from ecommerce_integrations.shopify.constants import (
	EVENT_MAPPER,
	MODULE_NAME,
	ORDER_ID_FIELD,
	# OLD_SETTINGS_DOCTYPE,
	# SETTING_DOCTYPE,
	ACCOUNT_DOCTYPE,
)

# Where the payload of each order webhook names its order (link_log_to_sales_order).
ORDER_ID_KEY_BY_METHOD = {
	**{method: "id" for topic, method in EVENT_MAPPER.items() if topic.startswith("orders/")},
	EVENT_MAPPER["refunds/create"]: "order_id",
}


def to_site_datetime(value):
	"""Shopify sends offset-aware timestamps ("2026-09-01T22:14:38+02:00"), which MariaDB
	rejects for a Datetime column. Convert to the site's timezone and drop the offset."""
	from zoneinfo import ZoneInfo

	from frappe.utils import get_datetime, get_system_timezone

	if not value:
		return None

	value = get_datetime(value)
	if value and value.tzinfo:
		value = value.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)

	return value


@frappe.whitelist()
def get_jobs():
    return frappe.utils.background_jobs.get_jobs(site=frappe.local.site)


def get_user_company(user):
    existing_permission = frappe.db.exists("User Permission", {"user": user, "allow": "Company"})
    has_company = bool(existing_permission)
    if has_company:
        company_id = frappe.db.get_value("User Permission", existing_permission, "for_value")
        return company_id
    return None

def get_user_shopify_account():
    user = frappe.session.user
    print("get_user_shopify_account called for user ", user)
    existing_permission = frappe.db.exists("User Permission", {"user": user, "allow": "Company"})
    has_company = bool(existing_permission)
    if has_company:
        company_id = frappe.db.get_value("User Permission", existing_permission, "for_value")
        return get_company_shopify_account(company_id)
    return None


def get_company_shopify_account(company):
	"""Resolve the Shopify account to act with for a company.

	A company can carry more than one account - a second store, or one that was
	retired but kept for its history. `frappe.db.exists` returns an arbitrary row
	of the match set, so it can hand back a disabled account while an enabled one
	exists next to it. Every caller wants an account it may actually use, so
	prefer an enabled one and fall back to a disabled one only when the company
	has none enabled (keeps the previous behaviour for single-account companies).

	Without this, `ShopifyProduct.__init__` throws "Can not create Shopify product
	when integration is disabled" for every order carrying a product that is not
	yet an `Ecommerce Item` - measured on b2c.local: 109 orders over one weekend.
	"""
	try:
		name = frappe.db.get_value(
			"Shopify Account", {"company": company, "enable_shopify": 1}, "name"
		)
		if not name:
			name = frappe.db.get_value("Shopify Account", {"company": company}, "name")
		if name:
			return frappe.get_doc("Shopify Account", name)
		return None
	except Exception:
		return None

def create_shopify_log(**kwargs):
	return create_log(module_def=MODULE_NAME, **kwargs)


# DSGVO import block (P4d-5 of the B2C hub): a hub that erased an order answers through this hook.
# Looked up by name - this fork imports no hub (GPL boundary); without a hub nothing is blocked.
IMPORT_BLOCK_HOOK = "sales_channel_import_blocked"


def import_blocked(payload, method=None):
	"""The reason a hub gives for blocking this order webhook payload, else None.

	Asked before anything is logged or stored: an erased order must not come back with its
	personal data in a log line (finding B12 of the DSGVO plan)."""
	if not isinstance(payload, dict):
		return None
	key = ORDER_ID_KEY_BY_METHOD.get(method or "") if method else "id"
	if not key:
		return None
	keys = [payload.get(key)]
	if key == "id":
		keys += [payload.get("name"), payload.get("order_number")]
	keys = [cstr(k) for k in keys if k]
	if not keys:
		return None
	email = payload.get("email") or payload.get("contact_email") or (payload.get("customer") or {}).get("email")
	ordered_at = to_site_datetime(payload.get("created_at")) if key == "id" and payload.get("created_at") else None
	for fn in frappe.get_hooks(IMPORT_BLOCK_HOOK) or []:
		reason = frappe.get_attr(fn)("shopify", keys, email=email, ordered_at=ordered_at)
		if reason:
			return reason
	return None


def log_blocked(reason, method=None, shopify_account=None):
	"""A skip line without the payload and without an error status (no heartbeat alarm)."""
	return create_log(
		module_def=MODULE_NAME,
		status="Skipped",
		message=reason,
		method=method,
		make_new=True,
		shopify_account=shopify_account,
	)


def order_id_from_log(method, request_data):
	"""The Shopify order id a log of an order webhook carries in its payload, else None.

	Refunds name the order in `order_id` (their own `id` is the refund); every orders/* topic is
	the order itself. Other logs (products, oauth, inventory) never point at an order - their `id`
	belongs to another resource and must not be looked up as one.
	"""
	key = ORDER_ID_KEY_BY_METHOD.get(method or "")
	if not key or not request_data:
		return None
	try:
		payload = json.loads(request_data) if isinstance(request_data, str) else request_data
	except ValueError:
		return None
	order_id = payload.get(key) if isinstance(payload, dict) else None
	return cstr(order_id) if order_id else None


def sales_order_for_log(method, request_data):
	order_id = order_id_from_log(method, request_data)
	if not order_id:
		return None
	return frappe.db.get_value("Sales Order", {ORDER_ID_FIELD: order_id}, "name")


def link_log_to_sales_order(doc, method=None):
	"""Ecommerce Integration Log validate: fill `sales_order`, so the order lists its logs under
	Connections. Runs on every save until it finds the order - the orders/create log gets it when the
	sync reports Success, a rolled back sync finds nothing and stays empty.

	Silent on a site whose log has no such column yet (new code before its migrate): a webhook log that
	fails to save is a lost webhook."""
	if doc.get("integration") != MODULE_NAME or doc.get("sales_order") or not doc.meta.has_field("sales_order"):
		return
	doc.sales_order = sales_order_for_log(doc.get("method"), doc.get("request_data"))


def migrate_from_old_connector(payload=None, request_id=None):
	"""This function is called to migrate data from old connector to new connector."""

	if request_id:
		log = frappe.get_doc("Ecommerce Integration Log", request_id)
	else:
		log = create_shopify_log(
			status="Queued",
			method="ecommerce_integrations.shopify.utils.migrate_from_old_connector",
		)

	frappe.enqueue(
		method=_migrate_items_to_ecommerce_item,
		queue="long",
		is_async=True,
		log=log,
	)


def ensure_old_connector_is_disabled():
	# try:
	# 	old_setting = frappe.get_doc(OLD_SETTINGS_DOCTYPE)
	# except Exception:
	# 	frappe.clear_last_message()
	# 	return

	# if old_setting.enable_shopify:
	# 	link = frappe.utils.get_link_to_form(OLD_SETTINGS_DOCTYPE, OLD_SETTINGS_DOCTYPE)
	# 	msg = _("Please disable old Shopify integration from {0} to proceed.").format(link)
	# 	frappe.throw(msg)
	pass


def _migrate_items_to_ecommerce_item(log):
	shopify_fields = ["shopify_product_id", "shopify_variant_id"]

	for field in shopify_fields:
		if not frappe.db.exists({"doctype": "Custom Field", "fieldname": field}):
			return

	items = _get_items_to_migrate()

	try:
		_create_ecommerce_items(items)
	except Exception:
		log.status = "Error"
		log.traceback = frappe.get_traceback()
		log.save()
		return
	account_name = get_user_shopify_account().name
	frappe.db.set_value(ACCOUNT_DOCTYPE, account_name, "is_old_data_migrated", 1)
	log.status = "Success"
	log.save()


def _get_items_to_migrate() -> list[_dict]:
	"""get all list of items that have shopify fields but do not have associated ecommerce item."""

	old_data = frappe.db.sql(
		"""SELECT item.name as erpnext_item_code, shopify_product_id, shopify_variant_id, item.variant_of, item.has_variants
			FROM tabItem item
			LEFT JOIN `tabEcommerce Item` ei on ei.erpnext_item_code = item.name
			WHERE ei.erpnext_item_code IS NULL AND shopify_product_id IS NOT NULL""",
		as_dict=True,
	)

	return old_data or []


def _create_ecommerce_items(items: list[_dict]) -> None:
	for item in items:
		if not all((item.erpnext_item_code, item.shopify_product_id, item.shopify_variant_id)):
			continue

		ecommerce_item = frappe.get_doc(
			{
				"doctype": "Ecommerce Item",
				"integration": MODULE_NAME,
				"erpnext_item_code": item.erpnext_item_code,
				"integration_item_code": item.shopify_product_id,
				"variant_id": item.shopify_variant_id,
				"variant_of": item.variant_of,
				"has_variants": item.has_variants,
			}
		)
		ecommerce_item.save()
