"""Read-only lookup for privacy requests (hook `sales_channel_privacy_locate`): order names and
customer ids per account, a note when the token cannot see old orders, the status on errors - and
never the e-mail address in an answer. Shopify is faked; no network."""

import unittest
import urllib.error

import frappe

from ecommerce_integrations.shopify import privacy_locate as pl

EMAIL = "privacy-locate@example.invalid"


def scopes(*handles):
	return {"data": {"currentAppInstallation": {"accessScopes": [{"handle": h} for h in handles]}}}


def orders_page(names, more=False, cursor=None, customer="5550001"):
	return {
		"data": {
			"orders": {
				"edges": [{"node": {"name": n, "customer": {"legacyResourceId": customer}}} for n in names],
				"pageInfo": {"hasNextPage": more, "endCursor": cursor},
			}
		}
	}


class FakeShop:
	def __init__(self, pages, handles=("read_orders", "read_all_orders"), fail=None):
		self.pages = list(pages)
		self.handles = handles
		self.fail = fail
		self.calls = []

	def __call__(self, query, variables=None):
		self.calls.append((query, variables))
		if self.fail:
			raise self.fail
		if query == pl.SCOPES_QUERY:
			return scopes(*self.handles)
		return self.pages.pop(0)


def account(name="test-shop.myshopify.com"):
	return frappe._dict(name=name)


class TestPrivacyLocate(unittest.TestCase):
	def test_orders_and_customers_per_account(self):
		shop = FakeShop([orders_page(["#1002", "#1001"])])
		answer = pl.locate_in_account(account(), [EMAIL], execute=shop)
		self.assertEqual(answer["orders"], ["#1001", "#1002"])
		self.assertEqual(answer["customers"], ["5550001"])
		self.assertIsNone(answer["error"])
		self.assertIsNone(answer["note"])
		self.assertEqual(shop.calls[1][1]["q"], f'email:"{EMAIL}"')

	def test_nothing_found(self):
		answer = pl.locate_in_account(account(), [EMAIL], execute=FakeShop([orders_page([])]))
		self.assertEqual((answer["orders"], answer["customers"], answer["error"]), ([], [], None))

	def test_pages_are_followed(self):
		shop = FakeShop([orders_page(["#1"], more=True, cursor="c1"), orders_page(["#2"])])
		answer = pl.locate_in_account(account(), [EMAIL], execute=shop)
		self.assertEqual(answer["orders"], ["#1", "#2"])
		self.assertEqual(shop.calls[2][1]["after"], "c1")

	def test_without_read_all_orders_the_answer_says_so(self):
		answer = pl.locate_in_account(
			account(), [EMAIL], execute=FakeShop([orders_page([])], handles=("read_orders",))
		)
		self.assertEqual(answer["note"], pl.NOTE_LIMITED)

	def test_http_error_gives_the_status_only(self):
		err = urllib.error.HTTPError("https://x", 401, "Unauthorized " + EMAIL, {}, None)
		answer = pl.locate_in_account(account(), [EMAIL], execute=FakeShop([], fail=err))
		self.assertEqual(answer["error"], "401")
		self.assertNotIn(EMAIL, repr(answer))

	def test_graphql_error_stops_the_account(self):
		answer = pl.locate_in_account(
			account(),
			[EMAIL],
			execute=FakeShop([{"errors": [{"message": "Access denied for orders field."}]}]),
		)
		self.assertTrue(answer["error"].startswith("GraphQL: Access denied"))
		self.assertEqual(answer["orders"], [])

	def test_search_term_escapes_quotes(self):
		self.assertEqual(pl.search_term(' a"b\\c@x.de '), 'email:"a\\"b\\\\c@x.de"')

	def test_no_email_no_call(self):
		self.assertEqual(pl.locate([]), [])
		self.assertEqual(pl.locate(["  "]), [])

	def test_hook_is_registered(self):
		self.assertIn(
			"ecommerce_integrations.shopify.privacy_locate.locate",
			frappe.get_hooks("sales_channel_privacy_locate", app_name="ecommerce_integrations"),
		)
