import io
import json
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock
from urllib.error import HTTPError

import frappe
import shopify
from frappe.database.schema import DbColumn
from pyactiveresource.connection import Connection

from ecommerce_integrations.shopify import fulfillment_push as sf
from ecommerce_integrations.shopify.constants import API_VERSION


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


class FakeResponse(io.BytesIO):
	"""As much of an http.client.HTTPResponse as pyactiveresource reads."""

	msg = "OK"
	headers: ClassVar[dict] = {"Content-Type": "application/json"}

	def __init__(self, code, body):
		super().__init__(json.dumps(body).encode())
		self.code = code


class TestPushFulfillment(unittest.TestCase):
	"""push_fulfillment through the real Shopify library; only the socket (Connection._urlopen) is
	replaced, so a class or method the library does not have fails here as it would in the shop."""

	FULFILLMENT_ORDER: ClassVar[dict] = {
		"id": 11,
		"status": "open",
		"supported_actions": ["create_fulfillment"],
		"line_items": [{"id": 101, "quantity": 2, "fulfillable_quantity": 1}],
	}
	CREATED: ClassVar[tuple] = (201, {"fulfillment": {"id": 555, "status": "success"}})

	def push(self, created=CREATED, orders=None, **account):
		self.requests = []
		orders = [self.FULFILLMENT_ORDER] if orders is None else orders

		def urlopen(connection, request):
			body = json.loads(request.data) if request.data else None
			self.requests.append((request.get_method(), request.full_url, body))
			if request.get_method() == "GET":
				return FakeResponse(200, {"fulfillment_orders": orders})
			code, answer = created
			if code >= 400:  # urllib raises these, the library turns them into its own errors
				raise HTTPError(request.full_url, code, "refused", {}, FakeResponse(code, answer))
			return FakeResponse(code, answer)

		self.so = mock.Mock()
		self.so.name = "SO-1"
		self.so.get = {"shopify_order_id": "77", "shopify_account": "shop"}.get
		account = frappe._dict({"sync_delivery_note": 1, "shopify_url": "example.myshopify.com", **account})
		account.get_password = lambda field: "token"
		self.addCleanup(shopify.ShopifyResource.clear_session)
		with (
			mock.patch.object(sf.frappe, "get_doc", return_value=account),
			mock.patch.object(sf.frappe, "log_error"),
			mock.patch.object(sf.frappe, "get_traceback", return_value=""),
			mock.patch.object(Connection, "_urlopen", urlopen),
		):
			return sf.push_fulfillment(self.so, "1", "DHL")

	def note(self):
		return self.so.add_comment.call_args[0][1]

	def notified(self, **account):
		self.assertEqual(self.push(**account), "555", self.note())
		return self.requests[1][2]["fulfillment"]["notify_customer"]

	def test_the_requests_shopify_receives(self):
		self.assertEqual(self.push(notify_customer_on_fulfillment=0), "555", self.note())
		base = f"https://example.myshopify.com/admin/api/{API_VERSION}"
		self.assertEqual(
			self.requests,
			[
				("GET", f"{base}/orders/77/fulfillment_orders.json", None),
				(
					"POST",
					f"{base}/fulfillments.json",
					{
						"fulfillment": {
							"line_items_by_fulfillment_order": [
								{
									"fulfillment_order_id": 11,
									"fulfillment_order_line_items": [{"id": 101, "quantity": 1}],
								}
							],
							"notify_customer": False,
							"tracking_info": {"number": "1", "company": "DHL"},
						}
					},
				),
			],
		)
		self.so.db_set.assert_called_once_with(sf.FULFILLMENT_ID_FIELD, "555", update_modified=False)

	def test_switch_on_lets_the_shop_mail_the_customer(self):
		self.assertIs(self.notified(notify_customer_on_fulfillment=1), True)

	def test_switch_off_creates_the_fulfillment_without_a_mail(self):
		self.assertIs(self.notified(notify_customer_on_fulfillment=0), False)

	def test_a_site_before_migrate_keeps_mailing(self):
		self.assertIs(self.notified(), True)
		self.assertIs(self.notified(notify_customer_on_fulfillment=None), True)

	def test_no_request_at_all_while_the_sync_is_off(self):
		self.assertIsNone(self.push(sync_delivery_note=0, notify_customer_on_fulfillment=1))
		self.assertEqual(self.requests, [])

	def test_an_order_the_shop_already_shipped_is_left_alone(self):
		self.assertIsNone(self.push(orders=[{**self.FULFILLMENT_ORDER, "status": "closed"}]))
		self.assertEqual([r[0] for r in self.requests], ["GET"])
		self.so.db_set.assert_called_once_with(
			sf.FULFILLMENT_ID_FIELD, "already-fulfilled", update_modified=False
		)

	def test_only_closed_and_cancelled_orders_count_as_shipped(self):
		done = [{**self.FULFILLMENT_ORDER, "status": status} for status in ("closed", "cancelled")]
		self.assertIsNone(self.push(orders=done))
		self.so.db_set.assert_called_once_with(
			sf.FULFILLMENT_ID_FIELD, "already-fulfilled", update_modified=False
		)

	def test_an_unfinished_order_that_accepts_nothing_is_an_error_that_can_be_retried(self):
		for status in ("on_hold", "scheduled", "incomplete"):
			with self.subTest(status=status):
				waiting = {**self.FULFILLMENT_ORDER, "status": status, "supported_actions": ["release_hold"]}
				self.assertIsNone(self.push(orders=[{**self.FULFILLMENT_ORDER, "status": "closed"}, waiting]))
				self.assertEqual([r[0] for r in self.requests], ["GET"])
				self.assertIn("NICHT angelegt", self.note())
				self.assertIn(status, self.note())
				self.assertNotIn("closed", self.note())
				self.so.db_set.assert_not_called()

	def test_the_reason_of_a_refusal_reaches_the_order(self):
		reason = "All fulfillment orders must be open"
		for errors in ([reason], {"base": [reason]}, reason):
			with self.subTest(errors=errors):
				self.assertIsNone(self.push(created=(422, {"errors": errors})))
				self.assertEqual(self.note(), f"Shopify: Shopify-Fulfillment NICHT angelegt: {reason}")
				self.so.db_set.assert_not_called()

	def test_no_fulfillment_orders_at_all_is_an_error_that_can_be_retried(self):
		"""Shopify answers a missing scope with an empty list, not with an error."""
		self.assertIsNone(self.push(orders=[]))
		self.assertEqual([r[0] for r in self.requests], ["GET"])
		self.assertIn("NICHT angelegt", self.note())
		self.assertIn("write_merchant_managed_fulfillment_orders", self.note())
		self.so.db_set.assert_not_called()

	def test_a_missing_permission_does_not_raise(self):
		self.assertIsNone(self.push(created=(403, {"errors": "scope missing"})))
		self.assertIn("NICHT angelegt", self.note())
		self.so.db_set.assert_not_called()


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
