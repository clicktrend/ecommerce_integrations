"""Custom line items (draft orders): a free line with title and price but no product behind it.
Product.find(None) used to answer 400 and fail the whole order - one draft order per account on
2026-11-22, 68 failed runs. The line now lands on a service item and keeps price and properties.
Deliberately on unittest.TestCase (the shared TestCase base is dead)."""

import types
import unittest
from datetime import date
from unittest.mock import patch

import frappe

from ecommerce_integrations.shopify import order as order_module
from ecommerce_integrations.shopify import product as product_module
from ecommerce_integrations.shopify.order import _missing_lines, get_order_items, get_order_taxes
from ecommerce_integrations.shopify.product import CUSTOM_LINE_ITEM, create_items_if_not_exist

PRODUCT_LINE = {
	"id": 1,
	"product_id": 111,
	"variant_id": 222,
	"product_exists": True,
	"sku": "SA64bb",
	"name": "Schlüsselanhänger",
	"title": "Schlüsselanhänger",
	"price": "14.90",
	"quantity": 1,
	"tax_lines": [],
}
CUSTOM_LINE = {
	"id": 2,
	"product_id": None,
	"variant_id": None,
	"product_exists": False,
	"sku": None,
	"title": "Item Personalization",
	"price": "3.00",
	"quantity": 1,
	"properties": [{"name": "Textgravur Rückseite", "value": "x"}],
	"tax_lines": [{"title": "MwSt", "rate": 0.19, "price": "0.48"}],
}


def _setting():
	return types.SimpleNamespace(
		name="mit-bildgravur-de.myshopify.com",
		company="Yücel & Tirgil GbR",
		warehouse="Stores - Test",
		cost_center=None,
		add_shipping_as_item=0,
		consolidate_taxes=0,
	)


class TestOrderLines(unittest.TestCase):
	def test_custom_line_lands_on_the_service_item_with_price_and_properties(self):
		with patch.object(order_module, "get_item_code", return_value="SA64bb"), patch.object(
			order_module, "custom_line_item_code", return_value=CUSTOM_LINE_ITEM
		), patch.object(order_module, "hub_item_defaults", return_value={"item_name_from_code": 1}):
			items = get_order_items([PRODUCT_LINE, CUSTOM_LINE], _setting(), date.today(), taxes_inclusive=True)

		self.assertEqual([i["item_code"] for i in items], ["SA64bb", CUSTOM_LINE_ITEM])
		custom = items[1]
		# taxes included: the rate is net, as for every other line (3.00 - 0.48 VAT)
		self.assertEqual(custom["rate"], 2.52)
		self.assertEqual(custom["qty"], 1)
		# the article code names product lines; a custom line keeps its own title
		self.assertEqual(items[0]["item_name"], "SA64bb")
		self.assertEqual(custom["item_name"], "Item Personalization")
		self.assertIn("Textgravur Rückseite", custom[order_module.ORDER_ITEM_PROPERTIES_FIELD])

	def test_a_deleted_product_keeps_its_sku_and_is_no_custom_line(self):
		deleted = dict(CUSTOM_LINE, sku="SA64bb", title="Schlüsselanhänger")
		self.assertFalse(product_module.is_custom_line(deleted))
		self.assertTrue(product_module.is_custom_line(CUSTOM_LINE))
		with patch.object(order_module, "get_item_code", return_value=None):
			self.assertEqual(get_order_items([PRODUCT_LINE, deleted], _setting(), date.today(), taxes_inclusive=True), [])

	def test_custom_line_is_never_a_missing_line(self):
		with patch.object(order_module, "get_item_code", return_value=None):
			self.assertEqual(_missing_lines([CUSTOM_LINE]), [])

	def test_tax_of_a_custom_line_names_the_service_item(self):
		with patch.object(order_module, "custom_line_item_code", return_value=CUSTOM_LINE_ITEM), patch.object(
			order_module, "get_tax_account_head", return_value="MwSt - T"
		), patch.object(order_module, "get_tax_account_description", return_value=None):
			taxes = get_order_taxes({"line_items": [CUSTOM_LINE], "shipping_lines": []}, _setting(), [])
		self.assertIn(CUSTOM_LINE_ITEM, taxes[0]["item_wise_tax_detail"])


class TestCreateItems(unittest.TestCase):
	def test_custom_line_fetches_no_product(self):
		made = []

		class _NoProduct:
			def __init__(self, *a, **k):
				made.append(a)
				raise AssertionError("no ShopifyProduct for a custom line")

		with patch.object(product_module, "ShopifyProduct", _NoProduct), patch.object(
			product_module, "custom_line_item_code", return_value=CUSTOM_LINE_ITEM
		) as ensure:
			create_items_if_not_exist({"line_items": [CUSTOM_LINE]}, company="c", setting=_setting())
		self.assertEqual(made, [])
		ensure.assert_called_once()


class TestServiceItem(unittest.TestCase):
	"""Against the site's database (rolled back)."""

	def tearDown(self):
		frappe.db.rollback()

	def test_hub_item_wins_when_it_exists(self):
		existing = frappe.get_all("Item", limit=1, pluck="name")
		if not existing:
			self.skipTest("site has no items")
		with patch.object(product_module, "hub_item_defaults", return_value={"custom_line_item": existing[0]}):
			self.assertEqual(product_module.custom_line_item_code(_setting()), existing[0])

	def test_fallback_item_is_created_once_as_non_stock_service(self):
		frappe.db.delete("Item", {"name": CUSTOM_LINE_ITEM})
		with patch.object(product_module, "hub_item_defaults", return_value={"custom_line_item": "GIBT-ES-NICHT"}):
			self.assertEqual(product_module.custom_line_item_code(_setting()), CUSTOM_LINE_ITEM)
			self.assertEqual(product_module.custom_line_item_code(_setting()), CUSTOM_LINE_ITEM)
		item = frappe.db.get_value(
			"Item", CUSTOM_LINE_ITEM, ["is_stock_item", "is_sales_item", "delivered_by_supplier"], as_dict=True
		)
		self.assertEqual((item.is_stock_item, item.is_sales_item, item.delivered_by_supplier), (0, 1, 0))

	def test_fallback_item_takes_the_site_uom_under_german(self):
		# _("Nos") used to become "Stk" under German - a UOM B2C prod does not have (2026-12-01)
		frappe.db.delete("Item", {"name": CUSTOM_LINE_ITEM})
		previous = frappe.local.lang
		frappe.local.lang = "de"
		try:
			with patch.object(product_module, "hub_item_defaults", return_value={}):
				product_module.custom_line_item_code(_setting())
		finally:
			frappe.local.lang = previous
		expected = frappe.db.get_single_value("Stock Settings", "stock_uom") or "Nos"
		self.assertEqual(frappe.db.get_value("Item", CUSTOM_LINE_ITEM, "stock_uom"), expected)
		self.assertNotEqual(expected, "Stk")
