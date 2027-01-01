# Copyright (c) 2024, Frappe and contributors
# For license information, please see LICENSE

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.utils import get_datetime
from shopify.collection import PaginatedIterator
from shopify.resources import Location

from ecommerce_integrations.controllers.setting import (
	ERPNextWarehouse,
	IntegrationWarehouse,
	SettingController,
)
from ecommerce_integrations.shopify import connection
from ecommerce_integrations.shopify.constants import (
	ACCOUNT_DOCTYPE,
	ADDRESS_ID_FIELD,
	CONTACT_MARKETING_CONSENT_AT_FIELD,
	CONTACT_MARKETING_OPT_IN_LEVEL_FIELD,
	CONTACT_MARKETING_STATE_FIELD,
	CUSTOMER_ID_FIELD,
	FULLFILLMENT_ID_FIELD,
	ITEM_SELLING_RATE_FIELD,
	ORDER_ACCOUNT_FIELD,
	ORDER_FINANCIAL_STATUS_FIELD,
	ORDER_ID_FIELD,
	ORDER_ITEM_DISCOUNT_FIELD,
	ORDER_ITEM_PERSONALIZATION_SECTION,
	ORDER_ITEM_PERSONALIZED_FIELD,
	ORDER_ITEM_PROPERTIES_FIELD,
	ORDER_ITEM_SKU_FIELD,
	ORDER_FULFILLMENT_ID_FIELD,
	ORDER_NUMBER_FIELD,
	ORDER_PAYMENT_GATEWAY_FIELD,
	ORDER_PLACED_AT_FIELD,
	ORDER_STATUS_FIELD,
	RATE_PRECISION,
	SUPPLIER_ID_FIELD,
)
from ecommerce_integrations.shopify.oauth import validate_oauth_credentials
from ecommerce_integrations.shopify.utils import (
	ensure_old_connector_is_disabled,
	migrate_from_old_connector,
)

# Raw order fields the B2C app's section "Sales Channel" repeats (get_custom_fields).
SHOWN_WITHOUT_SALES_CHANNEL = "eval:!doc.sales_channel"


class ShopifyAccount(SettingController):
	def is_enabled(self) -> bool:
		return bool(self.enable_shopify)

	def _get_password_safe(self, fieldname: str) -> str:
		"""Get a password field without raising on new/unsaved docs."""
		try:
			if not self.name or self.is_new():
				return ""
			password = self.get_password(fieldname, raise_exception=False)
			return password if password else ""
		except Exception:
			return ""

	def validate(self):
		# TODO: uncomment
		# ensure_old_connector_is_disabled()

		if self.shopify_url:
			self.shopify_url = self.shopify_url.replace("https://", "").replace("http://", "")

		self._set_default_authentication_method()
		self._validate_authentication_fields()
		self._validate_oauth_credentials_if_needed()
		self._handle_webhooks()
		self._validate_warehouse_links()
		self._initalize_default_values()

		if self.is_enabled():
			setup_custom_fields()

	def on_update(self):
		if self.is_enabled() and not self.is_old_data_migrated:
			migrate_from_old_connector()

	def before_save(self):
		"""Pre-generate the OAuth token on credential changes for better UX. Falls back to on-demand."""
		if not self.is_enabled():
			return

		if self.authentication_method == "OAuth 2.0 Client Credentials":
			current_token = self._get_password_safe("oauth_access_token")
			if (
				self.has_value_changed("client_id")
				or self.has_value_changed("client_secret")
				or not current_token
			):
				try:
					self._get_or_generate_oauth_token()
				except Exception:
					pass

	def _set_default_authentication_method(self):
		if not self.authentication_method:
			self.authentication_method = "Static Token"

	def _validate_authentication_fields(self):
		if not self.is_enabled():
			return

		if self.authentication_method == "Static Token":
			if not self._get_password_safe("password"):
				frappe.throw(_("Password / Access Token is required for Static Token authentication"))
			if not self.shared_secret:
				frappe.throw(_("Shared secret / API Secret is required for Static Token authentication"))

		elif self.authentication_method == "OAuth 2.0 Client Credentials":
			if not self.client_id:
				frappe.throw(_("Client ID is required for OAuth 2.0 authentication"))
			if not self._get_password_safe("client_secret"):
				frappe.throw(_("Client Secret is required for OAuth 2.0 authentication"))

	def _validate_oauth_credentials_if_needed(self):
		if not self.is_enabled():
			return
		if self.authentication_method != "OAuth 2.0 Client Credentials":
			return

		if self.has_value_changed("client_id") or self.has_value_changed("client_secret"):
			client_secret = self._get_password_safe("client_secret")
			if not client_secret:
				return  # caught by _validate_authentication_fields

			validate_oauth_credentials(self.shopify_url, self.client_id, client_secret)
			frappe.msgprint(
				_("OAuth credentials validated successfully. Token will be auto-generated on save."),
				indicator="green",
				alert=True,
			)

	def _get_or_generate_oauth_token(self) -> str:
		"""Return a valid OAuth token, refreshing if missing/expired."""
		from ecommerce_integrations.shopify.oauth import is_token_valid, refresh_oauth_token

		current_token = self._get_password_safe("oauth_access_token")
		if current_token and is_token_valid(self.token_expires_at):
			return current_token

		try:
			return refresh_oauth_token(self)
		except Exception as e:
			frappe.throw(
				_("Failed to generate OAuth token: {0}").format(str(e)),
				title=_("OAuth Authentication Error"),
			)

	def _get_webhook_password(self) -> str:
		"""Return the access token to use when calling Shopify for webhook ops."""
		if self.authentication_method == "OAuth 2.0 Client Credentials":
			return self._get_or_generate_oauth_token()
		return self.get_password("password")

	def _handle_webhooks(self):
		if self.is_enabled() and not self.webhooks:
			new_webhooks = connection.register_webhooks(self.shopify_url, self._get_webhook_password())

			if not new_webhooks:
				msg = _("Failed to register webhooks with Shopify.") + "<br>"
				msg += _("Please check credentials and retry.") + " "
				msg += _("Disabling and re-enabling the integration might also help.")
				frappe.throw(msg)

			for webhook in new_webhooks:
				self.append("webhooks", {"webhook_id": webhook.id, "method": webhook.topic})

		elif not self.is_enabled():
			# Use whichever token we still have; for OAuth use the cached one (don't refresh on disable)
			if self.authentication_method == "OAuth 2.0 Client Credentials":
				password = self._get_password_safe("oauth_access_token")
			else:
				password = self._get_password_safe("password")

			if password:
				connection.unregister_webhooks(self.shopify_url, password)

			self.webhooks = list()  # remove all webhooks

	def _validate_warehouse_links(self):
		for wh_map in self.shopify_warehouse_mapping:
			if not wh_map.erpnext_warehouse:
				frappe.throw(_("ERPNext warehouse required in warehouse map table."))

	def _initalize_default_values(self):
		if not self.last_inventory_sync:
			self.last_inventory_sync = get_datetime("1970-01-01")

	@frappe.whitelist()
	@connection.temp_shopify_session(lambda self: self.shopify_url)
	def update_location_table(self):
		"""Fetch locations from shopify and add it to child table so user can
		map it with correct ERPNext warehouse."""

		self.shopify_warehouse_mapping = []
		for locations in PaginatedIterator(Location.find()):
			for location in locations:
				self.append(
					"shopify_warehouse_mapping",
					{"shopify_location_id": location.id, "shopify_location_name": location.name},
				)

	def get_shopify_locations(self):
		"""Fetch locations from shopify and add it to child table so user can
		map it with correct ERPNext warehouse."""
		result = []
		with connection.get_temp_session_context(self):
			for locations in PaginatedIterator(Location.find()):
				for location in locations:
					result.append(location)
			return result

	def get_erpnext_warehouses(self) -> list[ERPNextWarehouse]:
		return [wh_map.erpnext_warehouse for wh_map in self.shopify_warehouse_mapping]

	def get_erpnext_to_integration_wh_mapping(self) -> dict[ERPNextWarehouse, IntegrationWarehouse]:
		return {
			wh_map.erpnext_warehouse: wh_map.shopify_location_id for wh_map in self.shopify_warehouse_mapping
		}

	def get_integration_to_erpnext_wh_mapping(self) -> dict[IntegrationWarehouse, ERPNextWarehouse]:
		return {
			wh_map.shopify_location_id: wh_map.erpnext_warehouse for wh_map in self.shopify_warehouse_mapping
		}


def get_custom_fields():
	"""Field definitions of this app on ERPNext doctypes (pure; setup_custom_fields applies them)."""
	custom_fields = {
		"Item": [
			dict(
				fieldname=ITEM_SELLING_RATE_FIELD,
				label="Shopify Selling Rate",
				fieldtype="Currency",
				insert_after="standard_rate",
			)
		],
		"Customer": [
			dict(
				fieldname=CUSTOMER_ID_FIELD,
				label="Shopify Customer Id",
				fieldtype="Data",
				insert_after="series",
				read_only=1,
				print_hide=1,
				unique=1,
			)
		],
		"Supplier": [
			dict(
				fieldname=SUPPLIER_ID_FIELD,
				label="Shopify Supplier Id",
				fieldtype="Data",
				insert_after="supplier_name",
				read_only=1,
				print_hide=1,
			)
		],
		"Contact": [
			# Consent evidence next to frappe's own unsubscribed flag, which is derived from it.
			dict(
				fieldname=CONTACT_MARKETING_STATE_FIELD,
				label="Shopify Email Marketing State",
				fieldtype="Data",
				insert_after="unsubscribed",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=CONTACT_MARKETING_OPT_IN_LEVEL_FIELD,
				label="Shopify Email Marketing Opt-in Level",
				fieldtype="Data",
				insert_after=CONTACT_MARKETING_STATE_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=CONTACT_MARKETING_CONSENT_AT_FIELD,
				label="Shopify Email Marketing Consent Updated At",
				fieldtype="Datetime",
				insert_after=CONTACT_MARKETING_OPT_IN_LEVEL_FIELD,
				read_only=1,
				print_hide=1,
			),
		],
		"Address": [
			dict(
				fieldname=ADDRESS_ID_FIELD,
				label="Shopify Address Id",
				fieldtype="Data",
				insert_after="fax",
				read_only=1,
				print_hide=1,
			)
		],
		"Sales Order": [
			# Number, account, gateway and order time repeat what the B2C app's section "Sales Channel"
			# shows once an order carries a channel (user 2026-09-17): the form hides them there and
			# keeps them for orders without one. Stored either way - the connector reads them.
			# Data + unique: Shopify retries a webhook up to 19 times over 48 h whenever the 200
			# is late; the "does it exist" check in sync_sales_order is a race between two workers.
			# The unique index is the guard that survives that race (IDs are 64-bit, < 140 chars).
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Data",
				insert_after="title",
				read_only=1,
				print_hide=1,
				unique=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
				depends_on=SHOWN_WITHOUT_SALES_CHANNEL,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_NUMBER_FIELD,
				read_only=1,
				print_hide=1,
			),
			# Raw connector field; the list filters on the channel neutral `sales_channel`
			# (b2c.channel) since 2026-09-08, so no standard filter here.
			dict(
				fieldname=ORDER_ACCOUNT_FIELD,
				label="Shopify Account",
				fieldtype="Link",
				options=ACCOUNT_DOCTYPE,
				insert_after=ORDER_STATUS_FIELD,
				read_only=1,
				print_hide=1,
				in_standard_filter=0,
				depends_on=SHOWN_WITHOUT_SALES_CHANNEL,
			),
			dict(
				fieldname=ORDER_FINANCIAL_STATUS_FIELD,
				label="Shopify Financial Status",
				fieldtype="Data",
				insert_after=ORDER_ACCOUNT_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_PAYMENT_GATEWAY_FIELD,
				label="Shopify Payment Gateway",
				fieldtype="Data",
				insert_after=ORDER_FINANCIAL_STATUS_FIELD,
				read_only=1,
				print_hide=1,
				depends_on=SHOWN_WITHOUT_SALES_CHANNEL,
			),
			dict(
				fieldname=ORDER_PLACED_AT_FIELD,
				label="Shopify Ordered At",
				fieldtype="Datetime",
				insert_after=ORDER_PAYMENT_GATEWAY_FIELD,
				read_only=1,
				print_hide=1,
				depends_on=SHOWN_WITHOUT_SALES_CHANNEL,
			),
			dict(
				fieldname=ORDER_FULFILLMENT_ID_FIELD,
				label="Shopify Fulfillment Id",
				fieldtype="Data",
				insert_after=ORDER_PLACED_AT_FIELD,
				read_only=1,
				print_hide=1,
				allow_on_submit=1,
				description="Fulfillment created in the shop when the order shipped (fulfillment_push).",
			),
		],
		"Sales Order Item": [
			dict(
				fieldname=ORDER_ITEM_DISCOUNT_FIELD,
				label="Shopify Discount per unit",
				fieldtype="Float",
				insert_after="discount_and_margin",
				read_only=1,
			),
			# The personalization is what the order is about: give it a section of its own at
			# the top of the row form. Placed after the discount field it sat inside "Discount
			# and Margin", a section that stays collapsed for lines without a discount - staff
			# never found it there. The grid shows only the derived yes/no flag; the properties
			# themselves are read in the row form.
			dict(
				fieldname=ORDER_ITEM_PERSONALIZATION_SECTION,
				label="Personalization",
				fieldtype="Section Break",
				insert_after="item_name",
			),
			dict(
				fieldname=ORDER_ITEM_PERSONALIZED_FIELD,
				label="Personalisierung",
				fieldtype="Check",
				insert_after=ORDER_ITEM_PERSONALIZATION_SECTION,
				read_only=1,
				print_hide=1,
				in_list_view=1,
				columns=2,
			),
			dict(
				fieldname=ORDER_ITEM_PROPERTIES_FIELD,
				label="Shopify Line Item Properties",
				fieldtype="Long Text",
				insert_after=ORDER_ITEM_PERSONALIZED_FIELD,
				read_only=1,
				print_hide=1,
				in_list_view=0,
				columns=0,
			),
			dict(
				fieldname=ORDER_ITEM_SKU_FIELD,
				label="Shopify SKU (verkauft)",
				fieldtype="Data",
				insert_after=ORDER_ITEM_PROPERTIES_FIELD,
				read_only=1,
				print_hide=1,
				no_copy=1,
			),
		],
		"Delivery Note": [
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_NUMBER_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=FULLFILLMENT_ID_FIELD,
				label="Shopify Fulfillment Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
		],
		"Sales Invoice": [
			dict(
				fieldname=ORDER_ID_FIELD,
				label="Shopify Order Id",
				fieldtype="Small Text",
				insert_after="title",
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_NUMBER_FIELD,
				label="Shopify Order Number",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
			dict(
				fieldname=ORDER_STATUS_FIELD,
				label="Shopify Order Status",
				fieldtype="Small Text",
				insert_after=ORDER_ID_FIELD,
				read_only=1,
				print_hide=1,
			),
		],
	}

	# PR #374 writes custom_company on Item, Customer and Item Group, and lets
	# Ecommerce Item fetch from Item.custom_company -- but it never creates the
	# field. Without it, inserting an Ecommerce Item fails on a clean site with
	# "Unknown column 'custom_company'". Reported upstream; remove once shipped.
	company_field = dict(
		fieldname="custom_company",
		label="Company",
		fieldtype="Link",
		options="Company",
		read_only=1,
		print_hide=1,
	)
	for doctype in ("Item", "Customer", "Item Group"):
		custom_fields.setdefault(doctype, []).append(company_field)

	return custom_fields


# Fields that moved into this connector from the B2C app (2026-09-08): copied once, old definition dropped.
LEGACY_ORDER_FIELDS = {"b2c_shopify_fulfillment_id": ORDER_FULFILLMENT_ID_FIELD}


def after_migrate():
	"""Keep the custom fields current on a site that has an account (they used to be created on
	account save only) and carry the renamed field over."""
	if not frappe.db.count("Shopify Account"):
		return
	setup_custom_fields()
	for old, new in LEGACY_ORDER_FIELDS.items():
		if not frappe.db.exists("Custom Field", f"Sales Order-{old}"):
			continue
		if frappe.db.has_column("Sales Order", old) and frappe.db.has_column("Sales Order", new):
			frappe.db.sql(
				f"update `tabSales Order` set `{new}` = `{old}` where ifnull(`{new}`, '') = '' and ifnull(`{old}`, '') <> ''"
			)
		frappe.delete_doc("Custom Field", f"Sales Order-{old}", ignore_permissions=True, force=True)
	frappe.clear_cache(doctype="Sales Order")


def setup_custom_fields():
	create_custom_fields(get_custom_fields())

	# The items grid is 10 columns wide and the standard columns already fill it. The delivery
	# date says nothing on a marketplace order (it is the import date plus a default), so it
	# yields its place to the personalization; it stays available in the row form.
	make_property_setter(
		"Sales Order Item", "delivery_date", "in_list_view", 0, "Check", validate_fields_for_doctype=False
	)
	keep_rate_decimals()


def keep_rate_decimals():
	"""Rounded to the cent, a unit price times the quantity misses the line the customer paid
	(order._get_item_price). Invoice and delivery note copy the order's rate and round it again."""
	for doctype in ("Sales Order Item", "Sales Invoice Item", "Delivery Note Item"):
		make_property_setter(
			doctype, "rate", "precision", RATE_PRECISION, "Select", validate_fields_for_doctype=False
		)
