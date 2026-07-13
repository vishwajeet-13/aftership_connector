# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""LIVE AfterShip sandbox suite — SKIPPED in CI, opt-in only.

These are the few tests that prove the TRUE external integration against the real AfterShip sandbox
(FedEx US test account, Boston -> Mountain View addresses so labels/tracking genuinely succeed). They are
gated by `@helpers.require_sandbox` / `HAS_AFTERSHIP_SANDBOX`, which is False unless BOTH an api_key is
configured AND `AFTERSHIP_LIVE_SANDBOX=1` is exported — mirroring india_compliance's remote-credential
gating. CI (no env var) skips every test here, keeping the run keyless and network-free.

Run live: AFTERSHIP_LIVE_SANDBOX=1 bench --site ivendnext-test.localhost run-tests \
	--module aftership_connector.test_sandbox
"""

import frappe

from aftership_connector import test_helpers as helpers
from aftership_connector.shipment import sync_status


def is_real_awb(value):
	"""A live sandbox AWB is a non-empty numeric tracking number (e.g. 794838131927)."""
	return bool(value) and str(value).isdigit() and len(str(value)) >= 8


@helpers.require_sandbox
class AfterShipSandboxTest(helpers.AfterShipTestBase):
	def _live_forward_shipment(self, ecommerce_status=None):
		"""Submit a REAL forward shipment against the sandbox (buys a live FedEx label + tracking).

		No guard-preset here: the whole point is the true external call. Because awb/tracking are NOT preset,
		before_submit calls the real buy_label + create_tracking.
		"""
		sales_order = self.tracked_sales_order(ecommerce_status=ecommerce_status)
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		shipment.submit()
		return sales_order, frappe.get_doc("Shipment", shipment.name)

	def test_live_forward_submit_buys_real_label_and_tracking(self):
		sales_order, saved = self._live_forward_shipment()
		self.assertTrue(is_real_awb(saved.awb_number), f"expected a live AWB, got {saved.awb_number!r}")
		self.assertTrue(saved.custom_label_url)
		self.assertTrue(saved.custom_aftership_tracking_id)
		self.assertEqual(saved.tracking_status, "In Progress")
		self.assertEqual(saved.tracking_url, f"https://track.aftership.com/fedex/{saved.awb_number}")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), saved.awb_number
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)

	def test_live_sync_status_reads_real_tracking(self):
		_sales_order, shipment = self._live_forward_shipment()
		tag = sync_status(shipment.name)
		self.assertIn(tag, ("Pending", "InfoReceived", "InTransit"))
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "custom_tag"), tag)

	def test_live_return_submit_buys_real_return_label(self):
		sales_order = self.tracked_sales_order(ecommerce_status="Order Received")
		forward = self.tracked_forward_dn(sales_order)
		forward_shipment = self.tracked_draft_shipment(forward)
		forward_shipment.submit()  # live forward first
		return_note = self.tracked_return_dn(forward, return_qty=2)
		return_shipment = self.tracked_draft_shipment(return_note)
		return_shipment.submit()  # live return label (swapped parties)

		self.assertTrue(is_real_awb(frappe.db.get_value("Shipment", return_shipment.name, "awb_number")))
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Scheduled"
		)

	def test_live_get_order_tracking_returns_forward_shipment(self):
		from aftership_connector.api.tracking import get_order_tracking

		sales_order, shipment = self._live_forward_shipment()
		result = get_order_tracking(sales_order.name)
		self.assertTrue(result["has_tracking"])
		self.assertEqual(result["awb"], shipment.awb_number)
		self.assertEqual(result["tracking_page_url"], f"https://track.aftership.com/fedex/{shipment.awb_number}")
		self.assertIn("checkpoints", result)

	def test_live_get_order_tracking_denies_non_owner(self):
		from aftership_connector.api.tracking import get_order_tracking

		sales_order, _shipment = self._live_forward_shipment()
		with self.set_user("Guest"):
			with self.assertRaises(frappe.PermissionError):
				get_order_tracking(sales_order.name)
