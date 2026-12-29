import unittest
from unittest import mock

import frappe

from ecommerce_integrations.shopify import payment_push as pp


class Shop:
	def __init__(self, can=True, errors=None):
		self.can, self.errors, self.calls = can, errors or [], []

	def __call__(self, query, variables):
		self.calls.append((query, variables))
		if query == pp.STATUS_QUERY:
			return {"data": {"order": {"canMarkAsPaid": self.can, "displayFinancialStatus": "PENDING" if self.can else "PAID"}}}
		return {"data": {"orderMarkAsPaid": {"order": {"displayFinancialStatus": "PAID"}, "userErrors": self.errors}}}


class TestMarkAsPaid(unittest.TestCase):
	def order(self):
		so = mock.Mock()
		so.name = "SO-1"
		so.get = {"shopify_order_id": "77", "shopify_account": "shop"}.get
		return so

	def run_listener(self, shop, switch=1):
		so = self.order()
		with mock.patch.object(pp.frappe, "get_doc", return_value=frappe._dict(sync_payment_status=switch)), mock.patch.object(
			pp.frappe, "log_error"
		), mock.patch.object(pp.frappe, "get_traceback", return_value=""):
			return pp.on_paid(so, execute=shop), so.add_comment.call_args[0][1]

	def test_a_pending_order_is_marked(self):
		shop = Shop()
		self.assertEqual(self.run_listener(shop), (True, "Shopify: Bestellung im Shop als bezahlt markiert"))
		self.assertEqual(shop.calls[1], (pp.MARK_MUTATION, {"input": {"id": "gid://shopify/Order/77"}}))

	def test_a_paid_order_is_left_alone(self):
		shop = Shop(can=False)
		self.assertFalse(self.run_listener(shop)[0])
		self.assertEqual(len(shop.calls), 1)

	def test_the_switch_is_off_by_default(self):
		shop = Shop()
		self.assertIsNone(self.run_listener(shop, switch=None)[0])
		self.assertEqual(shop.calls, [])

	def test_a_refusal_is_noted_and_never_raised(self):
		result, note = self.run_listener(Shop(errors=[{"field": ["id"], "message": "Order cannot be marked as paid."}]))
		self.assertIsNone(result)
		self.assertIn("NICHT als bezahlt markiert: Order cannot", note)

	def test_an_order_of_another_channel_is_ignored(self):
		self.assertIsNone(pp.on_paid(frappe._dict(name="SO-2")))
