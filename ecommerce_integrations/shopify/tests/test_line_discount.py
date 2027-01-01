"""The amount of an order line is what the shop charged for it, also when its discount leaves no full
cent per unit: 500 x 0.01 less 4.85 is 0.0003 a piece. Rounded to 0.00 ERPNext took the rate for missing,
filled in the price list rate and billed the line without its discount."""

import unittest
from datetime import date
from unittest.mock import patch

import frappe
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals
from frappe.utils import flt

from ecommerce_integrations.shopify import order as order_module
from ecommerce_integrations.shopify.constants import RATE_PRECISION
from ecommerce_integrations.shopify.doctype.shopify_account.shopify_account import keep_rate_decimals

GROSS = [{"charge_type": "On Net Total", "account_head": "VAT", "rate": 19, "included_in_print_rate": 1}]


def _line(quantity, price, discount=None, tax=None):
	return {
		"title": "Line",
		"product_exists": True,
		"quantity": quantity,
		"price": price,
		"discount_allocations": [{"amount": discount}] if discount else [],
		"tax_lines": [{"title": "VAT", "rate": 0.19, "price": tax}] if tax else [],
	}


def _setting():
	return frappe._dict(add_shipping_as_item=1, shipping_item="SHIP", warehouse="W", cost_center="CC")


class TestLineDiscount(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.company = frappe.db.get_value("Company", {}, ["name", "default_currency"], as_dict=True)
		if not cls.company:
			raise unittest.SkipTest("needs a Company")

		def restore():
			frappe.db.rollback()
			frappe.clear_cache()

		cls.addClassCleanup(restore)
		keep_rate_decimals()

	def rows(self, lines, shipping=(), taxes_inclusive=True):
		order = {"line_items": lines, "shipping_lines": list(shipping), "taxes_included": taxes_inclusive}
		with patch.object(order_module, "get_item_code", return_value="X"), patch.object(
			order_module, "hub_item_defaults", return_value={}
		), patch.object(order_module, "get_tax_account_head", return_value="VAT"), patch.object(
			order_module, "get_tax_account_description", return_value="VAT"
		):
			items = order_module.get_order_items(lines, _setting(), date.today(), taxes_inclusive)
			taxes = order_module.get_order_taxes(order, _setting(), items)
		# what get_item_details adds on insert, and the source of the undiscounted rate
		for item, line in zip(items, lines, strict=False):
			item["price_list_rate"] = flt(line["price"]) or 5
		return items, list(taxes)

	def document(self, items, taxes, doctype="Sales Order"):
		doc = frappe.get_doc(
			{
				"doctype": doctype,
				"company": self.company.name,
				"currency": self.company.default_currency,
				"conversion_rate": 1,
				"ignore_pricing_rule": 1,
				"items": items,
				"taxes": taxes,
			}
		)
		calculate_taxes_and_totals(doc)
		return doc

	def assert_amounts(self, lines, amounts):
		"""On the order and on the documents that copy its rate."""
		items, _taxes = self.rows(lines)
		order = self.document(items, GROSS)
		copied = [
			{key: row.get(key) for key in ("qty", "rate", "price_list_rate", "discount_amount", "discount_percentage")}
			for row in order.items
		]
		for doc in (order, self.document(copied, GROSS, "Sales Invoice"), self.document(copied, GROSS, "Delivery Note")):
			self.assertEqual([row.amount for row in doc.items], amounts, doc.doctype)
			self.assertEqual([row.qty for row in doc.items], [line["quantity"] for line in lines])
			self.assertEqual(doc.grand_total, flt(sum(amounts), 2))
			self.assertEqual(doc.total_taxes_and_charges, flt(doc.grand_total - doc.net_total, 2))
		return order

	def test_discount_below_a_cent_per_unit(self):
		self.assert_amounts(
			[_line(500, "0.01", "4.85"), _line(300, "0.01", "2.90"), _line(900, "0.01", "8.72")],
			[0.15, 0.10, 0.28],
		)

	def test_large_quantity(self):
		self.assert_amounts([_line(123457, "0.01", "1197.53")], [37.04])

	def test_discount_that_does_not_divide(self):
		self.assert_amounts([_line(3, "29.90", "10.00"), _line(7, "19.99", "13.37")], [79.70, 126.56])

	def test_without_discount_the_rate_is_the_price(self):
		order = self.assert_amounts([_line(500, "0.01"), _line(3, "29.90"), _line(1, "39.90")], [5.0, 89.7, 39.9])
		self.assertEqual([row.rate for row in order.items], [0.01, 29.9, 39.9])

	def test_quantity_one(self):
		order = self.assert_amounts([_line(1, "39.90", "38.70")], [1.2])
		self.assertEqual(order.items[0].rate, 1.2)

	def test_a_line_for_nothing_is_not_billed_at_the_price_list_rate(self):
		self.assert_amounts([_line(300, "0.01", "3.00"), _line(1, "5.00", "5.00"), _line(1, "0.00")], [0, 0, 0])

	def test_prices_without_tax(self):
		items, taxes = self.rows(
			[_line(3, "29.90", "10.00", tax="15.14"), _line(500, "0.01", "4.85", tax="0.03")], taxes_inclusive=False
		)
		order = self.document(items, taxes)
		self.assertEqual([row.amount for row in order.items], [79.70, 0.15])
		self.assertEqual(order.total_taxes_and_charges, 15.17)
		self.assertEqual(order.grand_total, 95.02)

	def test_tax_of_the_shop_taken_out_of_the_price(self):
		items, taxes = self.rows([_line(600, "0.01", tax="0.96"), _line(500, "0.01", "4.85", tax="0.02")])
		order = self.document(items, taxes)
		self.assertEqual([row.amount for row in order.items], [5.04, 0.13])
		self.assertEqual(order.grand_total, 6.15)

	def test_shipping_discount(self):
		shipping = {"title": "Standard", "price": "3.90", "discount_allocations": [{"amount": "1.00"}]}
		items, taxes = self.rows([_line(3, "29.90", "10.00")], [shipping])
		order = self.document(items, [*taxes, *GROSS])
		self.assertEqual([row.amount for row in order.items], [79.70, 2.90])
		self.assertEqual(order.grand_total, 82.60)

	def test_the_documents_keep_the_decimals(self):
		for doctype in ("Sales Order Item", "Sales Invoice Item", "Delivery Note Item"):
			self.assertEqual(frappe.get_precision(doctype, "rate"), RATE_PRECISION)
