import io
import json
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta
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

DHL_TRACKING = {"number": "1", "company": "DHL Paket", "url": sf.TRACKING_URLS["DHL Paket"].format(number="1")}


class TestCarrierNames(unittest.TestCase):
	def test_marello_codes_map_to_shopify_carriers(self):
		for code in ("DHL", "dhl", "dhl_intl", "dhl_national", "manual_shipping_dhl"):
			self.assertEqual(sf.carrier_name(code), "DHL Paket", code)
		self.assertEqual(sf.carrier_name("wpost_intl_prem"), "Deutsche Post")
		self.assertEqual(sf.carrier_name("manual_shipping_dpd"), "DPD")
		for code in ("dhl_express", "DHL Express", "dhl_express_12"):
			self.assertEqual(sf.carrier_name(code), "DHL Express", code)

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
			[[{"fulfillment_order_id": 11, "fulfillment_order_line_items": [{"id": 101, "quantity": 1}]}]],
		)

	def test_a_line_without_open_units_is_never_reported_with_its_full_quantity(self):
		def lines(*rows):
			return [{"id": 11, "status": "open", "line_items": list(rows)}]

		shipped = {"id": 101, "quantity": 3, "fulfillable_quantity": 0}
		rest = {"id": 102, "quantity": 3, "fulfillable_quantity": 2}
		self.assertEqual(
			sf.open_fulfillment_orders(lines(shipped, rest))[0][0]["fulfillment_order_line_items"],
			[{"id": 102, "quantity": 2}],
		)
		self.assertEqual(sf.open_fulfillment_orders(lines(shipped)), [])
		self.assertEqual(sf.waiting_statuses(lines(shipped)), [])
		without_field = sf.open_fulfillment_orders(lines({"id": 103, "quantity": 3}))
		self.assertEqual(without_field[0][0]["fulfillment_order_line_items"], [{"id": 103, "quantity": 3}])

	def test_payload_carries_tracking_and_notifies_the_customer(self):
		[payload] = sf.fulfillment_payloads(self.orders(), "00340434161094055555", "DHL")
		self.assertEqual(
			payload["tracking_info"],
			{
				"number": "00340434161094055555",
				"company": "DHL Paket",
				"url": "https://www.dhl.de/de/privatkunden/pakete-empfangen/verfolgen.html?piececode=00340434161094055555",
			},
		)
		self.assertTrue(payload["notify_customer"])
		self.assertEqual(payload["line_items_by_fulfillment_order"][0]["fulfillment_order_id"], 11)

	def test_only_a_dhl_parcel_brings_its_own_link(self):
		for carrier, company in (
			("DHL Express", "DHL Express"),
			("Deutsche Post", "Deutsche Post"),
			("DPD", "DPD"),
			("UPS", "UPS"),
			("Hermes", "Hermes"),
			("GLS", "GLS"),
			("Kurier Meier", "Kurier Meier"),
		):
			[payload] = sf.fulfillment_payloads(self.orders(), "1", carrier)
			self.assertEqual(payload["tracking_info"], {"number": "1", "company": company})
		[payload] = sf.fulfillment_payloads(self.orders(), "1")
		self.assertEqual(payload["tracking_info"], {"number": "1"})
		[payload] = sf.fulfillment_payloads(self.orders(), " 1 &x=2", "DHL")
		self.assertTrue(payload["tracking_info"]["url"].endswith("?piececode=1%20%26x%3D2"))

	def test_payload_can_keep_the_shop_from_mailing_the_customer(self):
		[payload] = sf.fulfillment_payloads(self.orders(), "1", "DHL", notify_customer=False)
		self.assertIs(payload["notify_customer"], False)

	def test_nothing_open_means_no_payload(self):
		self.assertEqual(
			sf.fulfillment_payloads([{"id": 12, "status": "closed", "line_items": []}], "1", "DHL"), []
		)


class FakeResponse(io.BytesIO):
	"""As much of an http.client.HTTPResponse as pyactiveresource reads."""

	msg = "OK"
	headers: ClassVar[dict] = {"Content-Type": "application/json"}

	def __init__(self, code, body):
		super().__init__(json.dumps(body).encode())
		self.code = code


class ShopTestCase(unittest.TestCase):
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
		self.so = mock.Mock()
		self.so.name = "SO-1"
		self.so.get = {"shopify_order_id": "77", "shopify_account": "shop"}.get
		with (
			self.shop(created, orders, **account),
			mock.patch.object(sf, "queue_retry") as self.queued,
		):
			return sf.push_fulfillment(self.so, "1", "DHL")

	@contextmanager
	def shop(self, created=CREATED, orders=None, get_doc=None, **account):
		self.requests = []
		orders = [self.FULFILLMENT_ORDER] if orders is None else orders

		def urlopen(connection, request):
			body = json.loads(request.data) if request.data else None
			self.requests.append((request.get_method(), request.full_url, body))
			if request.get_method() == "GET":
				return FakeResponse(200, {"fulfillment_orders": orders})
			code, answer = created(body["fulfillment"]) if callable(created) else created
			if code >= 400:  # urllib raises these, the library turns them into its own errors
				raise HTTPError(request.full_url, code, "refused", {}, FakeResponse(code, answer))
			return FakeResponse(code, answer)

		account = frappe._dict({"sync_delivery_note": 1, "shopify_url": "example.myshopify.com", **account})
		account.get_password = lambda field: "token"
		self.addCleanup(shopify.ShopifyResource.clear_session)
		with (
			mock.patch.object(
				sf.frappe,
				"get_doc",
				lambda doctype, *args, **kw: (
					account if doctype == "Shopify Account" else get_doc(doctype, *args, **kw)
				),
			),
			mock.patch.object(sf.frappe, "log_error") as self.log_error,
			mock.patch.object(sf.frappe, "get_traceback", return_value=""),
			mock.patch.object(Connection, "_urlopen", urlopen),
		):
			yield


class TestPushFulfillment(ShopTestCase):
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
							"tracking_info": DHL_TRACKING,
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

	def test_no_request_and_no_retry_while_the_sync_is_off(self):
		self.assertIsNone(self.push(sync_delivery_note=0, notify_customer_on_fulfillment=1))
		self.assertEqual(self.requests, [])
		self.queued.assert_not_called()

	def test_only_a_failed_attempt_is_queued(self):
		self.push()
		self.queued.assert_not_called()
		self.push(orders=[{**self.FULFILLMENT_ORDER, "status": "closed"}])
		self.queued.assert_not_called()
		self.push(created=(500, {}))
		self.assertEqual(self.queued.call_args[0][:3], (self.so, "1", "DHL"))
		self.assertIn("stündlich", self.note())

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
				self.assertIn(f"Shopify: Shopify-Fulfillment NICHT angelegt: {reason}. ", self.note())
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


class FakeLog(frappe._dict):
	"""An Ecommerce Integration Log row that lives in memory."""

	def insert(self, ignore_permissions=False):
		assert ignore_permissions  # the feedback user has no rights on the log
		self.table[self.name] = self

	def db_set(self, values):
		self.update(values)


class TestRetryFailed(ShopTestCase):
	"""First the failure, then the hourly job: the queue row, the order and the shop in memory."""

	NOW = datetime(2027, 1, 20, 12, 0)
	DOWN: ClassVar[tuple] = (500, {})

	def setUp(self):
		self.logs, self.orders = {}, {}
		self.db = mock.Mock()
		self.db.exists = lambda doctype, filters: next(iter(self.rows(filters)), None)
		self.clock = self.NOW
		for target, name, value in (
			(sf.frappe, "db", self.db),
			(sf.frappe, "get_all", self.get_all),
			(sf, "now_datetime", lambda: self.clock),
		):
			patcher = mock.patch.object(target, name, value)
			patcher.start()
			self.addCleanup(patcher.stop)

	def rows(self, filters):
		return [n for n, row in self.logs.items() if all(row.get(k) == v for k, v in filters.items())]

	def get_all(self, doctype, filters, pluck, order_by, limit):
		self.assertEqual((doctype, pluck, order_by), (sf.LOG_DOCTYPE, "name", "modified asc"))
		return self.rows(filters)[:limit]

	def get_doc(self, doctype, name=None, **kw):
		if isinstance(doctype, dict):
			row = FakeLog(doctype)
			row.update(name=f"log-{len(self.logs) + 1}", creation=self.clock, table=self.logs)
			return row
		if doctype == sf.LOG_DOCTYPE:
			return self.logs[name]
		return self.orders[name]

	def order(self, name="SO-1", **values):
		values = {"shopify_order_id": "77", "shopify_account": "shop", **values}
		so = mock.Mock(docstatus=1, values=values)
		so.name = name
		so.get = values.get
		so.db_set = lambda field, value, update_modified: values.__setitem__(field, value)
		self.orders[name] = so
		return so

	def ship(self, so, **shop):
		with self.shop(get_doc=self.get_doc, **shop):
			sf.on_shipped(so, tracking_number="1", carrier="DHL")

	def run_job(self, hours=1, **shop):
		self.clock += timedelta(hours=hours)
		with self.shop(get_doc=self.get_doc, **shop):
			return sf.retry_failed()

	def notes(self, so):
		return [call[0][1] for call in so.add_comment.call_args_list]

	def test_first_a_failure_then_success(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		self.assertEqual(self.log_error.call_count, 1)
		self.assertEqual(self.run_job(), {"open": 1, "sent": 1})
		body = self.requests[1][2]["fulfillment"]
		self.assertEqual(body["tracking_info"], DHL_TRACKING)
		self.assertEqual(so.get(sf.FULFILLMENT_ID_FIELD), "555")
		self.assertEqual(self.logs["log-1"].status, "Success")
		self.assertEqual(self.run_job(), {"open": 0, "sent": 0})
		self.assertEqual(self.requests, [])

	def test_repeated_failures_add_neither_notes_nor_error_logs(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		for _ in range(3):
			self.assertEqual(self.run_job(created=self.DOWN), {"open": 1, "sent": 0})
			self.log_error.assert_not_called()
		self.assertEqual(len(self.notes(so)), 1)
		self.assertEqual(self.logs["log-1"].status, "Queued")
		self.assertEqual(self.db.set_value.call_args[0][:3], (sf.LOG_DOCTYPE, "log-1", "message"))

	def test_it_gives_up_after_some_days_with_one_note(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		self.run_job(hours=24 * sf.RETRY_MAX_AGE_DAYS + 1)
		self.assertEqual(self.requests, [])
		self.assertEqual(self.logs["log-1"].status, "Error")
		self.run_job()
		self.assertEqual(len(self.notes(so)), 2)
		self.assertIn("von Hand", self.notes(so)[1])

	def test_the_retry_button_tries_even_after_giving_up(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		self.run_job(hours=24 * sf.RETRY_MAX_AGE_DAYS + 1)
		self.logs["log-1"].status = "Queued"  # what the button does before it enqueues the method
		module, _, function = self.logs["log-1"].method.rpartition(".")
		self.assertEqual(module, sf.__name__)
		with self.shop(get_doc=self.get_doc):
			getattr(sf, function)(payload={}, request_id="log-1", shopify_account=None)
		self.assertEqual(so.get(sf.FULFILLMENT_ID_FIELD), "555")

	def test_switched_on_for_the_first_time_leaves_old_orders_alone(self):
		so = self.order()
		self.ship(so, sync_delivery_note=0)
		self.assertEqual(self.logs, {})
		self.assertEqual(self.run_job(), {"open": 0, "sent": 0})
		self.assertEqual(self.requests, [])

	def test_switched_off_ends_the_retries_for_good(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		self.run_job(sync_delivery_note=0)
		self.assertEqual(self.requests, [])
		self.run_job()
		self.assertEqual(self.requests, [])
		self.assertEqual(self.logs["log-1"].status, "Skipped")

	def test_cancelled_and_already_reported_orders_are_left_alone(self):
		cancelled, reported = self.order("SO-1"), self.order("SO-2")
		self.ship(cancelled, created=self.DOWN)
		self.ship(reported, created=self.DOWN)
		cancelled.docstatus = 2
		reported.values[sf.FULFILLMENT_ID_FIELD] = "444"
		self.run_job()
		self.assertEqual(self.requests, [])
		self.assertEqual([row.status for row in self.logs.values()], ["Skipped", "Success"])

	def test_one_failing_order_does_not_stop_the_others(self):
		self.ship(self.order("SO-1"), created=self.DOWN)
		good = self.order("SO-2")
		self.ship(good, created=self.DOWN)
		del self.orders["SO-1"]
		self.db.commit.reset_mock()
		self.assertEqual(self.run_job(), {"open": 2, "sent": 1})
		self.assertEqual(good.get(sf.FULFILLMENT_ID_FIELD), "555")
		self.assertEqual((self.db.commit.call_count, self.db.rollback.call_count), (2, 1))

	def test_a_run_has_a_limit(self):
		for name in ("SO-1", "SO-2", "SO-3"):
			self.ship(self.order(name), created=self.DOWN)
		with mock.patch.object(sf, "RETRY_LIMIT", 2):
			self.assertEqual(self.run_job(), {"open": 2, "sent": 2})

	def test_a_shipment_reported_twice_is_queued_once(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		self.ship(so, created=self.DOWN)
		self.assertEqual(len(self.logs), 1)

	def test_a_queue_that_cannot_be_written_does_not_raise(self):
		so = self.order()
		with mock.patch.object(FakeLog, "insert", side_effect=RuntimeError("locked")):
			self.ship(so, created=self.DOWN)
		self.assertIn("NICHT angelegt", self.notes(so)[0])
		self.assertNotIn("stündlich", self.notes(so)[0])

	def fulfillment_order(self, id, status="open", location=1, open_units=1):
		return {
			"id": id,
			"status": status,
			"assigned_location_id": location,
			"supported_actions": ["create_fulfillment"] if status == "open" else ["release_hold"],
			"line_items": [{"id": id * 10, "quantity": 1, "fulfillable_quantity": open_units}],
		}

	def closed(self, id, location=1):
		return self.fulfillment_order(id, "closed", location, open_units=0)

	def reported(self):
		"""The fulfillment orders of each fulfillment sent to the shop, one list per request."""
		return [
			[row["fulfillment_order_id"] for row in body["fulfillment"]["line_items_by_fulfillment_order"]]
			for method, _url, body in self.requests
			if method == "POST"
		]

	def test_the_part_on_hold_is_reported_after_its_release(self):
		so = self.order()
		self.ship(so, orders=[self.fulfillment_order(11), self.fulfillment_order(12, "on_hold")])
		self.assertEqual(self.reported(), [[11]])
		self.assertIsNone(so.get(sf.FULFILLMENT_ID_FIELD))
		self.assertIn("on_hold", self.notes(so)[-1])
		self.log_error.assert_not_called()

		still_held = [self.closed(11), self.fulfillment_order(12, "on_hold")]
		self.assertEqual(self.run_job(orders=still_held), {"open": 1, "sent": 0})
		self.ship(so, orders=still_held)  # the shipment reported a second time
		self.assertEqual(self.reported(), [])
		self.assertEqual(len(self.logs), 1)

		released = [self.closed(11), self.fulfillment_order(12)]
		self.assertEqual(self.run_job(orders=released), {"open": 1, "sent": 1})
		self.assertEqual(self.reported(), [[12]])
		self.assertEqual(so.get(sf.FULFILLMENT_ID_FIELD), "555")
		self.assertEqual(self.logs["log-1"].status, "Success")
		self.assertEqual(self.run_job(orders=released), {"open": 0, "sent": 0})

	def test_a_retry_that_reports_a_part_stays_queued_for_the_rest(self):
		so = self.order()
		self.ship(so, created=self.DOWN)
		held = self.fulfillment_order(12, "on_hold")
		self.assertEqual(self.run_job(orders=[self.fulfillment_order(11), held]), {"open": 1, "sent": 1})
		self.assertEqual(self.reported(), [[11]])
		self.assertEqual(self.logs["log-1"].status, "Queued")
		self.assertIn("on_hold", self.logs["log-1"].message)
		self.run_job(orders=[self.closed(11), self.fulfillment_order(12)])
		self.assertEqual(self.reported(), [[12]])
		self.assertEqual(self.logs["log-1"].status, "Success")

	def test_one_fulfillment_per_location(self):
		so = self.order()
		ids = iter((555, 556))
		self.ship(
			so,
			orders=[
				self.fulfillment_order(11, location=1),
				self.fulfillment_order(12, location=2),
				self.fulfillment_order(13, location=1),
			],
			created=lambda body: (201, {"fulfillment": {"id": next(ids), "status": "success"}}),
		)
		self.assertEqual(self.reported(), [[11, 13], [12]])
		self.assertEqual(so.get(sf.FULFILLMENT_ID_FIELD), "555, 556")
		self.assertEqual(self.logs, {})

	def test_a_location_that_failed_is_repeated_without_the_others(self):
		def first_location_only(body):
			ids = [row["fulfillment_order_id"] for row in body["line_items_by_fulfillment_order"]]
			return self.CREATED if ids == [11] else (422, {"errors": ["location is busy"]})

		for order in ((11, 12), (12, 11)):  # whichever location comes first
			with self.subTest(order=order):
				self.logs.clear()
				so = self.order()
				self.ship(
					so,
					orders=[self.fulfillment_order(id, location=id) for id in order],
					created=first_location_only,
				)
				self.assertEqual(self.reported(), [[id] for id in order])
				self.assertIsNone(so.get(sf.FULFILLMENT_ID_FIELD))
				self.assertIn("location is busy", self.notes(so)[-1])
				self.run_job(orders=[self.closed(11, 11), self.fulfillment_order(12, location=12)])
				self.assertEqual(self.reported(), [[12]])
				self.assertEqual(so.get(sf.FULFILLMENT_ID_FIELD), "555")

	def test_the_job_is_scheduled(self):
		from ecommerce_integrations import hooks

		self.assertIn(f"{sf.__name__}.retry_failed", hooks.scheduler_events["hourly_long"])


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
