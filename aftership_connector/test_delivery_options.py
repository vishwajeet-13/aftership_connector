# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Customer delivery options: settings mapping table, checkout API, and the Shipment factory seam.

Network-free, real DB. Seeds the AfterShip Settings delivery_options child table per test and restores
the original rows via addCleanup, so site configuration is untouched after the run.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_delivery_options
"""

import frappe

from aftership_connector import test_helpers as helpers
from aftership_connector.api.checkout import delivery_charge_for, get_delivery_options

OPTION_FIELDS = (
	"title",
	"description",
	"charge_amount",
	"free_above",
	"markup_percent",
	"handling_fee",
	"shipping_rule",
	"slug",
	"shipper_account_id",
	"service_type",
	"enabled",
)

TEST_OPTIONS = [
	{
		"title": "Free Delivery",
		"description": "Delivered in 5-7 business days",
		"charge_amount": 0,
		"free_above": 0,
		"slug": "fedex",
		"shipper_account_id": "shipper-free",
		"service_type": "fedex_ground",
		"enabled": 1,
	},
	{
		"title": "Standard Delivery",
		"description": "Delivered in 3-4 business days",
		"charge_amount": 15,
		"free_above": 100,
		"slug": "fedex",
		"shipper_account_id": "shipper-standard",
		"service_type": "fedex_express_saver",
		"enabled": 1,
	},
	{
		"title": "Express Delivery",
		"description": "Delivered in 1-2 business days",
		"charge_amount": 35,
		"free_above": 0,
		"slug": "fedex",
		"shipper_account_id": "shipper-express",
		"service_type": "fedex_priority_overnight",
		"enabled": 1,
	},
	{
		"title": "Disabled Option",
		"description": "never shown",
		"charge_amount": 99,
		"free_above": 0,
		"slug": "fedex",
		"shipper_account_id": "shipper-disabled",
		"service_type": "fedex_first_overnight",
		"enabled": 0,
	},
]

EXPRESS_CHOICE = {
	"custom_delivery_option": "Express Delivery",
	"custom_shipping_slug": "fedex",
	"custom_shipping_service_type": "fedex_priority_overnight",
	"custom_shipping_shipper_account_id": "shipper-express",
}


def option_row(row):
	return {field: row.get(field) for field in OPTION_FIELDS}


def save_delivery_options(rows):
	settings = frappe.get_doc("AfterShip Settings")
	settings.set("delivery_options", [])
	for row in rows:
		settings.append("delivery_options", option_row(row))
	settings.save(ignore_permissions=True)


def restore_delivery_options(rows):
	# Cleanups run AFTER the base teardown's commit, so the restore must commit itself or the
	# site keeps the test rows (real leak seen on ivendnext-test).
	save_delivery_options(rows)
	frappe.db.commit()


class DeliveryOptionsTest(helpers.AfterShipTestBase):
	def setUp(self):
		super().setUp()
		original_rows = [option_row(row) for row in frappe.get_doc("AfterShip Settings").delivery_options]
		self.addCleanup(restore_delivery_options, original_rows)
		save_delivery_options(TEST_OPTIONS)

	# --- Settings ------------------------------------------------------------

	def test_settings_block_duplicate_titles(self):
		duplicate = dict(TEST_OPTIONS[2], shipper_account_id="another")
		with self.assertRaisesRegex(frappe.ValidationError, "more than once"):
			save_delivery_options([*TEST_OPTIONS, duplicate])

	# --- Checkout API --------------------------------------------------------

	def test_get_delivery_options_returns_enabled_customer_shapes_only(self):
		options = get_delivery_options()
		self.assertEqual(
			[option["title"] for option in options],
			["Free Delivery", "Standard Delivery", "Express Delivery"],
		)
		for option in options:
			self.assertNotIn("slug", option)
			self.assertNotIn("service_type", option)
			self.assertNotIn("shipper_account_id", option)

	def test_delivery_charge_respects_free_above_boundary(self):
		self.assertEqual(delivery_charge_for("Free Delivery", 50), 0.0)
		self.assertEqual(delivery_charge_for("Standard Delivery", 100), 15.0)
		self.assertEqual(delivery_charge_for("Standard Delivery", 100.01), 0.0)
		self.assertEqual(delivery_charge_for("Express Delivery", 10_000), 35.0)

	def test_unknown_and_disabled_options_throw(self):
		for bad_title in ("Disabled Option", "No Such Option"):
			with self.assertRaisesRegex(frappe.ValidationError, "not available"):
				delivery_charge_for(bad_title, 50)

	# --- Shipment factory seam ------------------------------------------------

	def test_factory_uses_customer_choice_and_pins_rate(self):
		sales_order = self.tracked_sales_order()
		frappe.db.set_value("Sales Order", sales_order.name, EXPRESS_CHOICE)
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)

		self.assertEqual(shipment.custom_service_type, "fedex_priority_overnight")
		self.assertEqual(shipment.custom_slug, "fedex")
		self.assertEqual(shipment.custom_shipper_account_id, "shipper-express")
		self.assertEqual(shipment.carrier_service, "Express Delivery")
		self.assertEqual(shipment.custom_rate_selected, 1)

	def test_factory_falls_back_to_settings_defaults(self):
		sales_order = self.tracked_sales_order()
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)

		settings = frappe.get_doc("AfterShip Settings")
		self.assertEqual(shipment.custom_service_type, settings.default_service_type)
		self.assertFalse(shipment.custom_rate_selected)

	def test_return_leg_ignores_customer_choice(self):
		sales_order = self.tracked_sales_order()
		frappe.db.set_value("Sales Order", sales_order.name, EXPRESS_CHOICE)
		forward_dn = self.tracked_forward_dn(sales_order)
		return_note = self.tracked_return_dn(forward_dn, return_qty=2)
		shipment = self.tracked_draft_shipment(return_note)

		settings = frappe.get_doc("AfterShip Settings")
		self.assertEqual(shipment.custom_is_return, 1)
		self.assertEqual(shipment.custom_service_type, settings.default_service_type)
		self.assertFalse(shipment.custom_rate_selected)
