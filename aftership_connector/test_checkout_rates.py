# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Live checkout rate quoting (quote_delivery_options): quote-to-option matching, markup + handling
math, FX conversion, carrier-failure fallback, free_above on live prices, disabled-row exclusion.

Real DB; the ONLY substituted call in this module is ShippingClient.rate_shop — the true outbound
HTTP boundary (a checkout quote is meaningless without a carrier response to shape, and no test may
ever hit the real AfterShip API). Everything downstream of that boundary — option matching, pricing
math, the REAL erpnext get_exchange_rate against seeded Currency Exchange rows — runs for real.

Settings mutations are restored with commit (same leak-guard as test_delivery_options).

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_checkout_rates
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils.data import flt

from aftership_connector import test_helpers as helpers
from aftership_connector.api.checkout import delivery_charge_account, quote_delivery_options
from aftership_connector.api.client import ShippingClient
from aftership_connector.test_delivery_options import (
	option_row,
	restore_delivery_options,
	save_delivery_options,
)

RATE_OPTIONS = [
	{
		"title": "Free Delivery",
		"description": "Delivered in 5-7 business days",
		"charge_amount": 0,
		"free_above": 0,
		"markup_percent": 0,
		"handling_fee": 0,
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
		"markup_percent": 0,
		"handling_fee": 0,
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
		"markup_percent": 10,
		"handling_fee": 2,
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
		"markup_percent": 0,
		"handling_fee": 0,
		"slug": "fedex",
		"shipper_account_id": "shipper-disabled",
		"service_type": "fedex_first_overnight",
		"enabled": 0,
	},
]

# quote_delivery_options only checks these payloads for truthiness before handing them to the
# (substituted) carrier boundary, so minimal placeholders keep the tests focused on pricing.
PARCELS = [{"box_type": "custom"}]
SHIP_FROM = {"country": "USA"}
SHIP_TO = {"country": "USA"}


def express_quote(amount, currency):
	return helpers.rate_quote("shipper-express", "fedex", "fedex_priority_overnight", amount, currency)


def standard_quote(amount, currency):
	return helpers.rate_quote("shipper-standard", "fedex", "fedex_express_saver", amount, currency)


def free_quote(amount, currency):
	return helpers.rate_quote("shipper-free", "fedex", "fedex_ground", amount, currency)


class CheckoutRateQuoteTest(helpers.TrackedDocsMixin, FrappeTestCase):
	def setUp(self):
		super().setUp()
		settings = frappe.get_doc("AfterShip Settings")
		original_rows = [row.as_dict() for row in settings.delivery_options]
		self.addCleanup(restore_delivery_options, original_rows)
		save_delivery_options(RATE_OPTIONS)

	def quote(self, quotes, cart_total=50, base_currency="INR"):
		with patch.object(ShippingClient, "rate_shop", return_value=quotes) as rate_shop:
			rates = quote_delivery_options(PARCELS, SHIP_FROM, SHIP_TO, cart_total, base_currency)
		return rates, rate_shop

	def rate_titled(self, rates, title):
		return next(rate for rate in rates if rate["title"] == title)

	# --- Matching + markup/handling math --------------------------------------

	def test_matched_quotes_priced_live_and_unmatched_fall_back(self):
		# Quotes for 2 of the 3 enabled options; Standard gets no quote -> backup charge.
		rates, rate_shop = self.quote([free_quote(8.5, "INR"), express_quote(100.0, "INR")])

		rate_shop.assert_called_once()
		self.assertEqual(
			[rate["title"] for rate in rates],
			["Free Delivery", "Standard Delivery", "Express Delivery"],
		)

		free, standard, express = rates
		self.assertEqual(free["amount"], 8.5)  # 8.5 x (1 + 0%) + 0
		self.assertTrue(free["is_live_rate"])
		self.assertEqual(express["amount"], 112.0)  # 100 x 1.10 + 2 handling
		self.assertTrue(express["is_live_rate"])
		self.assertEqual(standard["amount"], 15.0)  # backup charge_amount
		self.assertFalse(standard["is_live_rate"])
		self.assertFalse(any(rate["is_free"] for rate in rates))

	# --- FX conversion ---------------------------------------------------------

	def test_foreign_quote_converts_via_seeded_exchange_rate(self):
		for name in helpers.seed_currency_exchange({"USD": 83.0}):
			self.track("Currency Exchange", name)
		rates, _ = self.quote([express_quote(1.0, "USD")], base_currency="INR")

		express = self.rate_titled(rates, "Express Delivery")
		self.assertEqual(express["amount"], 93.3)  # (1 USD x 83) x 1.10 + 2, rounded to 2dp
		self.assertTrue(express["is_live_rate"])

	def test_unconvertible_quote_currency_falls_back_to_backup(self):
		# No Currency Exchange for ZWL -> the real get_exchange_rate cannot resolve -> backup charge.
		rates, _ = self.quote([standard_quote(20.0, "ZWL")], base_currency="INR")

		standard = self.rate_titled(rates, "Standard Delivery")
		self.assertEqual(standard["amount"], 15.0)
		self.assertFalse(standard["is_live_rate"])

	# --- Carrier failure never breaks checkout ----------------------------------

	def test_rate_shop_failure_prices_everything_at_backup(self):
		with patch.object(ShippingClient, "rate_shop", side_effect=ConnectionError("carrier down")):
			rates = quote_delivery_options(PARCELS, SHIP_FROM, SHIP_TO, 50, "INR")

		self.assertEqual([rate["amount"] for rate in rates], [0.0, 15.0, 35.0])
		self.assertFalse(any(rate["is_live_rate"] for rate in rates))

	def test_missing_payload_skips_the_carrier_entirely(self):
		# No parcels (e.g. no shipping address yet) -> zero network, straight to backup pricing.
		with patch.object(ShippingClient, "rate_shop") as rate_shop:
			rates = quote_delivery_options([], None, None, 50, "INR")

		rate_shop.assert_not_called()
		self.assertEqual([rate["amount"] for rate in rates], [0.0, 15.0, 35.0])

	# --- free_above on a live-priced row ----------------------------------------

	def test_free_above_is_strictly_above_on_live_priced_rows(self):
		# Standard: free_above 100. AT the threshold -> charged the live price.
		at_threshold, _ = self.quote([standard_quote(20.0, "INR")], cart_total=100)
		standard = self.rate_titled(at_threshold, "Standard Delivery")
		self.assertFalse(standard["is_free"])
		self.assertEqual(standard["amount"], 20.0)
		self.assertTrue(standard["is_live_rate"])

		# ABOVE the threshold -> free wins over the live price.
		above_threshold, _ = self.quote([standard_quote(20.0, "INR")], cart_total=100.01)
		standard = self.rate_titled(above_threshold, "Standard Delivery")
		self.assertTrue(standard["is_free"])
		self.assertEqual(standard["amount"], 0.0)

	# --- Disabled rows -----------------------------------------------------------

	def test_disabled_option_is_never_quoted_nor_returned(self):
		disabled_quote = helpers.rate_quote("shipper-disabled", "fedex", "fedex_first_overnight", 5.0, "INR")
		rates, rate_shop = self.quote([disabled_quote])

		self.assertNotIn("Disabled Option", [rate["title"] for rate in rates])
		shipper_account_ids = rate_shop.call_args.args[1]
		self.assertEqual(shipper_account_ids, ["shipper-free", "shipper-standard", "shipper-express"])


NET_RULE = "AS TEST Net Tiers (owned)"
FIXED_RULE = "AS TEST Fixed (owned)"
GAP_RULE = "AS TEST Gapped Tiers (owned)"
WEIGHT_RULE = "AS TEST Weight Tiers (owned)"

# The option that carries the Backup Shipping Rule under test. shipper/service match express_quote so
# the same row can be exercised on both the backup (no quote) and live (matched quote) paths.
RULE_TITLE = "Rule Delivery"


def linked_option(rule, charge_amount=35, free_above=0, **overrides):
	option = {
		"title": RULE_TITLE,
		"description": "priced by backup shipping rule",
		"charge_amount": charge_amount,
		"free_above": free_above,
		"markup_percent": 10,
		"handling_fee": 2,
		"shipping_rule": rule,
		"slug": "fedex",
		"shipper_account_id": "shipper-express",
		"service_type": "fedex_priority_overnight",
		"enabled": 1,
	}
	option.update(overrides)
	return option


class ShippingRuleBackupPricingTest(helpers.TrackedDocsMixin, FrappeTestCase):
	"""Backup pricing when a delivery option links an ERPNext Shipping Rule: value/weight tiers, the
	rule superseding the flat Backup Charge and Free Above, live-rate override, and a deleted rule
	falling back to the flat charge. Real DB, real Shipping Rule; the only substituted call is rate_shop.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		helpers.seed_base_fixtures()
		cls.net_rule = helpers.ensure_shipping_rule(
			NET_RULE, "Net Total", tiers=[(0, 500, 100), (500, 1000, 50), (1000, 0, 0)]
		)
		cls.fixed_rule = helpers.ensure_shipping_rule(FIXED_RULE, "Fixed", shipping_amount=42)
		# Gapped Net Total rule: no catch-all "and above" tier and lowest band starts at 100, so a cart
		# below the lowest band or above the top band matches NO tier -> must fall back to the flat charge.
		cls.gap_rule = helpers.ensure_shipping_rule(
			GAP_RULE, "Net Total", tiers=[(100, 500, 100), (500, 1000, 50)]
		)
		cls.weight_rule = helpers.ensure_shipping_rule(
			WEIGHT_RULE, "Net Weight", tiers=[(0, 5, 20), (5, 10, 40)]
		)
		cls.rule_account = frappe.db.get_value("Shipping Rule", cls.net_rule, "account")

	@classmethod
	def tearDownClass(cls):
		for rule in (NET_RULE, FIXED_RULE, GAP_RULE, WEIGHT_RULE):
			frappe.delete_doc("Shipping Rule", rule, force=True, ignore_permissions=True, ignore_missing=True)
		frappe.db.commit()
		super().tearDownClass()

	def setUp(self):
		super().setUp()
		original_rows = [option_row(row) for row in frappe.get_doc("AfterShip Settings").delivery_options]
		self.addCleanup(restore_delivery_options, original_rows)

	def price(
		self,
		options,
		cart_total=1000,
		cart_net_total=None,
		cart_weight=None,
		base_net_total=None,
		conversion_rate=None,
	):
		"""Backup-only path: no parcels means the carrier is never called, so every row is priced by
		its backup (linked rule or flat charge). Returns the single RULE_TITLE rate."""
		save_delivery_options(options)
		rates = quote_delivery_options(
			[],
			None,
			None,
			cart_total,
			"INR",
			cart_net_total=cart_net_total,
			cart_weight=cart_weight,
			base_net_total=base_net_total,
			conversion_rate=conversion_rate,
		)
		return next(rate for rate in rates if rate["title"] == RULE_TITLE)

	# --- 1. Tiered pricing by the linked rule ------------------------------------

	def test_linked_rule_prices_backup_by_net_total_tier(self):
		bands = {300: 100.0, 700: 50.0, 1500: 0.0}
		for cart_net_total, expected in bands.items():
			rate = self.price([linked_option(self.net_rule)], cart_net_total=cart_net_total)
			self.assertEqual(rate["amount"], expected, f"net total {cart_net_total}")
			self.assertEqual(rate["is_free"], expected == 0.0)
			self.assertFalse(rate["is_live_rate"])

	# --- 2. Rule supersedes the option's own charge_amount AND free_above --------

	def test_linked_rule_supersedes_flat_charge_and_free_above(self):
		# Small cart: unlinked this would go free (cart_total 1000 > free_above 50) or charge 35.
		# Linked -> the rule's 0-500 tier (100) wins over both.
		small = self.price(
			[linked_option(self.net_rule, charge_amount=35, free_above=50)],
			cart_total=1000,
			cart_net_total=300,
		)
		self.assertEqual(small["amount"], 100.0)
		self.assertFalse(small["is_free"])

		# Large cart below free_above: free_above (50) could NOT waive this, so a 0 amount proves the
		# rule's own 1000+ free tier fired, not the option's free_above logic.
		large = self.price(
			[linked_option(self.net_rule, charge_amount=35, free_above=50)],
			cart_total=10,
			cart_net_total=1500,
		)
		self.assertEqual(large["amount"], 0.0)
		self.assertTrue(large["is_free"])

	# --- 3. A matching live quote still overrides a linked option ----------------

	def test_live_quote_overrides_linked_rule(self):
		save_delivery_options([linked_option(self.net_rule)])
		with patch.object(ShippingClient, "rate_shop", return_value=[express_quote(100.0, "INR")]):
			rates = quote_delivery_options(PARCELS, SHIP_FROM, SHIP_TO, 1000, "INR", cart_net_total=300)
		rate = next(rate for rate in rates if rate["title"] == RULE_TITLE)
		self.assertEqual(rate["amount"], 112.0)  # 100 x 1.10 + 2; the rule's 300-tier (100) is ignored
		self.assertTrue(rate["is_live_rate"])

	# --- 4. Deleted linked rule falls back to the flat charge, never throws ------

	def test_deleted_linked_rule_falls_back_to_flat_charge(self):
		temp_rule = helpers.ensure_shipping_rule(
			"AS TEST Doomed Rule", "Net Total", tiers=[(0, 0, 500)]
		)
		save_delivery_options([linked_option(temp_rule, charge_amount=35)])
		frappe.delete_doc("Shipping Rule", temp_rule, force=True, ignore_permissions=True)
		frappe.clear_document_cache("Shipping Rule", temp_rule)

		rate = quote_delivery_options([], None, None, 1000, "INR", cart_net_total=300)[0]
		self.assertEqual(rate["title"], RULE_TITLE)
		self.assertEqual(rate["amount"], 35.0)  # flat charge_amount, not the deleted rule's 500
		self.assertFalse(rate["is_live_rate"])

	# --- 5. Unlinked option unchanged: flat charge + strictly-above free_above ---

	def test_unlinked_option_keeps_flat_charge_and_free_above(self):
		unlinked = linked_option(None, charge_amount=15, free_above=100, shipping_rule=None)
		at_threshold = self.price([unlinked], cart_total=100, cart_net_total=100)
		self.assertEqual(at_threshold["amount"], 15.0)  # AT the threshold -> still charged
		self.assertFalse(at_threshold["is_free"])

		above = self.price([unlinked], cart_total=100.01, cart_net_total=100.01)
		self.assertEqual(above["amount"], 0.0)  # strictly above -> free
		self.assertTrue(above["is_free"])

	# --- 6. Fixed-type rule ignores the cart entirely ---------------------------

	def test_fixed_rule_charges_shipping_amount_regardless_of_cart(self):
		for cart_net_total in (300, 5000):
			rate = self.price([linked_option(self.fixed_rule)], cart_net_total=cart_net_total)
			self.assertEqual(rate["amount"], 42.0, f"net total {cart_net_total}")
			self.assertFalse(rate["is_live_rate"])

	# --- No matching tier / zero weight -> flat charge, NOT free ----------------

	def test_net_total_no_matching_tier_falls_back_to_flat_charge(self):
		# GAP_RULE bands cover 100-1000 only (no "and above" catch-all). A matched band prices by tier;
		# a cart below the lowest band or above the top band matches nothing -> the flat charge, not 0/free.
		matched = self.price([linked_option(self.gap_rule, charge_amount=35)], cart_net_total=300)
		self.assertEqual(flt(matched["amount"]), 100.0)

		below = self.price([linked_option(self.gap_rule, charge_amount=35)], cart_net_total=50)
		self.assertEqual(flt(below["amount"]), 35.0)
		self.assertFalse(below["is_free"])

		above = self.price([linked_option(self.gap_rule, charge_amount=35)], cart_net_total=5000)
		self.assertEqual(flt(above["amount"]), 35.0)
		self.assertFalse(above["is_free"])

	def test_net_weight_rule_prices_by_weight_but_zero_weight_falls_back(self):
		matched = self.price([linked_option(self.weight_rule, charge_amount=35)], cart_weight=3)
		self.assertEqual(flt(matched["amount"]), 20.0)  # 0-5kg band
		heavier = self.price([linked_option(self.weight_rule, charge_amount=35)], cart_weight=8)
		self.assertEqual(flt(heavier["amount"]), 40.0)  # 5-10kg band

		# Zero weight = no weight information (never a genuine "free" band) -> flat charge, not 0.
		no_weight = self.price([linked_option(self.weight_rule, charge_amount=35)], cart_weight=0)
		self.assertEqual(flt(no_weight["amount"]), 35.0)
		self.assertFalse(no_weight["is_free"])

	# --- Multi-currency: company-currency band amount / conversion_rate ----------

	def test_net_total_amount_converts_by_conversion_rate(self):
		# Bands are COMPANY currency: match on base_net_total (company), then divide the band amount
		# back to txn currency (ERPNext ShippingRule.apply: flt(band / conversion_rate, 2)).
		rate = self.price([linked_option(self.net_rule)], base_net_total=300, conversion_rate=80)
		self.assertEqual(rate["amount"], flt(100.0 / 80, 2))  # 300 -> 0-500 band (100 INR) / 80
		self.assertFalse(rate["is_live_rate"])
		self.assertFalse(rate["is_free"])

	def test_fixed_amount_converts_by_conversion_rate(self):
		rate = self.price([linked_option(self.fixed_rule)], conversion_rate=80)
		self.assertEqual(rate["amount"], flt(42.0 / 80, 2))  # 42 INR flat / 80

	def test_net_weight_amount_converts_by_conversion_rate(self):
		# Weight is currency-agnostic, so the MATCH is on the unconverted weight, but the band amount is
		# still company currency and must be divided back to txn currency.
		rate = self.price([linked_option(self.weight_rule)], cart_weight=3, conversion_rate=80)
		self.assertEqual(rate["amount"], flt(20.0 / 80, 2))  # 0-5kg band (20 INR) / 80

	def test_conversion_rate_defaults_to_one_without_divide_error(self):
		# Absent/None conversion_rate must behave as 1.0 (older ecommerce builds don't thread it).
		rate = self.price([linked_option(self.net_rule)], base_net_total=300)
		self.assertEqual(rate["amount"], 100.0)

	# --- 8. Endpoint response shape is unchanged --------------------------------

	def test_priced_option_shape_is_unchanged(self):
		rate = self.price([linked_option(self.net_rule)], cart_net_total=300)
		self.assertEqual(set(rate), {"title", "description", "amount", "is_live_rate", "is_free"})

	# --- delivery_charge_account helper -----------------------------------------

	def test_delivery_charge_account_resolves_linked_rule_account(self):
		save_delivery_options([linked_option(self.net_rule)])
		self.assertEqual(delivery_charge_account(RULE_TITLE), self.rule_account)

	def test_delivery_charge_account_is_none_when_unlinked_or_unknown(self):
		save_delivery_options([linked_option(None, shipping_rule=None)])
		self.assertIsNone(delivery_charge_account(RULE_TITLE))
		self.assertIsNone(delivery_charge_account("No Such Option"))
