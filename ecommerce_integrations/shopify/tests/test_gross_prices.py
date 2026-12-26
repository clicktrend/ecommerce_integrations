"""Gross shop prices stay gross when the site has a gross tax template."""

from datetime import date
from unittest import TestCase
from unittest.mock import patch

import frappe

from ecommerce_integrations.shopify import order as order_module

GROSS = [{"charge_type": "On Net Total", "account_head": "VAT", "rate": 19, "included_in_print_rate": 1}]
NET = [{"charge_type": "On Net Total", "account_head": "VAT", "rate": 19, "included_in_print_rate": 0}]


def _tax(price):
	return [{"title": "VAT", "rate": 0.19, "price": price}]


def _order(**extra):
	return {
		"taxes_included": True,
		"shipping_address": {"country": "Germany"},
		"line_items": [
			{"title": "Pendant", "product_exists": True, "quantity": 1, "price": "39.90", "tax_lines": _tax("6.37")},
			{"title": "Surcharge", "product_exists": True, "quantity": 600, "price": "0.01", "tax_lines": _tax("0.96")},
		],
		"shipping_lines": [{"title": "Standard", "price": "3.90", "tax_lines": _tax("0.62")}],
		**extra,
	}


def _setting(**extra):
	return frappe._dict(
		{"company": "C", "add_shipping_as_item": 1, "shipping_item": "SHIP", "warehouse": "W", "cost_center": "CC", **extra}
	)


class TestGrossPrices(TestCase):
	def priced(self, order, setting, rows, item_rates=None):
		"""item_rates: the Item Tax Template of every item, account -> percent."""
		template = frappe._dict(taxes=[frappe._dict(tax_type=k, tax_rate=v) for k, v in (item_rates or {}).items()])
		with patch("ecommerce_integrations.shopify.taxes.template_for", return_value="T"), patch(
			"ecommerce_integrations.shopify.taxes.rows_of", return_value=rows
		), patch.object(order_module, "get_item_code", return_value="X"), patch(
			"erpnext.stock.get_item_details.get_item_tax_template", return_value="I" if item_rates else None
		), patch("ecommerce_integrations.shopify.taxes.frappe.get_cached_doc", return_value=template):
			return order_module._gross_priced(order, setting)

	def test_total_is_what_the_customer_paid(self):
		setting = _setting()
		order = self.priced(_order(), setting, GROSS)
		with patch.object(order_module, "get_item_code", return_value="X"), patch.object(
			order_module, "hub_item_defaults", return_value={}
		):
			items = order_module.get_order_items(order["line_items"], setting, date.today(), taxes_inclusive=True)
			taxes = order_module.get_order_taxes(order, setting, items)
		self.assertEqual([row["rate"] for row in items], [39.9, 0.01, 3.9])
		self.assertAlmostEqual(sum(row["rate"] * row["qty"] for row in items), 49.8)
		# No row of the shop: create_sales_order then attaches the template.
		self.assertEqual(list(taxes), [])

	def test_the_shop_order_itself_is_not_changed(self):
		order = _order()
		self.priced(order, _setting(), GROSS)
		self.assertTrue(order["line_items"][0]["tax_lines"])

	def test_another_rate_than_the_templates_stays_what_the_shop_charged(self):
		for rate in (0, 0.2, 0.07):
			order = _order()
			order["line_items"][0]["tax_lines"] = [{"title": "VAT", "rate": rate, "price": "1.00"}]
			self.assertIs(self.priced(order, _setting(), GROSS), order)

	def test_the_rate_may_sit_on_the_item_and_not_in_the_template(self):
		rows = [{**GROSS[0], "rate": 0}, {**GROSS[0], "account_head": "VAT 7", "rate": 0}]
		order = _order()
		self.assertEqual(
			self.priced(order, _setting(), rows, {"VAT": 19, "VAT 7": 0})["line_items"][0]["tax_lines"], []
		)
		self.assertIs(self.priced(order, _setting(), rows, {"VAT": 0, "VAT 7": 7}), order)
		self.assertIs(self.priced(order, _setting(), rows), order)

	def test_a_template_with_its_own_rate_wins_where_the_item_does_not_know_the_account(self):
		order = _order(shipping_lines=[])
		for line in order["line_items"]:
			line["tax_lines"] = [{"title": "VAT", "rate": 0.2, "price": "1.00"}]
		rows = [{**GROSS[0], "account_head": "VAT abroad", "rate": 20}]
		self.assertEqual(self.priced(order, _setting(), rows, {"VAT": 19})["line_items"][0]["tax_lines"], [])

	def test_a_line_the_shop_did_not_tax_does_not_count(self):
		order = _order()
		order["shipping_lines"][0]["tax_lines"] = []
		self.assertEqual(self.priced(order, _setting(), GROSS)["line_items"][0]["tax_lines"], [])

	def test_shop_tax_lines_stay_otherwise(self):
		for order, setting, rows in (
			(_order(taxes_included=False), _setting(), GROSS),
			(_order(), _setting(), NET),
			(_order(), _setting(), []),
			(_order(), _setting(add_shipping_as_item=0), GROSS),
		):
			self.assertIs(self.priced(order, setting, rows), order)
