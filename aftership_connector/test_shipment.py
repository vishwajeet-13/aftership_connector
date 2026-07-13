# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Keyless, network-free, double-free CI tests for the AfterShip pivot onto ERPNext Shipment.

No test-doubles and no monkeypatching are used. NO AfterShip key needed. NO HTTP leaves the process. A "shipped" shipment is
produced with the GUARD-PRESET technique (see test_helpers): pre-set awb_number / custom_aftership_tracking_id
on the draft so before_submit's idempotency guard skips buy_label + create_tracking, while the real on_submit
Sales Order write-back still fires. Deterministic behaviour (status maps, validation, rate/FX normalization,
idempotency) uses real records only. FX is the real get_exchange_rate reading seeded Currency Exchange rows.
Every committing submit registers its docs for cancel+delete teardown so DB counts are unchanged after the run.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_shipment
"""

import frappe

from aftership_connector import test_helpers as helpers
from aftership_connector.shipment import (
	apply_rate,
	apply_tracking_update,
	build_parcels,
	create_aftership_shipment,
	get_shipment_rates,
	maybe_select_cheapest_rate,
	normalize_rates,
	select_shipment_rate,
	suggested_weight,
	validate_parcels,
)


class AfterShipShipmentTest(helpers.AfterShipTestBase):
	# --- 1. Factory ----------------------------------------------------------

	def test_factory_builds_forward_shipment(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)

		self.assertEqual(shipment.pickup_from_type, "Company")
		self.assertEqual(shipment.pickup_company, helpers.COMPANY)
		self.assertEqual(shipment.pickup_address_name, helpers.COMPANY_ADDRESS)
		self.assertEqual(shipment.delivery_to_type, "Customer")
		self.assertEqual(shipment.delivery_customer, helpers.CUSTOMER)
		self.assertEqual(shipment.delivery_address_name, helpers.SHIPPING_ADDRESS)
		self.assertEqual(shipment.custom_is_return, 0)
		self.assertEqual(shipment.service_provider, "AfterShip")
		self.assertEqual(shipment.custom_slug, "fedex")
		self.assertEqual([row.delivery_note for row in shipment.shipment_delivery_note], [delivery_note.name])
		self.assertEqual(len(shipment.shipment_parcel), 1)
		template = frappe.get_doc("Shipment Parcel Template", helpers.PARCEL_TEMPLATE)
		self.assertEqual(shipment.shipment_parcel[0].length, template.length)

	def test_factory_blocks_store_pickup(self):
		sales_order = self.tracked_sales_order(is_store_pickup=1)
		delivery_note = self.tracked_forward_dn(sales_order)
		with self.assertRaisesRegex(frappe.ValidationError, "store pickup"):
			create_aftership_shipment(delivery_note.name)

	def test_factory_dedupes(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		self.track("Shipment", create_aftership_shipment(delivery_note.name))
		with self.assertRaisesRegex(frappe.ValidationError, "already exists"):
			create_aftership_shipment(delivery_note.name)

	def test_factory_return_swaps_parties(self):
		sales_order = self.tracked_sales_order()
		forward = self.tracked_forward_dn(sales_order)
		return_note = self.tracked_return_dn(forward, return_qty=2)
		shipment = self.tracked_draft_shipment(return_note)

		self.assertEqual(shipment.custom_is_return, 1)
		self.assertEqual(shipment.pickup_from_type, "Customer")
		self.assertEqual(shipment.pickup_customer, helpers.CUSTOMER)
		self.assertEqual(shipment.pickup_address_name, helpers.SHIPPING_ADDRESS)
		self.assertEqual(shipment.delivery_to_type, "Company")
		self.assertEqual(shipment.delivery_company, helpers.COMPANY)
		self.assertEqual(shipment.delivery_address_name, helpers.COMPANY_ADDRESS)

	# --- 2. Parcels ----------------------------------------------------------

	def test_build_parcels_reads_real_rows(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		template = frappe.get_doc("Shipment Parcel Template", helpers.PARCEL_TEMPLATE)

		parcels = build_parcels(shipment)
		self.assertEqual(len(parcels), 1)
		parcel = parcels[0]
		self.assertEqual(parcel["dimension"]["width"], template.width)
		self.assertEqual(parcel["dimension"]["height"], template.height)
		self.assertEqual(parcel["dimension"]["depth"], template.length)
		self.assertEqual(parcel["weight"]["value"], template.weight)
		self.assertEqual(parcel["items"][0]["sku"], helpers.ITEM)
		self.assertEqual(parcel["items"][0]["quantity"], 5)

	def test_suggested_weight_sums_unit_weight_times_qty(self):
		sales_order = self.tracked_sales_order(quantity=5)
		delivery_note = self.tracked_forward_dn(sales_order)
		self.assertEqual(suggested_weight(delivery_note), 5.0)

	def test_validate_parcels_throws_without_rows(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		shipment.shipment_parcel = []
		with self.assertRaisesRegex(frappe.ValidationError, "at least one parcel"):
			validate_parcels(shipment)

	def test_validate_parcels_throws_on_missing_dims(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		shipment.shipment_parcel[0].weight = 0
		with self.assertRaisesRegex(frappe.ValidationError, "length, width, height and weight"):
			validate_parcels(shipment)

	# --- 3. Forward submit (guard-preset: no external call, real write-back) --

	def test_forward_submit_writes_back_to_sales_order(self):
		sales_order, saved = self.submit_forward(awb="TEST-AWB-FWD-1", tracking_id="TEST-TRK-FWD-1")

		self.assertEqual(saved.awb_number, "TEST-AWB-FWD-1")
		self.assertTrue(saved.custom_label_url)
		self.assertEqual(saved.custom_aftership_tracking_id, "TEST-TRK-FWD-1")
		self.assertEqual(saved.tracking_status, "In Progress")
		self.assertEqual(saved.service_provider, "AfterShip")
		self.assertEqual(saved.tracking_url, "https://track.aftership.com/fedex/TEST-AWB-FWD-1")

		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), "TEST-AWB-FWD-1"
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)
		item_awb = frappe.get_all(
			"Sales Order Item", filters={"parent": sales_order.name}, pluck="custom_awb_number"
		)
		self.assertEqual(item_awb, ["TEST-AWB-FWD-1"])

	def test_forward_submit_is_idempotent_on_preset_ids(self):
		# The guard-preset ids stand in for a prior partial submit's real label/tracking. Submitting must
		# reuse them (guard skips buy_label + create_tracking) while the write-back still lands. AWB unchanged.
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		helpers.preset_label(shipment, awb="TEST-AWB-RETRY", tracking_id="TEST-TRK-RETRY")

		shipment.submit()

		saved = frappe.get_doc("Shipment", shipment.name)
		self.assertEqual(saved.awb_number, "TEST-AWB-RETRY")
		self.assertEqual(saved.custom_aftership_tracking_id, "TEST-TRK-RETRY")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_awb_number"), "TEST-AWB-RETRY"
		)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)

	# --- 4. Return submit (guard-preset) -------------------------------------

	def test_return_submit_sets_return_status_only(self):
		sales_order = self.tracked_sales_order(ecommerce_status="Order Received")
		forward = self.tracked_forward_dn(sales_order)
		forward_shipment = self.tracked_draft_shipment(forward)
		helpers.preset_label(forward_shipment, awb="TEST-AWB-RS", tracking_id="TEST-TRK-RS")
		forward_shipment.submit()  # sets custom_ecommerce_status=Shipped
		_return_note, return_shipment = self.submit_return(
			forward, return_qty=2, awb="TEST-RET-AWB-RS", tracking_id="TEST-RET-TRK-RS"
		)

		# The AfterShip return leg owns exactly ONE seam field: custom_return_status.
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Scheduled"
		)
		self.assertEqual(frappe.db.get_value("Shipment", return_shipment.name, "awb_number"), "TEST-RET-AWB-RS")
		self.assertEqual(frappe.db.get_value("Shipment", return_shipment.name, "custom_is_return"), 1)
		# NB: custom_ecommerce_status is owned + recomputed by the ivendnext_ecommerce app (async), never by our
		# return leg; its value is asserted in test_return_flow, not pinned here.

	# --- 5. apply_tracking_update / status maps (pure DB, no HTTP) -----------

	def test_forward_tag_pending_maps_preparing(self):
		sales_order, shipment = self.submit_forward()
		apply_tracking_update(shipment, "Pending")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"),
			"Preparing for Shipment",
		)

	def test_forward_tag_intransit_maps_shipped(self):
		sales_order, shipment = self.submit_forward()
		apply_tracking_update(shipment, "InTransit")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)

	def test_forward_tag_delivered_sets_status_and_time(self):
		sales_order, shipment = self.submit_forward()
		apply_tracking_update(shipment, "Delivered", checkpoint_time="2026-07-06 10:00:00")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Delivered"
		)
		self.assertEqual(
			str(frappe.db.get_value("Sales Order", sales_order.name, "custom_delivery_time")),
			"2026-07-06 10:00:00",
		)
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "tracking_status"), "Delivered")

	def test_delivered_time_is_idempotent(self):
		sales_order, shipment = self.submit_forward()
		apply_tracking_update(shipment, "Delivered", checkpoint_time="2026-07-06 10:00:00")
		# A second Delivered (later timestamp) must NOT clobber the first real delivery time.
		apply_tracking_update(shipment, "Delivered", checkpoint_time="2026-07-07 12:00:00")
		self.assertEqual(
			str(frappe.db.get_value("Sales Order", sales_order.name, "custom_delivery_time")),
			"2026-07-06 10:00:00",
		)

	def test_leave_and_log_tag_does_not_touch_status(self):
		sales_order, shipment = self.submit_forward()
		frappe.db.set_value("Sales Order", sales_order.name, "custom_ecommerce_status", "Shipped")
		apply_tracking_update(shipment, "Exception")
		# Exception is a LEAVE_AND_LOG tag: SO status must be left where it was.
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Shipped"
		)
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "custom_tag"), "Exception")

	def test_return_tag_intransit_maps_return_collected(self):
		sales_order = self.tracked_sales_order(ecommerce_status="Order Received")
		forward = self.tracked_forward_dn(sales_order)
		_return_note, return_shipment = self.submit_return(forward, return_qty=2)

		status_before = frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status")
		apply_tracking_update(frappe.get_doc("Shipment", return_shipment.name), "InTransit")
		# The RETURN tracking update maps onto custom_return_status via RETURN_STATUS_BY_TAG.
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Return Collected"
		)
		# A return tracking update must NOT itself write custom_ecommerce_status (it uses the return field).
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), status_before
		)

	# --- 6. Rates (offline: real FX via seeded Currency Exchange) ------------

	def _draft_shipment(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		return self.tracked_draft_shipment(delivery_note)

	def test_normalize_rates_sorts_by_company_amount(self):
		# 50 USD * 83 = 4150 INR ; 200 HKD * 10.6 = 2120 INR -> HKD sorts first. Real get_exchange_rate.
		for name in helpers.seed_currency_exchange():
			self.track("Currency Exchange", name)
		shipment = self._draft_shipment()
		quotes = [
			helpers.rate_quote("acc-usd", "fedex", "fedex_priority", 50.0, "USD"),
			helpers.rate_quote("acc-hkd", "tnt", "tnt_express", 200.0, "HKD"),
		]
		result = normalize_rates(shipment, quotes)
		self.assertEqual(result[0]["currency"], "HKD")
		self.assertEqual(result[1]["currency"], "USD")
		self.assertAlmostEqual(result[0]["amount_company"], 2120.0)
		self.assertAlmostEqual(result[1]["amount_company"], 4150.0)

	def test_select_shipment_rate_persists_original_amount(self):
		shipment = self._draft_shipment()
		rate = helpers.rate_quote("acc-hkd", "tnt", "tnt_express", 200.0, "HKD", service_name="TNT Express")

		select_shipment_rate(shipment.name, frappe.as_json(rate))

		saved = frappe.get_doc("Shipment", shipment.name)
		self.assertEqual(saved.carrier, "tnt")
		self.assertEqual(saved.carrier_service, "TNT Express")
		self.assertEqual(saved.custom_slug, "tnt")
		self.assertEqual(saved.custom_service_type, "tnt_express")
		self.assertEqual(saved.custom_shipper_account_id, "acc-hkd")
		self.assertEqual(saved.custom_rate_selected, 1)
		# Stores the ORIGINAL carrier amount/currency, not a converted comparison value.
		self.assertEqual(saved.custom_cost_amount, 200.0)
		self.assertEqual(saved.custom_cost_currency, "HKD")

	def test_normalize_rates_flags_fx_failure(self):
		# No Currency Exchange seeded for ZWL -> real get_exchange_rate cannot resolve -> fall back + flag.
		shipment = self._draft_shipment()
		quotes = [helpers.rate_quote("acc-zwl", "tnt", "tnt_express", 200.0, "ZWL")]
		normalized = normalize_rates(shipment, quotes)
		self.assertTrue(normalized[0]["rate_unconverted"])
		self.assertEqual(normalized[0]["amount_company"], 200.0)

	def test_maybe_select_cheapest_respects_manual_pick(self):
		shipment = self._draft_shipment()
		apply_rate(shipment, helpers.rate_quote("acc-manual", "dhl", "dhl_express", 99.0, "USD"))
		frappe.db.set_single_value("AfterShip Settings", "auto_select_cheapest_rate", 1)
		self.addCleanup(frappe.db.set_single_value, "AfterShip Settings", "auto_select_cheapest_rate", 0)
		# Rate already selected -> the carrier boundary is never consulted; the manual pick is kept.
		maybe_select_cheapest_rate(shipment)
		self.assertEqual(shipment.custom_slug, "dhl")
		self.assertEqual(shipment.custom_rate_selected, 1)

	def test_maybe_select_cheapest_noop_when_flag_off(self):
		shipment = self._draft_shipment()
		frappe.db.set_single_value("AfterShip Settings", "auto_select_cheapest_rate", 0)
		maybe_select_cheapest_rate(shipment)
		self.assertEqual(shipment.custom_rate_selected, 0)

	def test_get_shipment_rates_validates_before_calling(self):
		# validate_parcels must hard-throw on a malformed parcel BEFORE any HTTP is attempted.
		shipment = self._draft_shipment()
		frappe.db.set_value("Shipment Parcel", shipment.shipment_parcel[0].name, "weight", 0)
		shipment.reload()
		with self.assertRaisesRegex(frappe.ValidationError, "length, width, height and weight"):
			get_shipment_rates(shipment.name)

	# --- 7. get_order_tracking (network-free paths only) ---------------------

	def test_get_order_tracking_has_no_tracking_without_shipment(self):
		# An order with no Shipment yet -> has_tracking False, no HTTP attempted.
		from aftership_connector.api.tracking import get_order_tracking

		sales_order = self.tracked_sales_order()
		self.tracked_forward_dn(sales_order)  # DN but no Shipment
		result = get_order_tracking(sales_order.name)
		self.assertFalse(result["has_tracking"])

	def test_get_order_tracking_denies_non_owner(self):
		# Permission is checked BEFORE any tracking fetch -> raises without touching the network.
		from aftership_connector.api.tracking import get_order_tracking

		sales_order, _shipment = self.submit_forward()
		with self.set_user("Guest"):
			with self.assertRaises(frappe.PermissionError):
				get_order_tracking(sales_order.name)
