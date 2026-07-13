# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Keyless, network-free, double-free tests for the AfterShip tracking webhook.

The HMAC boundary and the DB are genuine; signatures are computed the same way AfterShip signs.
No test-doubles are used: shipments are produced with the guard-preset technique (pre-set awb/tracking so
before_submit skips buy_label/create_tracking). The webhook handler is a pure function of raw bytes +
signature, so no HTTP is involved.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.api.test_webhooks
"""

import base64
import hashlib
import hmac
import json

import frappe

from aftership_connector import test_helpers as helpers
from aftership_connector.api.webhooks import process_tracking_webhook

WEBHOOK_SECRET = "test-webhook-secret"


def sign(raw_bytes, secret=WEBHOOK_SECRET):
	return base64.b64encode(hmac.new(secret.encode(), raw_bytes, hashlib.sha256).digest()).decode()


def webhook_body(tracking_id, tag, tracking_number=None):
	message = {"id": tracking_id, "tag": tag, "subtag": f"{tag}_001", "subtag_message": f"{tag} update"}
	if tracking_number:
		message["tracking_number"] = tracking_number
	return json.dumps({"event": "tracking_update", "msg": message}).encode()


class AfterShipWebhookTest(helpers.AfterShipTestBase):
	def setUp(self):
		super().setUp()
		# Webhook Logs are inserted by the handler (not via self.track); record a high-water mark so
		# tearDown can delete exactly the logs this test created — leaving DB counts unchanged.
		self._log_watermark = frappe.db.get_value(
			"AfterShip Webhook Log", {}, "creation", order_by="creation desc"
		)
		# Set a known webhook secret so HMAC verification is deterministic. Restore in tearDown.
		self._original_secret = frappe.db.get_single_value("AfterShip Settings", "webhook_secret")
		settings = frappe.get_doc("AfterShip Settings")
		settings.webhook_secret = WEBHOOK_SECRET
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("AfterShip Settings", "AfterShip Settings")

	def tearDown(self):
		filters = {}
		if self._log_watermark:
			filters = {"creation": [">", self._log_watermark]}
		for name in frappe.get_all("AfterShip Webhook Log", filters=filters, pluck="name"):
			frappe.delete_doc("AfterShip Webhook Log", name, force=True, ignore_permissions=True)
		settings = frappe.get_doc("AfterShip Settings")
		settings.webhook_secret = self._original_secret
		settings.save(ignore_permissions=True)
		frappe.clear_document_cache("AfterShip Settings", "AfterShip Settings")
		super().tearDown()

	def _submit_forward_shipment(self, ecommerce_status=None, tracking_id="TEST-TRK-WEB-FWD"):
		sales_order = self.tracked_sales_order(ecommerce_status=ecommerce_status)
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		helpers.preset_label(shipment, awb="TEST-AWB-WEB-1", tracking_id=tracking_id)
		shipment.submit()
		return sales_order, frappe.get_doc("Shipment", shipment.name)

	def test_valid_forward_webhook_updates_shipment_and_order(self):
		sales_order, shipment = self._submit_forward_shipment(tracking_id="TEST-TRK-WEB-FWD-1")
		body = webhook_body("TEST-TRK-WEB-FWD-1", "InTransit")

		result = process_tracking_webhook(body, sign(body))

		self.assertEqual(result["status"], "ok")
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "custom_tag"), "InTransit")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)
		log = frappe.get_all(
			"AfterShip Webhook Log",
			filters={"shipment": shipment.name},
			fields=["signature_valid", "tag"],
			order_by="creation desc",
			limit=1,
		)
		self.assertEqual(log[0]["signature_valid"], 1)
		self.assertEqual(log[0]["tag"], "InTransit")

	def test_valid_return_webhook_sets_return_status_only(self):
		sales_order = self.tracked_sales_order(ecommerce_status="Order Received")
		forward = self.tracked_forward_dn(sales_order)
		return_note = self.tracked_return_dn(forward, return_qty=2)
		return_shipment = self.tracked_draft_shipment(return_note)
		helpers.preset_return_label(return_shipment, awb="TEST-AWB-WEB-RET", tracking_id="TEST-TRK-WEB-RET")
		return_shipment.submit()

		body = webhook_body("TEST-TRK-WEB-RET", "Delivered")
		result = process_tracking_webhook(body, sign(body))

		self.assertEqual(result["status"], "ok")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Return Collected"
		)

	def test_invalid_signature_rejected_no_changes(self):
		_sales_order, shipment = self._submit_forward_shipment(tracking_id="TEST-TRK-WEB-BAD")
		tag_before = frappe.db.get_value("Shipment", shipment.name, "custom_tag")
		body = webhook_body("TEST-TRK-WEB-BAD", "Delivered")

		with self.assertRaises(frappe.PermissionError):
			process_tracking_webhook(body, "not-a-valid-signature")

		# Tracking tag must be untouched by a rejected webhook.
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "custom_tag"), tag_before)
		log = frappe.get_all(
			"AfterShip Webhook Log", filters={"signature_valid": 0}, order_by="creation desc", limit=1
		)
		self.assertTrue(log)

	def test_unknown_tracking_id_ignored(self):
		self._submit_forward_shipment(tracking_id="TEST-TRK-WEB-KNOWN")
		body = webhook_body("TEST-TRK-WEB-DOES-NOT-EXIST", "InTransit")

		result = process_tracking_webhook(body, sign(body))

		self.assertEqual(result["status"], "ignored")
