import json
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

import frappe
import shopify
from frappe.database.schema import DbColumn

from ecommerce_integrations.shopify import fulfillment_push as sf


class TestCarrierNames(unittest.TestCase):
	def test_marello_codes_map_to_shopify_carriers(self):
		self.assertEqual(sf.carrier_name("DHL"), "DHL")
		self.assertEqual(sf.carrier_name("wpost_intl_prem"), "Deutsche Post")
		self.assertEqual(sf.carrier_name("manual_shipping_dpd"), "DPD")
		self.assertEqual(sf.carrier_name("dhl_express"), "DHL Express")

	def test_unknown_text_passes_through_and_empty_is_none(self):
		self.assertEqual(sf.carrier_name(" Kurier Meier "), "Kurier Meier")
		self.assertIsNone(sf.carrier_name(""))
		self.assertIsNone(sf.carrier_name(None))


class TestFulfillmentPayload(unittest.TestCase):
	def orders(self):
		return [
			{
				"id": 11,
				"status": "open",
				"supported_actions": ["create_fulfillment", "hold"],
				"line_items": [
					{"id": 101, "fulfillable_quantity": 1},
					{"id": 102, "fulfillable_quantity": 0},
				],
			},
			{"id": 12, "status": "closed", "line_items": [{"id": 103, "fulfillable_quantity": 1}]},
			{
				"id": 13,
				"status": "on_hold",
				"supported_actions": ["release_hold"],
				"line_items": [{"id": 104, "fulfillable_quantity": 1}],
			},
		]

	def test_only_open_orders_with_fulfillable_lines_are_used(self):
		self.assertEqual(
			sf.open_fulfillment_orders(self.orders()),
			[{"fulfillment_order_id": 11, "fulfillment_order_line_items": [{"id": 101, "quantity": 1}]}],
		)

	def test_payload_carries_tracking_and_notifies_the_customer(self):
		payload = sf.fulfillment_payload(self.orders(), "00340434161094055555", "DHL")
		self.assertEqual(payload["tracking_info"], {"number": "00340434161094055555", "company": "DHL"})
		self.assertTrue(payload["notify_customer"])
		self.assertEqual(payload["line_items_by_fulfillment_order"][0]["fulfillment_order_id"], 11)

	def test_payload_can_keep_the_shop_from_mailing_the_customer(self):
		payload = sf.fulfillment_payload(self.orders(), "1", "DHL", notify_customer=False)
		self.assertIs(payload["notify_customer"], False)

	def test_nothing_open_means_no_payload(self):
		self.assertIsNone(
			sf.fulfillment_payload([{"id": 12, "status": "closed", "line_items": []}], "1", "DHL")
		)


class TestPushFulfillment(unittest.TestCase):
	"""push_fulfillment against a mocked Shopify API: what the shop is told about the customer mail."""

	def push(self, **account):
		so = mock.Mock()
		so.name = "SO-1"
		so.get = {"shopify_order_id": "77", "shopify_account": "shop"}.get
		fulfillment_order = mock.Mock()
		fulfillment_order.to_dict.return_value = {
			"id": 11,
			"status": "open",
			"line_items": [{"id": 101, "fulfillable_quantity": 1}],
		}
		with (
			mock.patch.object(sf.frappe, "get_doc", return_value=frappe._dict(account)),
			mock.patch(
				"ecommerce_integrations.shopify.connection.get_temp_session_context",
				return_value=nullcontext(),
			),
			mock.patch.object(shopify.FulfillmentOrders, "find", return_value=[fulfillment_order]),
			# create=True: ShopifyAPI 12.4.0 does not export FulfillmentV2 from the package top level.
			mock.patch.object(shopify, "FulfillmentV2", create=True) as fulfillment,
		):
			fulfillment.return_value.save.return_value = True
			fulfillment.return_value.id = 555
			result = sf.push_fulfillment(so, "1", "DHL")
		return result, fulfillment

	def notified(self, **account):
		result, fulfillment = self.push(sync_delivery_note=1, **account)
		self.assertEqual(result, "555")
		return fulfillment.call_args[0][0]["notify_customer"]

	def test_switch_on_lets_the_shop_mail_the_customer(self):
		self.assertIs(self.notified(notify_customer_on_fulfillment=1), True)

	def test_switch_off_creates_the_fulfillment_without_a_mail(self):
		self.assertIs(self.notified(notify_customer_on_fulfillment=0), False)

	def test_a_site_before_migrate_keeps_mailing(self):
		self.assertIs(self.notified(), True)
		self.assertIs(self.notified(notify_customer_on_fulfillment=None), True)

	def test_no_fulfillment_at_all_while_the_sync_is_off(self):
		result, fulfillment = self.push(sync_delivery_note=0, notify_customer_on_fulfillment=1)
		self.assertIsNone(result)
		fulfillment.assert_not_called()


class TestNotifyCustomerField(unittest.TestCase):
	def field(self):
		path = Path(sf.__file__).parent / "doctype/shopify_account/shopify_account.json"
		meta = json.loads(path.read_text())
		self.assertIn("notify_customer_on_fulfillment", meta["field_order"])
		return next(f for f in meta["fields"] if f["fieldname"] == "notify_customer_on_fulfillment")

	def test_field_is_shown_only_with_the_fulfillment_sync(self):
		self.assertEqual(self.field()["depends_on"], "eval:doc.sync_delivery_note==1")

	def test_existing_accounts_get_the_switch_turned_on_by_migrate(self):
		"""ADD COLUMN ... NOT NULL DEFAULT 1 fills existing rows with 1, so no patch is needed."""
		field = self.field()
		column = DbColumn(
			table=None,
			fieldname=field["fieldname"],
			fieldtype=field["fieldtype"],
			length=None,
			default=field["default"],
			set_index=0,
			options=None,
			unique=0,
			precision=None,
			not_nullable=0,
		)
		with mock.patch("frappe.database.schema.get_definition", return_value="tinyint(4)"):
			self.assertEqual(column.get_definition(), "tinyint(4) NOT NULL DEFAULT 1")
