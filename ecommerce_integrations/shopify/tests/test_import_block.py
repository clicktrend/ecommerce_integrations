"""Import block (DSGVO P4d-5): an order a hub has blocked is neither logged with its payload nor
queued nor imported. The hub answers through the hook `sales_channel_import_blocked`; this fork
never imports it, so the tests use a fake hook."""

import json
import unittest
import uuid
from unittest import mock

import frappe

from ecommerce_integrations.shopify import connection, order, utils
from ecommerce_integrations.shopify.constants import EVENT_MAPPER

BLOCKED = set()
CALLS = []
HOOK = "ecommerce_integrations.shopify.tests.test_import_block.fake_blocker"


def fake_blocker(channel, order_keys, email=None, ordered_at=None):
	CALLS.append((channel, list(order_keys), email, ordered_at))
	return "DSGVO-Sperre DSR-TEST" if BLOCKED & set(order_keys) else None


_real_get_hooks = frappe.get_hooks


def hooks_with_fake(hook=None, *args, **kwargs):
	if hook == utils.IMPORT_BLOCK_HOOK:
		return [HOOK]
	return _real_get_hooks(hook, *args, **kwargs)


def payload(tag):
	return {"id": int("9" + str(uuid.uuid4().int)[:12]), "name": f"#{tag}", "order_number": tag,
			"email": f"{tag.lower()}@example.invalid", "created_at": "2026-11-20T10:00:00+01:00",
			"line_items": [], "customer": {"email": f"{tag.lower()}@example.invalid"}}


class TestImportBlock(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		BLOCKED.clear()
		CALLS.clear()
		self.tag = "Zf" + uuid.uuid4().hex[:8]
		self.p = payload(self.tag)
		patcher = mock.patch("frappe.get_hooks", side_effect=hooks_with_fake)
		patcher.start()
		self.addCleanup(patcher.stop)

	def logs_with(self, needle):
		return frappe.get_all("Ecommerce Integration Log", filters={"request_data": ["like", f"%{needle}%"]},
							  pluck="name")

	def test_helper_passes_id_number_email_and_date(self):
		self.assertIsNone(utils.import_blocked(self.p, EVENT_MAPPER["orders/create"]))
		channel, keys, email, ordered_at = CALLS[-1]
		self.assertEqual(channel, "shopify")
		self.assertIn(str(self.p["id"]), keys)
		self.assertIn(f"#{self.tag}", keys)
		self.assertEqual(email, self.p["email"])
		self.assertIsNotNone(ordered_at)

	def test_refund_is_checked_by_its_order_id(self):
		BLOCKED.add("4711")
		self.assertTrue(utils.import_blocked({"id": 1, "order_id": 4711}, EVENT_MAPPER["refunds/create"]))

	def test_non_order_methods_are_never_blocked(self):
		BLOCKED.add(str(self.p["id"]))
		self.assertIsNone(utils.import_blocked(self.p, "ecommerce_integrations.shopify.product.something"))

	def test_blocked_webhook_is_neither_logged_with_payload_nor_queued(self):
		BLOCKED.add(f"#{self.tag}")
		with mock.patch("frappe.enqueue") as enqueue:
			connection.process_request(self.p, "orders/updated" if "orders/updated" in EVENT_MAPPER else "orders/paid")
		enqueue.assert_not_called()
		self.assertEqual(self.logs_with(self.tag), [])
		skipped = frappe.get_all("Ecommerce Integration Log", filters={"status": "Skipped", "message": ["like", "%DSR-TEST%"]},
								 fields=["request_data"], order_by="creation desc", limit=1)
		self.assertTrue(skipped)
		self.assertFalse(skipped[0].request_data)

	def test_free_webhook_runs_as_before(self):
		with mock.patch("frappe.enqueue") as enqueue:
			connection.process_request(self.p, "orders/paid")
		enqueue.assert_called_once()
		self.assertTrue(self.logs_with(self.tag))

	def test_sync_clears_the_payload_of_its_log_and_imports_nothing(self):
		log = utils.create_shopify_log(method=EVENT_MAPPER["orders/create"], request_data=json.dumps(self.p), make_new=True)
		BLOCKED.add(str(self.p["id"]))
		order.sync_sales_order(self.p, request_id=log.name)
		frappe.flags.request_id = None
		log.reload()
		self.assertEqual(log.status, "Skipped")
		self.assertFalse(log.request_data)
		self.assertFalse(frappe.db.exists("Sales Order", {"shopify_order_id": str(self.p["id"])}))

	def test_without_a_hub_nothing_is_blocked(self):
		with mock.patch("frappe.get_hooks", side_effect=lambda hook=None, *a, **k: [] if hook == utils.IMPORT_BLOCK_HOOK
						else _real_get_hooks(hook, *a, **k)):
			BLOCKED.add(str(self.p["id"]))
			self.assertIsNone(utils.import_blocked(self.p, EVENT_MAPPER["orders/create"]))
