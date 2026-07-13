# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Keyless, network-free, double-free E2E FLOW tests for the AfterShip Shipment pivot.

Scenarios S03, S08, S09, S10, S11 from test_plan.md. The whole internal chain runs for real
(factory -> Shipment -> payload build -> SO/SO-Item write-back). No test-doubles are used: a shipped shipment is
produced with the guard-preset technique (pre-set awb/tracking so before_submit skips the outbound calls).
Multi-box / multi-item payloads are asserted by inspecting shipment_payload()/build_parcels() DIRECTLY —
they are pure functions, so no HTTP and no test-double call_args are needed. Every assertion checks a PERSISTED DB
effect or the OUTBOUND payload dict.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_shipment_flow
"""

import frappe
from frappe.utils.data import flt

from aftership_connector import test_helpers as helpers
from aftership_connector.shipment import (
	build_parcels,
	create_aftership_shipment,
	get_shipment_rates,
	shipment_payload,
	validate_parcels,
)


class AfterShipShipmentFlowTest(helpers.AfterShipTestBase):
	def setUp(self):
		super().setUp()
		# Multi-item lines need more stock than the base receipt; top up and track it.
		self.track("Stock Entry", helpers.receive_stock(300).name)

	# --- S03: multi-item + one order-level coupon ----------------------------

	def test_s03_multi_item_one_coupon_forward_shipment(self):
		sales_order = self.tracked_multi_item_sales_order(
			[(2, 300), (3, 200), (1, 500)], ecommerce_status="Order Received"
		)
		helpers.apply_order_level_coupon(sales_order, "S03-COUPON", per_unit_discount=50)
		net_grand_total = flt(frappe.db.get_value("Sales Order", sales_order.name, "base_grand_total"))

		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		# value_of_goods captured from the DN base_grand_total at build == coupon-net (not pre-discount gross).
		self.assertEqual(flt(shipment.value_of_goods), net_grand_total)

		# Outbound payload (pure function, no HTTP): three DN item lines all present in the parcel.
		payload = shipment_payload(shipment)
		skus = [item["sku"] for item in payload["parcels"][0]["items"]]
		self.assertEqual(len(skus), 3)
		self.assertTrue(all(sku == helpers.ITEM for sku in skus))

		helpers.preset_label(shipment, awb="TEST-AWB-S03", tracking_id="TEST-TRK-S03")
		shipment.submit()

		# Persisted write-back: SO + ALL item lines get the AWB, status Shipped.
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), "TEST-AWB-S03"
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)
		item_awbs = frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order.name}, order_by="idx", pluck="custom_awb_number"
		)
		self.assertEqual(item_awbs, ["TEST-AWB-S03", "TEST-AWB-S03", "TEST-AWB-S03"])

	# --- S08: store pickup blocks the shipment -------------------------------

	def test_s08_store_pickup_blocks_shipment(self):
		sales_order = self.tracked_multi_item_sales_order([(5, 250)], is_store_pickup=1)
		delivery_note = self.tracked_forward_dn(sales_order)
		with self.assertRaisesRegex(frappe.ValidationError, "store pickup"):
			create_aftership_shipment(delivery_note.name)
		# Nothing was persisted.
		self.assertFalse(
			frappe.db.exists(
				"Shipment Delivery Note", {"delivery_note": delivery_note.name, "parenttype": "Shipment"}
			)
		)

	# --- S09: multi-box payload carries both parcels -------------------------

	def test_s09_multi_box_payload_carries_both_parcels(self):
		sales_order = self.tracked_multi_item_sales_order([(5, 250)], ecommerce_status="Order Received")
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		# Add a SECOND, distinctly-dimensioned parcel row (multi-box).
		shipment.append("shipment_parcel", {"length": 40, "width": 30, "height": 20, "weight": 3, "count": 1})
		shipment.save()
		self.assertEqual(len(shipment.shipment_parcel), 2)

		# The pure payload builders must emit BOTH parcels — asserted directly, no HTTP.
		parcels = build_parcels(shipment)
		self.assertEqual(len(parcels), 2)
		payload = shipment_payload(shipment)
		self.assertEqual(len(payload["parcels"]), 2)
		depths = sorted(parcel["dimension"]["depth"] for parcel in payload["parcels"])
		self.assertIn(40.0, depths)

		helpers.preset_label(shipment, awb="TEST-AWB-S09", tracking_id="TEST-TRK-S09")
		shipment.submit()
		# Forward write-back still lands.
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), "TEST-AWB-S09"
		)

	# --- S10: missing box dims hard-throws on rates AND submit ---------------

	def test_s10_missing_box_hard_throws_on_rates_and_submit(self):
		sales_order = self.tracked_multi_item_sales_order([(5, 250)], ecommerce_status="Order Received")
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		# Corrupt the parcel to a missing-weight box at the DB level (native validate blocks a 0-weight save;
		# a bad row can still reach us via a direct write / import). validate_parcels is the safeguard.
		frappe.db.set_value("Shipment Parcel", shipment.shipment_parcel[0].name, "weight", 0)

		# Get Rates must hard-throw (validate_parcels) BEFORE any HTTP.
		shipment.reload()
		with self.assertRaisesRegex(frappe.ValidationError, "length, width, height and weight"):
			get_shipment_rates(shipment.name)

		# Submit must hard-throw too — no label bought (validate_parcels runs in before_submit).
		shipment.reload()
		helpers.preset_label(shipment, awb="TEST-AWB-S10", tracking_id="TEST-TRK-S10")
		with self.assertRaisesRegex(frappe.ValidationError, "weight"):
			shipment.submit()

		# A shipment with NO parcel rows throws too (validate_parcels, in memory).
		shipment.reload()
		shipment.shipment_parcel = []
		with self.assertRaisesRegex(frappe.ValidationError, "at least one parcel"):
			validate_parcels(shipment)

	# --- S11: gift card + coupon instruments preserved -----------------------

	def test_s11_giftcard_plus_coupon_instruments_preserved(self):
		sales_order = self.tracked_multi_item_sales_order([(2, 300), (3, 200)], ecommerce_status="Order Received")
		helpers.apply_order_level_coupon(sales_order, "S11-COUPON", per_unit_discount=40)
		helpers.apply_gift_card_payment(sales_order, reference_no="S11-GIFTCARD", amount=250)

		coupons_before = frappe.get_all(
			"Transaction Coupon",
			filters={"parent": sales_order.name, "parenttype": "Sales Order"},
			fields=["coupon_name", "discount_amount"],
			order_by="idx",
		)
		payments_before = frappe.get_all(
			"Sales Invoice Payment",
			filters={"parent": sales_order.name, "parenttype": "Sales Order"},
			fields=["mode_of_payment", "amount", "reference_no"],
			order_by="idx",
		)
		self.assertEqual(len(coupons_before), 1)
		self.assertEqual(len(payments_before), 1)

		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		helpers.preset_label(shipment, awb="TEST-AWB-S11", tracking_id="TEST-TRK-S11")
		shipment.submit()

		# Shipment landed...
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), "TEST-AWB-S11"
		)
		# ...and the coupon + gift-card instruments are UNCHANGED (shipment never touches money).
		coupons_after = frappe.get_all(
			"Transaction Coupon",
			filters={"parent": sales_order.name, "parenttype": "Sales Order"},
			fields=["coupon_name", "discount_amount"],
			order_by="idx",
		)
		payments_after = frappe.get_all(
			"Sales Invoice Payment",
			filters={"parent": sales_order.name, "parenttype": "Sales Order"},
			fields=["mode_of_payment", "amount", "reference_no"],
			order_by="idx",
		)
		self.assertEqual(coupons_after, coupons_before)
		self.assertEqual(payments_after, payments_before)
