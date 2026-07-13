# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Keyless, network-free, double-free E2E payment-composition flow tests.

Scenarios (test_plan.md): S01 gateway+gift-card+coupon+loyalty, S02 COD, S04 gift-card-only,
S05 loyalty+gateway. Each order is a REAL submitted Sales Order carrying exactly the instrument fields +
child rows the ecommerce payment path would set (custom_ecommerce_payment_mode, custom_payments rows for
Gift Certificate / Loyalty Points MOPs, custom_ivend_coupons rows, custom_gift_card_total,
custom_loyaltyprogram, custom_points_redeemed, custom_amount_redeemed). The shipment chain then runs for
real via the guard-preset technique (no test-doubles, no key, no HTTP), and every instrument is asserted
byte-for-byte UNCHANGED after the shipment — the money path must never be touched by the label/tracking path.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_payment_flow
"""

import frappe
from frappe.utils.data import flt

from aftership_connector import test_helpers as helpers

LOYALTY_PROGRAM = helpers.LOYALTY_PROGRAM


def snapshot_instruments(sales_order_name):
	"""Capture every payment/discount instrument on the SO for a before/after comparison."""
	sales_order = frappe.get_doc("Sales Order", sales_order_name)
	return {
		"custom_ecommerce_payment_mode": sales_order.custom_ecommerce_payment_mode,
		"custom_gift_card_total": flt(sales_order.custom_gift_card_total),
		"custom_loyaltyprogram": sales_order.custom_loyaltyprogram,
		"custom_points_redeemed": sales_order.custom_points_redeemed,
		"custom_amount_redeemed": flt(sales_order.custom_amount_redeemed),
		"payments": sorted(
			(row.mode_of_payment, flt(row.amount), row.reference_no) for row in sales_order.custom_payments
		),
		"coupons": sorted(
			(row.coupon_name, row.serial_number, row.discount_amount)
			for row in sales_order.custom_ivend_coupons
		),
	}


class AfterShipPaymentFlowTest(helpers.AfterShipTestBase):
	# --- The wired chain (guard-preset: no external call, no test-double) -----------

	def run_forward_shipment(self, sales_order, awb, tracking_id, cost_amount=41.31, cost_currency="USD"):
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		self.assertTrue(shipment.shipment_parcel, "factory must append a parcel row")

		# The OUTBOUND payload (pure function) carries the right SKU — asserted directly, no HTTP.
		from aftership_connector.shipment import shipment_payload

		payload = shipment_payload(shipment)
		skus = [item["sku"] for parcel in payload["parcels"] for item in parcel["items"]]
		self.assertIn(helpers.ITEM, skus)

		helpers.preset_label(
			shipment, awb=awb, tracking_id=tracking_id, cost_amount=cost_amount, cost_currency=cost_currency
		)
		shipment.submit()
		return frappe.get_doc("Shipment", shipment.name)

	def assert_write_back(self, sales_order_name, shipment, awb):
		self.assertEqual(shipment.awb_number, awb)
		self.assertTrue(shipment.custom_label_url)
		self.assertTrue(shipment.custom_aftership_tracking_id)
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order_name, "custom_awb_number"), awb)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order_name, "custom_label_url"), shipment.custom_label_url
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order_name, "custom_ecommerce_status"), "Shipped"
		)
		item_awbs = frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order_name}, order_by="idx", pluck="custom_awb_number"
		)
		self.assertEqual(item_awbs, [awb])

	# --- S01: gateway + gift card + coupon + loyalty -------------------------

	def test_s01_gateway_giftcard_coupon_loyalty(self):
		sales_order = self.tracked_ecommerce_sales_order(
			payment_mode="Telr",
			payments=[
				helpers.gateway_payment_row(650),
				helpers.gift_card_payment_row(300),
				helpers.loyalty_payment_row(200),
			],
			coupons=[helpers.coupon_instrument_row()],
			discount_fields={
				"custom_gift_card_total": 300,
				"custom_loyaltyprogram": LOYALTY_PROGRAM,
				"custom_points_redeemed": 200,
				"custom_amount_redeemed": 200,
			},
		)
		before = snapshot_instruments(sales_order.name)
		shipment = self.run_forward_shipment(sales_order, awb="TEST-AWB-S01", tracking_id="TEST-TRK-S01")
		self.assert_write_back(sales_order.name, shipment, "TEST-AWB-S01")
		self.assertEqual(snapshot_instruments(sales_order.name), before)

	# --- S02: COD ------------------------------------------------------------

	def test_s02_cod(self):
		sales_order = self.tracked_ecommerce_sales_order(
			payment_mode="COD",
			payments=[helpers.gateway_payment_row(1250, reference_no="COD-1")],
		)
		self.assertEqual(sales_order.custom_ecommerce_payment_mode, "COD")
		before = snapshot_instruments(sales_order.name)
		shipment = self.run_forward_shipment(sales_order, awb="TEST-AWB-S02", tracking_id="TEST-TRK-S02")
		self.assert_write_back(sales_order.name, shipment, "TEST-AWB-S02")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_payment_mode"), "COD"
		)
		self.assertEqual(snapshot_instruments(sales_order.name), before)

	# --- S04: gift-card-only (no gateway) ------------------------------------

	def test_s04_gift_card_only(self):
		sales_order = self.tracked_ecommerce_sales_order(
			payment_mode="Telr",
			payments=[helpers.gift_card_payment_row(1250)],
			discount_fields={"custom_gift_card_total": 1250},
		)
		before = snapshot_instruments(sales_order.name)
		self.assertEqual(before["custom_gift_card_total"], 1250)
		shipment = self.run_forward_shipment(sales_order, awb="TEST-AWB-S04", tracking_id="TEST-TRK-S04")
		self.assert_write_back(sales_order.name, shipment, "TEST-AWB-S04")
		self.assertEqual(snapshot_instruments(sales_order.name), before)

	# --- S05: loyalty + gateway balance --------------------------------------

	def test_s05_loyalty_plus_gateway(self):
		sales_order = self.tracked_ecommerce_sales_order(
			payment_mode="Telr",
			payments=[helpers.gateway_payment_row(1050), helpers.loyalty_payment_row(200)],
			discount_fields={
				"custom_loyaltyprogram": LOYALTY_PROGRAM,
				"custom_points_redeemed": 200,
				"custom_amount_redeemed": 200,
			},
		)
		before = snapshot_instruments(sales_order.name)
		shipment = self.run_forward_shipment(sales_order, awb="TEST-AWB-S05", tracking_id="TEST-TRK-S05")
		self.assert_write_back(sales_order.name, shipment, "TEST-AWB-S05")
		after = snapshot_instruments(sales_order.name)
		self.assertEqual(after["custom_points_redeemed"], 200)
		self.assertEqual(after["custom_amount_redeemed"], 200)
		self.assertEqual(after["custom_loyaltyprogram"], LOYALTY_PROGRAM)
		self.assertEqual(after, before)
