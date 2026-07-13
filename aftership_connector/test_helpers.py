# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Shared, self-seeding real-DB fixtures for the AfterShip integration test suite.

No test-doubles are used anywhere in this suite. The CI suite runs KEYLESS and NETWORK-FREE:
no AfterShip HTTP call ever leaves the process, and no test asserts a test-double echo.

GUARD-PRESET technique (how a "shipped" shipment is produced with zero external calls, no test-double):
`aftership_connector.shipment.before_submit` guards its outbound calls on the persisted ids:
    if not doc.awb_number: buy_label(...)
    if not doc.custom_aftership_tracking_id: create_tracking(...)
So a test builds the draft via the factory, then PRE-SETS on the draft exactly the fields a real
label/tracking WOULD have produced (awb_number, custom_label_url, custom_aftership_tracking_id,
custom_cost_amount/currency) and calls submit(). The guard SKIPS buy_label + create_tracking (no key,
no network, no test-double) while the REAL on_submit write-back to the Sales Order still fires. `preset_label()`
and `preset_return_label()` apply the presets. This exercises the true doc_events + SO write-back offline.

Live sandbox tests (test_sandbox.py) are gated with `@require_sandbox` / `HAS_AFTERSHIP_SANDBOX`
(india_compliance-style credential gating) and are SKIPPED in CI.

Cleanup doctrine (india_compliance / lms style): the ERPNext + ecommerce submit chain issues a real
`frappe.db.commit()` mid-flow, so FrappeTestCase's per-class rollback CANNOT be relied on and we do NOT
patch commit. Instead every doc a test creates is registered on `TrackedDocsMixin` and cancelled +
deleted (children before parents) in `tearDown`, leaving DB counts unchanged after a full run.

Public surface used by the suite:
  - Constants: COMPANY, CUSTOMER, ITEM, WAREHOUSE, COMPANY_ADDRESS, SHIPPING_ADDRESS, PARCEL_TEMPLATE,
    and the payment MOP names (GIFT_CARD_MOP, LOYALTY_MOP, GATEWAY_MOP, GATEWAY_ALT_MOP, LOYALTY_PROGRAM).
  - Seeding: seed_base_fixtures(), receive_stock(), seed_currency_exchange().
  - Order/DN/shipment builders: make_sales_order(), make_multi_item_sales_order(),
    make_ecommerce_sales_order(), make_forward_delivery_note(), make_return_delivery_note(),
    build_shipment().
  - Instrument builders: gift_card_payment_row(), loyalty_payment_row(), gateway_payment_row(),
    coupon_instrument_row(), apply_order_level_coupon(), apply_gift_card_payment(), make_gift_card().
  - Plain rate dicts (data, not test-doubles): rate_quote().
  - Test base: TrackedDocsMixin.
"""

import os
import unittest

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
from frappe.tests.utils import FrappeTestCase
from frappe.utils.data import flt, nowdate, today

COMPANY = "BWH Studios"
CUSTOMER = "AS Test Customer"
ITEM = "AS-WIDGET"
ITEM_GROUP = "AS Test Group"
WAREHOUSE = "Goods In Transit - BS"
COMPANY_ADDRESS = "AS Boston Warehouse-Shipping"
SHIPPING_ADDRESS = "AS Mountain View-Shipping"
PARCEL_TEMPLATE = "Medium Box"

GIFT_CARD_MOP = "Gift Certificate"
LOYALTY_MOP = "Loyalty Points"
GATEWAY_MOP = "Stripe"
GATEWAY_ALT_MOP = "Cash"  # a real, always-present gateway MOP for Payment Entry refund tests
LOYALTY_PROGRAM = "TEST-LOYALTY"


# --- Self-seeding base fixtures ----------------------------------------------


def resolve_company():
	"""The named test company if present, else whatever company the site has (fresh-site portability)."""
	if frappe.db.exists("Company", COMPANY):
		return COMPANY
	return frappe.defaults.get_global_default("company") or frappe.get_all("Company", pluck="name")[0]


def ensure_item_group():
	"""A leaf Item Group. Sites can have only group nodes (e.g. All Item Groups), which Item rejects."""
	leaf = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
	if leaf:
		return leaf
	if not frappe.db.exists("Item Group", ITEM_GROUP):
		frappe.get_doc(
			{
				"doctype": "Item Group",
				"item_group_name": ITEM_GROUP,
				"parent_item_group": "All Item Groups",
				"is_group": 0,
			}
		).insert(ignore_permissions=True)
	return ITEM_GROUP


def ensure_item():
	if frappe.db.exists("Item", ITEM):
		return ITEM
	frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": ITEM,
			"item_name": ITEM,
			"item_group": ensure_item_group(),
			"stock_uom": "Nos",
			"is_stock_item": 1,
			"weight_per_unit": 1.0,
			"weight_uom": "Kg",
		}
	).insert(ignore_permissions=True)
	return ITEM


def ensure_customer():
	if frappe.db.exists("Customer", CUSTOMER):
		return CUSTOMER
	frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": CUSTOMER,
			"customer_type": "Individual",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name"),
		}
	).insert(ignore_permissions=True)
	return CUSTOMER


def ensure_address(title, city, state, pincode, link_doctype, link_name, is_company_address=0):
	"""Address autoname = "{address_title}-{address_type}"; seed + link idempotently."""
	name = frappe.db.get_value("Address", {"address_title": title}, "name")
	if not name:
		address = frappe.get_doc(
			{
				"doctype": "Address",
				"address_title": title,
				"address_type": "Shipping",
				"address_line1": f"{city} test street 1",
				"city": city,
				"state": state,
				"pincode": pincode,
				"country": "United States",
				"phone": "+1-555-0100",
				"email_id": "as-flow@example.com",
				"is_shipping_address": 1,
			}
		)
		address.insert(ignore_permissions=True)
		name = address.name
	address = frappe.get_doc("Address", name)
	if not any(link.link_name == link_name for link in address.links):
		address.append("links", {"link_doctype": link_doctype, "link_name": link_name})
		if is_company_address:
			address.is_your_company_address = 1
		address.save(ignore_permissions=True)
	return name


def ensure_parcel_template():
	if frappe.db.exists("Shipment Parcel Template", PARCEL_TEMPLATE):
		return PARCEL_TEMPLATE
	frappe.get_doc(
		{
			"doctype": "Shipment Parcel Template",
			"parcel_template_name": PARCEL_TEMPLATE,
			"length": 35,
			"width": 25,
			"height": 15,
			"weight": 0.4,
		}
	).insert(ignore_permissions=True)
	return PARCEL_TEMPLATE


def ensure_mode_of_payment(name):
	if not frappe.db.exists("Mode of Payment", name):
		# "type" is a select whose options vary by site (this bench forbids "General"); "Cash" is always valid.
		frappe.get_doc({"doctype": "Mode of Payment", "mode_of_payment": name, "type": "Cash"}).insert(
			ignore_permissions=True
		)
	return name


def ensure_loyalty_program():
	"""SO.custom_loyaltyprogram links the ivend_loyality "Loyalty Setup" doctype. The shipment flow never
	reads loyalty; the row only needs to exist so the SO Link validates."""
	if frappe.db.exists("Loyalty Setup", LOYALTY_PROGRAM):
		return LOYALTY_PROGRAM
	company = resolve_company()
	expense_account = frappe.db.get_value(
		"Account", {"company": company, "account_type": "Expense Account", "is_group": 0}, "name"
	) or frappe.db.get_value("Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name")
	cost_center = frappe.db.get_value("Company", company, "cost_center") or frappe.db.get_value(
		"Cost Center", {"company": company, "is_group": 0}, "name"
	)
	frappe.get_doc(
		{
			"doctype": "Loyalty Setup",
			"code": LOYALTY_PROGRAM,
			"description": "AfterShip flow test loyalty program",
			"company": company,
			"expense_account": expense_account,
			"cost_center": cost_center,
			"points_setup_on_return": "Allow with 0 Points",
		}
	).insert(ignore_permissions=True)
	return LOYALTY_PROGRAM


def seed_base_fixtures():
	"""Idempotently seed everything the suite depends on. Safe to call from every setUpClass."""
	ensure_customer()
	ensure_item()
	ensure_parcel_template()
	ensure_loyalty_program()
	ensure_address(COMPANY_ADDRESS, "Boston", "Massachusetts", "02108", "Company", COMPANY, is_company_address=1)
	ensure_address(SHIPPING_ADDRESS, "Mountain View", "California", "94043", "Customer", CUSTOMER)
	for mop in (GIFT_CARD_MOP, LOYALTY_MOP, GATEWAY_MOP, GATEWAY_ALT_MOP):
		ensure_mode_of_payment(mop)


def seed_currency_exchange(rates=None):
	"""Seed real Currency Exchange rows so the REAL `get_exchange_rate` resolves offline + deterministically
	(no external FX API call, no test-double). Returns the created Currency Exchange names for teardown."""
	rates = rates or {"USD": 83.0, "HKD": 10.6}
	base = frappe.get_cached_value("Company", resolve_company(), "default_currency") or "INR"
	created = []
	for from_currency, rate in rates.items():
		if from_currency == base:
			continue
		existing = frappe.db.get_value(
			"Currency Exchange",
			{"from_currency": from_currency, "to_currency": base, "date": nowdate()},
			"name",
		)
		if existing:
			continue
		exchange = frappe.get_doc(
			{
				"doctype": "Currency Exchange",
				"from_currency": from_currency,
				"to_currency": base,
				"exchange_rate": rate,
				"date": nowdate(),
				"for_buying": 1,
				"for_selling": 1,
			}
		)
		exchange.flags.ignore_permissions = True
		exchange.insert()
		created.append(exchange.name)
	return created


def ensure_shipping_rule(label, calculate_based_on="Net Total", tiers=None, shipping_amount=0, account=None):
	"""Idempotently create a real Selling Shipping Rule the backup-pricing path can resolve.
	`tiers` is a list of (from_value, to_value, shipping_amount) rows for Net Total/Net Weight rules
	(to_value 0 = "and above"); `shipping_amount` is the flat charge for a Fixed rule. Returns the name."""
	if frappe.db.exists("Shipping Rule", label):
		return label
	company = resolve_company()
	account = account or frappe.db.get_value(
		"Account", {"company": company, "root_type": "Expense", "is_group": 0}, "name"
	)
	cost_center = frappe.db.get_value("Company", company, "cost_center") or frappe.db.get_value(
		"Cost Center", {"company": company, "is_group": 0}, "name"
	)
	rule = frappe.get_doc(
		{
			"doctype": "Shipping Rule",
			"label": label,
			"shipping_rule_type": "Selling",
			"calculate_based_on": calculate_based_on,
			"shipping_amount": shipping_amount,
			"company": company,
			"account": account,
			"cost_center": cost_center,
		}
	)
	for from_value, to_value, amount in tiers or []:
		rule.append(
			"conditions", {"from_value": from_value, "to_value": to_value, "shipping_amount": amount}
		)
	rule.flags.ignore_permissions = True
	rule.insert()
	return rule.name


def receive_stock(quantity=10):
	"""Bring stock into the warehouse via a real Material Receipt so a Delivery Note can ship it."""
	receipt = frappe.new_doc("Stock Entry")
	receipt.stock_entry_type = "Material Receipt"
	receipt.company = COMPANY
	receipt.append(
		"items",
		{"item_code": ITEM, "qty": quantity, "t_warehouse": WAREHOUSE, "basic_rate": 100},
	)
	receipt.insert(ignore_permissions=True)
	receipt.submit()
	return receipt


# --- Sales Order builders ----------------------------------------------------


def _new_sales_order(lines, ecommerce_status=None, is_store_pickup=0, payment_mode=None):
	"""Skeleton submitted Sales Order from `lines` (list of (qty, rate)). Single source of truth for the
	SO shape the whole suite ships from."""
	sales_order = frappe.new_doc("Sales Order")
	sales_order.company = COMPANY
	sales_order.customer = CUSTOMER
	sales_order.transaction_date = today()
	sales_order.delivery_date = today()
	sales_order.currency = "INR"
	sales_order.custom_is_store_pickup = is_store_pickup
	if ecommerce_status:
		sales_order.custom_ecommerce_status = ecommerce_status
	if payment_mode:
		sales_order.custom_ecommerce_payment_mode = payment_mode
	for qty, rate in lines:
		sales_order.append(
			"items",
			{"item_code": ITEM, "qty": qty, "rate": rate, "warehouse": WAREHOUSE, "delivery_date": today()},
		)
	return sales_order


def make_sales_order(quantity=5, rate=250, ecommerce_status=None, is_store_pickup=0):
	sales_order = _new_sales_order([(quantity, rate)], ecommerce_status, is_store_pickup)
	sales_order.insert(ignore_permissions=True)
	sales_order.submit()
	return sales_order


def make_multi_item_sales_order(lines, ecommerce_status=None, is_store_pickup=0):
	"""Submitted SO with N item lines (same ITEM, distinct rates)."""
	sales_order = _new_sales_order(lines, ecommerce_status, is_store_pickup)
	sales_order.insert(ignore_permissions=True)
	sales_order.submit()
	return sales_order


def make_ecommerce_sales_order(payment_mode, payments=None, coupons=None, discount_fields=None):
	"""Submitted SO carrying exactly the instrument fields/rows a given ecommerce payment path sets.
	quantity 5 @ 250 = 1250 gross."""
	sales_order = _new_sales_order(
		[(5, 250)], ecommerce_status="Order Received", payment_mode=payment_mode
	)
	for row in payments or []:
		sales_order.append("custom_payments", row)
	for row in coupons or []:
		sales_order.append("custom_ivend_coupons", row)
	for field, value in (discount_fields or {}).items():
		sales_order.set(field, value)
	sales_order.insert(ignore_permissions=True)
	sales_order.submit()
	return sales_order


# --- Delivery Note builders --------------------------------------------------


def make_forward_delivery_note(sales_order):
	delivery_note = make_delivery_note(sales_order.name)
	delivery_note.company_address = COMPANY_ADDRESS
	delivery_note.shipping_address_name = SHIPPING_ADDRESS
	for row in delivery_note.items:
		row.warehouse = WAREHOUSE
	delivery_note.insert(ignore_permissions=True)
	delivery_note.submit()
	return delivery_note


def make_return_delivery_note(forward_delivery_note, return_qty=None):
	"""Partial return by default (keep ivendnext_ecommerce's full-return reversal out of the way).
	Pass return_qty=None for a full return (negatives as make_sales_return produces)."""
	return_note = make_sales_return(forward_delivery_note.name)
	return_note.company_address = COMPANY_ADDRESS
	return_note.shipping_address_name = SHIPPING_ADDRESS
	if return_qty is not None:
		for row in return_note.items:
			row.qty = -abs(return_qty)
	return_note.insert(ignore_permissions=True)
	return_note.submit()
	return return_note


def build_shipment(delivery_note):
	"""Draft Shipment via the real factory (adds addresses, DN row, default parcel, defaults)."""
	from aftership_connector.shipment import create_aftership_shipment

	name = create_aftership_shipment(delivery_note.name)
	return frappe.get_doc("Shipment", name)


# --- Guard-preset: make a "shipped" shipment with NO external call and NO test-double ------------------


def preset_label(shipment, awb="TEST-AWB-0001", tracking_id="TEST-TRK-0001", cost_amount=41.31, cost_currency="USD"):
	"""Pre-set on the DRAFT the fields a real buy_label + create_tracking WOULD produce, so the
	before_submit idempotency guard (`if not doc.awb_number` / `if not doc.custom_aftership_tracking_id`)
	SKIPS both outbound calls. No key, no network, no test-double. Caller then submit()s and the real on_submit
	write-back fires. Returns the shipment for chaining."""
	shipment.awb_number = awb
	shipment.custom_label_url = f"https://example.test/label/{awb}.pdf"
	shipment.custom_aftership_tracking_id = tracking_id
	shipment.shipment_id = f"lbl-{awb}"
	shipment.custom_cost_amount = flt(cost_amount)
	shipment.custom_cost_currency = cost_currency
	# A real shipped shipment already has a selected rate; setting this makes before_submit's
	# maybe_select_cheapest_rate early-return so the carrier /rates endpoint is never called (network-free).
	shipment.custom_rate_selected = 1
	shipment.custom_tag = "Pending"
	shipment.custom_subtag = "Pending_001"
	shipment.tracking_status = "In Progress"
	shipment.tracking_url = f"https://track.aftership.com/{shipment.custom_slug}/{awb}"
	return shipment


def preset_return_label(shipment, awb="TEST-RET-AWB-0001", tracking_id="TEST-RET-TRK-0001"):
	"""Guard-preset for a RETURN shipment (swapped parties). Same skip-the-boundary effect."""
	return preset_label(shipment, awb=awb, tracking_id=tracking_id)


def submit_preset_forward(delivery_note, awb="TEST-AWB-0001", tracking_id="TEST-TRK-0001"):
	"""Factory -> guard-preset -> submit a forward shipment offline. Returns the submitted Shipment doc."""
	shipment = build_shipment(delivery_note)
	preset_label(shipment, awb=awb, tracking_id=tracking_id)
	shipment.submit()
	return frappe.get_doc("Shipment", shipment.name)


def submit_preset_return(return_delivery_note, awb="TEST-RET-AWB-0001", tracking_id="TEST-RET-TRK-0001"):
	shipment = build_shipment(return_delivery_note)
	preset_return_label(shipment, awb=awb, tracking_id=tracking_id)
	shipment.submit()
	return frappe.get_doc("Shipment", shipment.name)


def recompute_ecommerce_status(sales_order_name):
	"""Run the REAL ivendnext_ecommerce status recompute synchronously.

	In production this runs via `frappe.enqueue(..., enqueue_after_commit=True)` (Delivery Note on_submit).
	FrappeTestCase never commits, so that job never fires in-test. We call the real function directly (NOT a
	a real call, NOT an overridden frappe.enqueue) so the assembled full-return flow reaches its true `Returned` state.
	"""
	from ivendnext_ecommerce.utils import update_sales_order_ecommerce_status

	update_sales_order_ecommerce_status(sales_order_name)


# --- Live-sandbox credential gate (india_compliance-style) -------------------------------------


def has_aftership_sandbox():
	"""True only when an AfterShip api_key is configured AND live sandbox tests are explicitly opted in
	(AFTERSHIP_LIVE_SANDBOX=1). The explicit env opt-in guarantees CI stays keyless/network-free even on a
	site that happens to carry a key — mirrors india_compliance gating remote-credential tests off by default.
	"""
	if os.environ.get("AFTERSHIP_LIVE_SANDBOX") != "1":
		return False
	try:
		return bool(frappe.get_cached_doc("AfterShip Settings").get_password("api_key"))
	except Exception:
		return False


HAS_AFTERSHIP_SANDBOX = has_aftership_sandbox()

require_sandbox = unittest.skipUnless(
	HAS_AFTERSHIP_SANDBOX,
	"AfterShip live sandbox not configured (set AFTERSHIP_LIVE_SANDBOX=1 with an api_key to run).",
)


# --- Instrument builders (what a payment/discount composition writes on the SO) ---


def gift_card_payment_row(amount, reference_no="GC-FLOW-1"):
	return {"mode_of_payment": GIFT_CARD_MOP, "amount": amount, "reference_no": reference_no}


def loyalty_payment_row(amount, reference_no="LOYALTY-FLOW-1"):
	return {"mode_of_payment": LOYALTY_MOP, "amount": amount, "reference_no": reference_no}


def gateway_payment_row(amount, mode_of_payment=GATEWAY_MOP, reference_no="pi_stripe_flow_1"):
	return {"mode_of_payment": mode_of_payment, "amount": amount, "reference_no": reference_no}


def coupon_instrument_row(customer=CUSTOMER, coupon_name="FLOW10", serial_number="FLOW10-SN-1", discount_amount="100"):
	return {
		"item_code": ITEM,
		"coupon_name": coupon_name,
		"serial_number": serial_number,
		"discount_amount": discount_amount,
		"customer": customer,
	}


def apply_order_level_coupon(sales_order, coupon_name, per_unit_discount):
	"""A real order-level coupon effect on an already-submitted SO: per-item discount that lowers net +
	a genuine custom_ivend_coupons instrument row. Same seam the ecommerce place_order flow persists."""
	total_discount = 0.0
	for item in sales_order.items:
		item.discount_amount = per_unit_discount
		item.rate = flt(item.rate) - per_unit_discount
		item.amount = item.rate * flt(item.qty)
		total_discount += per_unit_discount * flt(item.qty)
	sales_order.flags.ignore_validate_update_after_submit = True
	sales_order.run_method("calculate_taxes_and_totals")
	sales_order.append(
		"custom_ivend_coupons",
		{"coupon_name": coupon_name, "discount_amount": total_discount, "customer": CUSTOMER},
	)
	sales_order.flags.ignore_permissions = True
	sales_order.save()
	sales_order.reload()
	return sales_order


def apply_gift_card_payment(sales_order, reference_no, amount):
	"""Attach a real gift-card tender row on an already-submitted SO."""
	sales_order.append("custom_payments", gift_card_payment_row(amount, reference_no))
	sales_order.flags.ignore_permissions = True
	sales_order.flags.ignore_validate_update_after_submit = True
	sales_order.save()
	sales_order.reload()
	return sales_order


def make_gift_card(balance, total=None):
	card = frappe.get_doc(
		{
			"doctype": "Gift Card",
			"serial_number": f"GC-{frappe.generate_hash(length=8)}",
			"item_code": ITEM,
			"balance": flt(balance),
			"total": flt(total) if total is not None else flt(balance),
		}
	)
	card.flags.ignore_permissions = True
	card.insert()
	return card


# --- Plain rate dicts (data structures for offline normalization tests, NOT test-doubles) ---


def rate_quote(shipper_id, slug, service_type, amount, currency, service_name=None):
	"""A carrier rate quote in the shape ShippingClient.rate_shop returns — a plain dict fixture used to
	unit-test normalize_rates/apply_rate offline. This is test data, not a substituted call."""
	return {
		"shipper_account_id": shipper_id,
		"slug": slug,
		"carrier": slug,
		"service_type": service_type,
		"service_name": service_name or service_type,
		"amount": amount,
		"currency": currency,
		"transit_time": 3,
		"delivery_date": None,
	}


# --- Test base: tracked-doc cleanup (no commit-override, no test-double) ----------------


class TrackedDocsMixin:
	"""Track every doc a test creates and cancel + delete it in tearDown (children before parents).

	The committing integration flow leaks past FrappeTestCase rollback; india_compliance/lms handle this
	by explicit teardown cleanup, NOT by patching commit. `track(doctype, name)` in creation order; the
	mixin reverses the list so dependents are removed first. Cancelling a guard-preset submitted Shipment
	fires its real `on_cancel`; since `shipment_id` was preset, on_cancel calls `ShippingClient().cancel_label`
	— to stay network-free in teardown we clear `shipment_id` before cancelling (no label was really bought).
	"""

	def setUp(self):
		super().setUp()
		self._tracked_docs = []

	def track(self, doctype, name):
		self._tracked_docs.append((doctype, name))
		return name

	def track_shipment(self, shipment):
		return self.track("Shipment", shipment.name if hasattr(shipment, "name") else shipment)

	def tearDown(self):
		# Multi-pass: a first pass may fail to delete a parent whose (cancelled-but-not-yet-deleted) child is
		# removed later in the same pass. Re-sweep the survivors until the set stops shrinking so nothing leaks.
		pending = list(reversed(self._tracked_docs))
		for _ in range(3):
			for doctype, name in pending:
				self._remove(doctype, name)
			survivors = [(dt, nm) for dt, nm in pending if frappe.db.exists(dt, nm)]
			if not survivors or len(survivors) == len(pending):
				pending = survivors
				break
			pending = survivors
		self._tracked_docs = []
		frappe.db.commit()
		super().tearDown()

	def _remove(self, doctype, name):
		if not frappe.db.exists(doctype, name):
			return
		try:
			doc = frappe.get_doc(doctype, name)
			if doctype == "Shipment" and doc.get("shipment_id"):
				# No real label was bought (guard-preset). Clear the id so on_cancel's cancel_label()
				# HTTP call is skipped — teardown stays network-free.
				doc.db_set("shipment_id", None, update_modified=False)
				doc.shipment_id = None
			if doc.meta.is_submittable and doc.docstatus == 1:
				doc.flags.ignore_permissions = True
				doc.flags.ignore_links = True
				doc.cancel()
			frappe.delete_doc(
				doctype, name, force=True, ignore_permissions=True, ignore_missing=True, delete_permanently=True
			)
			# Cancelling a submitted accounting/stock voucher writes reversing (is_cancelled) GL/SLE rows that
			# delete_permanently leaves behind. Purge this voucher's ledger rows so counts stay fully stable.
			for ledger in ("GL Entry", "Stock Ledger Entry"):
				for row in frappe.get_all(
					ledger, filters={"voucher_type": doctype, "voucher_no": name}, pluck="name"
				):
					frappe.delete_doc(ledger, row, force=True, ignore_permissions=True, ignore_missing=True)
		except Exception as error:
			# Teardown is best-effort; log so leakage is visible but one stuck doc never masks the test result.
			frappe.log_error(f"AfterShip test teardown could not remove {doctype} {name}: {error}", "AfterShip tests")


class AfterShipTestBase(TrackedDocsMixin, FrappeTestCase):
	"""Shared base: seeds fixtures once per class, tracks a stock receipt per test, and exposes tracked
	builders so every suite ships the same forward/return chain without copy-pasting `_tracked_*` helpers.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		seed_base_fixtures()

	def setUp(self):
		super().setUp()
		self.track("Stock Entry", receive_stock(200).name)

	# --- tracked builders ---------------------------------------------------------------------

	def tracked_sales_order(self, **kwargs):
		sales_order = make_sales_order(**kwargs)
		self.track("Sales Order", sales_order.name)
		return sales_order

	def tracked_multi_item_sales_order(self, lines, **kwargs):
		sales_order = make_multi_item_sales_order(lines, **kwargs)
		self.track("Sales Order", sales_order.name)
		return sales_order

	def tracked_ecommerce_sales_order(self, *args, **kwargs):
		sales_order = make_ecommerce_sales_order(*args, **kwargs)
		self.track("Sales Order", sales_order.name)
		return sales_order

	def tracked_forward_dn(self, sales_order):
		delivery_note = make_forward_delivery_note(sales_order)
		self.track("Delivery Note", delivery_note.name)
		return delivery_note

	def tracked_return_dn(self, forward, return_qty=None):
		return_note = make_return_delivery_note(forward, return_qty=return_qty)
		self.track("Delivery Note", return_note.name)
		return return_note

	def tracked_draft_shipment(self, delivery_note):
		shipment = build_shipment(delivery_note)
		self.track("Shipment", shipment.name)
		return shipment

	def submit_forward(self, sales_order=None, ecommerce_status=None, awb="TEST-AWB-0001", tracking_id="TEST-TRK-0001"):
		"""Full offline forward chain: SO -> DN -> guard-preset shipment -> submit. Returns (SO, Shipment)."""
		sales_order = sales_order or self.tracked_sales_order(ecommerce_status=ecommerce_status)
		delivery_note = self.tracked_forward_dn(sales_order)
		shipment = self.tracked_draft_shipment(delivery_note)
		preset_label(shipment, awb=awb, tracking_id=tracking_id)
		shipment.submit()
		return sales_order, frappe.get_doc("Shipment", shipment.name)

	def submit_return(self, forward_dn, return_qty=2, awb="TEST-RET-AWB-0001", tracking_id="TEST-RET-TRK-0001"):
		return_note = self.tracked_return_dn(forward_dn, return_qty=return_qty)
		shipment = self.tracked_draft_shipment(return_note)
		preset_return_label(shipment, awb=awb, tracking_id=tracking_id)
		shipment.submit()
		return return_note, frappe.get_doc("Shipment", shipment.name)
