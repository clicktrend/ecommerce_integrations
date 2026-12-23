"""The live pull hands every refund of an order to `refund_created` exactly once.

The handler is a stub (what a refund means is the listener's business); the integration log and the
sales order row are real, inside a savepoint. Commit and rollback are stubbed, or a run would leave rows.
"""

import unittest
from unittest import mock

import frappe

from ecommerce_integrations.shopify import events, live_pull, order as order_module
from ecommerce_integrations.shopify.constants import EVENT_MAPPER, ORDER_FINANCIAL_STATUS_FIELD, ORDER_ID_FIELD

LOG = "Ecommerce Integration Log"
METHOD = EVENT_MAPPER["refunds/create"]
ORDER_ID = "886644220017"
SO = "TEST-LIVE-PULL-REFUND"
SETTING = frappe._dict(name=None)


def shop_order(*refund_ids, **values):
	return {
		"id": int(ORDER_ID),
		"name": "#TEST",
		"financial_status": "paid",
		"refunds": [{"id": refund_id, "order_id": int(ORDER_ID)} for refund_id in refund_ids],
		**values,
	}


class TestLivePullRefunds(unittest.TestCase):
	def setUp(self):
		self.calls = []
		self.fails = set()
		self.addCleanup(frappe.flags.pop, "request_id", None)
		frappe.db.savepoint("live_pull_refunds")
		self.addCleanup(frappe.db.rollback, save_point="live_pull_refunds")
		for patch in (
			mock.patch.object(frappe.db, "commit"),
			mock.patch("ecommerce_integrations.ecommerce_integrations.doctype.ecommerce_integration_log."
				"ecommerce_integration_log.frappe.db.rollback"),
			mock.patch.object(events, "emit", side_effect=self._emit),
			mock.patch.object(live_pull, "import_blocked", return_value=None),
		):
			patch.start()
			self.addCleanup(patch.stop)

	def _emit(self, event, sales_order, payload, account=None):
		key = payload.get("id") if event == events.REFUND_CREATED else payload.get("financial_status")
		self.calls.append((event, key))
		if key in self.fails:
			raise ValueError("handler failed")
		return []

	def sales_order(self, docstatus=1):
		doc = frappe.get_doc({"doctype": "Sales Order", "name": SO, ORDER_ID_FIELD: ORDER_ID, ORDER_FINANCIAL_STATUS_FIELD: "paid"})
		doc.docstatus = docstatus
		doc.db_insert()

	def logs(self):
		return frappe.get_all(
			LOG, filters={"method": METHOD, "request_data": ["like", f"%{ORDER_ID}%"]}, pluck="status", order_by="creation"
		)

	def refunds(self):
		return [key for event, key in self.calls if event == events.REFUND_CREATED]

	def test_a_known_order_hands_over_each_refund_once(self):
		self.sales_order()
		live_pull.apply_order(shop_order(11), SETTING)
		live_pull.apply_order(shop_order(11), SETTING)
		live_pull.apply_order(shop_order(11, 111), SETTING)
		self.assertEqual(self.refunds(), [11, 111])
		self.assertEqual(self.logs(), ["Success", "Success"])

	def test_the_outcome_names_a_refund_only_when_there_was_one(self):
		self.sales_order()
		self.assertEqual(live_pull.apply_order(shop_order(11), SETTING), "refund")
		self.assertEqual(live_pull.apply_order(shop_order(11), SETTING), "unchanged")

	def test_the_refund_comes_before_the_payment_status(self):
		# the payment event re-runs a listener's release checks; it must find the refund already booked
		self.sales_order()
		live_pull.apply_order(shop_order(11, financial_status="partially_refunded"), SETTING)
		self.assertEqual(
			self.calls, [(events.REFUND_CREATED, 11), (events.FINANCIAL_STATUS_CHANGED, "partially_refunded")]
		)

	def test_an_order_refunded_before_its_import(self):
		with mock.patch.object(order_module, "sync_sales_order", side_effect=lambda *a, **k: self.sales_order()):
			self.assertEqual(live_pull.apply_order(shop_order(11, 12), SETTING), "created")
		live_pull.apply_order(shop_order(11, 12), SETTING)
		self.assertEqual(self.refunds(), [11, 12])

	def test_a_failed_refund_keeps_its_log_and_is_retried(self):
		self.sales_order()
		self.fails = {11}
		live_pull.apply_order(shop_order(11, 12), SETTING)
		live_pull.apply_order(shop_order(11, 12), SETTING)
		self.assertEqual(self.refunds(), [11, 12])
		self.assertEqual(self.logs(), ["Error", "Success"])
		live_pull.retry_refunds(SETTING)  # still failing: same row
		self.assertEqual(self.logs(), ["Error", "Success"])
		self.fails = set()
		live_pull.retry_refunds(SETTING)
		live_pull.retry_refunds(SETTING)
		self.assertEqual(self.refunds(), [11, 12, 11, 11])
		self.assertEqual(self.logs(), ["Success", "Success"])

	def test_a_refund_waits_for_an_order_whose_import_failed(self):
		with mock.patch.object(order_module, "sync_sales_order"):
			live_pull.apply_order(shop_order(11), SETTING)
			live_pull.apply_order(shop_order(11), SETTING)
		live_pull.retry_refunds(SETTING)
		self.assertEqual((self.refunds(), self.logs()), ([], ["Invalid"]))
		self.sales_order()
		live_pull.retry_refunds(SETTING)
		self.assertEqual((self.refunds(), self.logs()), ([11], ["Success"]))

	def test_a_cancellation_that_cancels_the_order_books_no_refund(self):
		self.sales_order()

		def cancel(*args, **kwargs):
			frappe.db.set_value("Sales Order", SO, "docstatus", 2, update_modified=False)

		with mock.patch.object(order_module, "cancel_order", side_effect=cancel):
			outcome = live_pull.apply_order(shop_order(11, cancelled_at="2026-12-01T10:00:00Z"), SETTING)
		self.assertEqual((outcome, self.refunds(), self.logs()), ("cancelled", [], []))

	def test_a_cancelled_order_that_stays_open_still_books_its_refund(self):
		# an invoiced order is not cancelled here (order.cancel_order), but the money went back
		self.sales_order()
		with mock.patch.object(order_module, "cancel_order"):
			for _ in range(2):
				live_pull.apply_order(shop_order(11, cancelled_at="2026-12-01T10:00:00Z"), SETTING)
		self.assertEqual(self.refunds(), [11])

	def test_a_blocked_order_leaves_no_refund_behind(self):
		self.sales_order()
		live_pull.import_blocked.return_value = "blocked"
		live_pull.apply_order(shop_order(11), SETTING)
		self.assertEqual((self.refunds(), self.logs()), ([], []))
