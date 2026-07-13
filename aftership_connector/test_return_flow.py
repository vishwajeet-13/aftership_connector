# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Keyless, network-free, double-free E2E RETURN-FLOW tests (test_plan S06 / S07 / S12).

Proves the assembled chain: a REAL ecommerce order (Sales Order + Sales Invoice + Payment Entry +
coupon/gift-card instruments) -> REAL return Delivery Note -> the ivendnext_ecommerce
`on_return_delivery_note_submit` hook (credit note + gateway refund + gift-card/coupon restore) -> REAL
AfterShip return Shipment (create_aftership_shipment + guard-preset submit).

CRITICAL INVARIANT: the AfterShip return leg attaches label + tracking and sets `custom_return_status`
ONLY. It must NEVER create a credit note / Payment Entry, and must NEVER double-refund. The money path is
owned by the ecommerce return-DN hook, exactly once.

No test-doubles are used anywhere. The outbound AfterShip boundary is neutralised by the guard-preset technique
(pre-set awb/tracking so before_submit skips buy_label/create_tracking). The ecommerce full-return status
recompute (normally enqueued after-commit) is driven by calling the REAL
`ivendnext_ecommerce.utils.update_sales_order_ecommerce_status` directly (helpers.recompute_ecommerce_status)
— real code, not a substituted enqueue.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_return_flow
"""

import frappe
from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
from frappe.utils.data import flt, nowdate

from aftership_connector import test_helpers as helpers

GATEWAY_MOP = helpers.GATEWAY_ALT_MOP  # "Cash": any non-Gift-Certificate MOP stands in for a gateway payment.


# --- Side-effect probes ---------------------------------------------------------------------------


def credit_notes_for(sales_order):
	invoice_names = frappe.get_all(
		"Sales Invoice Item",
		filters={"sales_order": sales_order.name, "docstatus": 1},
		pluck="parent",
		distinct=True,
	)
	if not invoice_names:
		return []
	return frappe.get_all(
		"Sales Invoice",
		filters={"return_against": ["in", list(set(invoice_names))], "is_return": 1, "docstatus": 1},
		pluck="name",
		order_by="name",
	)


def refund_payment_entries_for(sales_order):
	"""Gateway refund Payment Entries tied to THIS order's credit notes only (scoped by credit-note name so
	leaked/committed refunds from other orders on the shared test customer cannot contaminate the assertion)."""
	credit_notes = credit_notes_for(sales_order)
	if not credit_notes:
		return []
	remarks = [f"Refund for credit note {name}" for name in credit_notes]
	return frappe.get_all(
		"Payment Entry",
		filters={"remarks": ["in", remarks], "payment_type": "Pay", "docstatus": 1},
		fields=["name", "paid_amount", "remarks"],
		order_by="name",
	)


class ReturnFlowTest(helpers.AfterShipTestBase):
	# --- Real ecommerce order builders --------------------------------------

	def make_sales_invoice_for(self, sales_order):
		invoice = make_sales_invoice(sales_order.name)
		invoice.update_stock = 0
		invoice.insert(ignore_permissions=True)
		invoice.submit()
		self.track("Sales Invoice", invoice.name)
		return invoice

	def make_gateway_payment(self, sales_invoice):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"company": sales_invoice.company,
				"mode_of_payment": GATEWAY_MOP,
				"party_type": "Customer",
				"party": sales_invoice.customer,
				"paid_amount": flt(sales_invoice.grand_total),
				"received_amount": flt(sales_invoice.grand_total),
				"reference_no": f"gw_{frappe.generate_hash(length=8)}",
				"reference_date": nowdate(),
				"paid_to": frappe.db.get_value(
					"Mode of Payment Account",
					{"parent": GATEWAY_MOP, "company": sales_invoice.company},
					"default_account",
				),
			}
		)
		payment.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": sales_invoice.name,
				"allocated_amount": flt(sales_invoice.grand_total),
			},
		)
		payment.flags.ignore_permissions = True
		payment.insert()
		payment.submit()
		self.track("Payment Entry", payment.name)
		return payment

	def make_order_with_instruments(self, quantity, rate, ecommerce_status, coupon=None, gift_card=None, gift_card_amount=0):
		"""Real ecommerce Sales Order with coupon / gift-card instruments applied BEFORE submit."""
		from frappe.utils.data import today

		sales_order = frappe.new_doc("Sales Order")
		sales_order.company = helpers.COMPANY
		sales_order.customer = helpers.CUSTOMER
		sales_order.transaction_date = today()
		sales_order.delivery_date = today()
		sales_order.currency = "INR"
		sales_order.custom_ecommerce_status = ecommerce_status
		sales_order.append(
			"items",
			{
				"item_code": helpers.ITEM,
				"qty": quantity,
				"rate": rate,
				"warehouse": helpers.WAREHOUSE,
				"delivery_date": today(),
			},
		)
		coupon_serial = None
		if coupon:
			coupon_serial = f"CPN-{frappe.generate_hash(length=8)}"
			sales_order.append(
				"custom_ivend_coupons",
				{
					"coupon_name": coupon_serial,
					"serial_number": coupon_serial,
					"discount_amount": flt(coupon),
					"customer": helpers.CUSTOMER,
				},
			)
		if gift_card and gift_card_amount:
			sales_order.append(
				"custom_payments",
				{"mode_of_payment": helpers.GIFT_CARD_MOP, "amount": flt(gift_card_amount), "reference_no": gift_card.name},
			)
		sales_order.insert(ignore_permissions=True)
		sales_order.submit()
		self.track("Sales Order", sales_order.name)

		if coupon_serial:
			ledger = frappe.get_doc(
				{
					"doctype": "Coupon Ledger",
					"serial_number": coupon_serial,
					"coupon_redemption_transaction": sales_order.name,
					"customer": helpers.CUSTOMER,
				}
			)
			ledger.flags.ignore_permissions = True
			ledger.insert(ignore_links=True)
			self.track("Coupon Ledger", ledger.name)
		if gift_card and gift_card_amount:
			frappe.db.set_value(
				"Gift Card", gift_card.name, "balance", flt(gift_card.balance) - flt(gift_card_amount)
			)

		return sales_order, coupon_serial

	def make_full_return_dn(self, forward_delivery_note):
		"""Full-qty return DN so the hook treats it as a full return, then drive the real status recompute."""
		return_note = make_sales_return(forward_delivery_note.name)
		return_note.company_address = helpers.COMPANY_ADDRESS
		return_note.shipping_address_name = helpers.SHIPPING_ADDRESS
		return_note.insert()
		return_note.submit()  # fires on_return_delivery_note_submit (synchronous accounting)
		self.track("Delivery Note", return_note.name)
		# The hook created a credit note (return SI) + a gateway refund PE — track them so teardown can
		# cancel/delete them BEFORE the SO/forward-SI (tracked-list is reversed; these were created last).
		for sales_order_name in {row.against_sales_order for row in return_note.items if row.against_sales_order}:
			self._track_hook_side_effects(sales_order_name)
			# Drive the ecommerce status recompute the way the after-commit job would, without a test-double.
			helpers.recompute_ecommerce_status(sales_order_name)
		return return_note

	def _track_hook_side_effects(self, sales_order_name):
		"""Register the ecommerce return hook's credit notes + refund PEs for reverse-order teardown.

		Teardown removes tracked docs in REVERSE creation order, so the refund PE (which references the credit
		note) must be tracked AFTER the credit note to be cancelled first."""
		sales_order = frappe.get_doc("Sales Order", sales_order_name)
		for credit_note in credit_notes_for(sales_order):
			self.track("Sales Invoice", credit_note)
		for refund in refund_payment_entries_for(sales_order):
			self.track("Payment Entry", refund.name)

	# --- S06: coupon + gateway order -> FULL return --------------------------

	def test_s06_coupon_gateway_full_return_single_refund_path(self):
		sales_order, coupon_serial = self.make_order_with_instruments(
			quantity=4, rate=250, ecommerce_status="Order Received", coupon=100.0
		)
		invoice = self.make_sales_invoice_for(sales_order)
		self.make_gateway_payment(invoice)
		forward = self.tracked_forward_dn(sales_order)

		# Forward AfterShip shipment (guard-preset).
		helpers.submit_preset_forward(forward, awb="TEST-AWB-S06-FWD", tracking_id="TEST-TRK-S06-FWD")
		self.track("Shipment", frappe.get_all(
			"Shipment Delivery Note", {"delivery_note": forward.name, "parenttype": "Shipment"}, pluck="parent"
		)[0])

		# FULL return DN -> the ecommerce hook fires the money path (+ real status recompute).
		self.make_full_return_dn(forward)

		credit_notes = credit_notes_for(sales_order)
		self.assertEqual(len(credit_notes), 1, "hook must create exactly one credit note")
		gateway_refunds = [
			r for r in refund_payment_entries_for(sales_order) if "credit note" in (r.remarks or "").lower()
		]
		self.assertEqual(len(gateway_refunds), 1, "hook must create exactly one gateway refund Payment Entry")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Returned"
		)
		self.assertFalse(
			frappe.db.get_value("Coupon Ledger", {"serial_number": coupon_serial}, "coupon_redemption_transaction")
		)

		# --- AfterShip RETURN shipment: must touch ONLY custom_return_status. ---
		credit_notes_before = credit_notes_for(sales_order)
		refunds_before = refund_payment_entries_for(sales_order)
		ecommerce_status_before = frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status")

		return_dn = frappe.get_all(
			"Delivery Note", filters={"return_against": forward.name, "docstatus": 1}, pluck="name"
		)[0]
		return_shipment = helpers.submit_preset_return(
			frappe.get_doc("Delivery Note", return_dn), awb="TEST-AWB-S06-RET", tracking_id="TEST-TRK-S06-RET"
		)
		self.track("Shipment", return_shipment.name)
		self.assertEqual(return_shipment.custom_is_return, 1)

		self.assertEqual(frappe.db.get_value("Shipment", return_shipment.name, "awb_number"), "TEST-AWB-S06-RET")
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Scheduled"
		)
		self.assertEqual(ecommerce_status_before, "Returned")
		# INVARIANT: shipment created NO extra credit note and NO extra refund PE (no double refund).
		self.assertEqual(credit_notes_for(sales_order), credit_notes_before)
		self.assertEqual(refund_payment_entries_for(sales_order), refunds_before)

	# --- S07: COD order -> PARTIAL return (1 of N) ---------------------------

	def test_s07_cod_partial_return_no_reversal(self):
		sales_order = self.tracked_sales_order(quantity=5, rate=250, ecommerce_status="Order Received")
		frappe.db.set_value("Sales Order", sales_order.name, "custom_ecommerce_payment_mode", "COD")
		self.make_sales_invoice_for(sales_order)  # COD: invoice exists, no gateway Payment Entry.
		forward = self.tracked_forward_dn(sales_order)

		helpers.submit_preset_forward(forward, awb="TEST-AWB-S07-FWD", tracking_id="TEST-TRK-S07-FWD")
		self.track("Shipment", frappe.get_all(
			"Shipment Delivery Note", {"delivery_note": forward.name, "parenttype": "Shipment"}, pluck="parent"
		)[0])

		# PARTIAL return: only 1 of 5 units. (No status recompute driven here: a partial return must not
		# flip the order to Returned, and our AfterShip leg never writes custom_ecommerce_status — so we
		# assert the negative directly without invoking the ecommerce global recompute.)
		return_note = self.tracked_return_dn(forward, return_qty=1)

		# Full-return reversal must NOT have fired.
		self.assertEqual(credit_notes_for(sales_order), [], "partial return must NOT create a credit note")
		self.assertEqual(refund_payment_entries_for(sales_order), [], "partial return must NOT create a refund PE")
		self.assertNotEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Returned"
		)

		# AfterShip return shipment on the partial return DN.
		return_shipment = helpers.submit_preset_return(
			return_note, awb="TEST-AWB-S07-RET", tracking_id="TEST-TRK-S07-RET"
		)
		self.track("Shipment", return_shipment.name)
		self.assertEqual(return_shipment.custom_is_return, 1)
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Scheduled"
		)
		# INVARIANT: shipment created no accounting and never flipped the order to Returned.
		self.assertNotEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Returned"
		)
		self.assertEqual(credit_notes_for(sales_order), [])
		self.assertEqual(refund_payment_entries_for(sales_order), [])

	# --- S12: gift-card-paid order -> FULL return ----------------------------

	def test_s12_gift_card_full_return_balance_restored_once(self):
		order_total = 4 * 250
		gift_card = helpers.make_gift_card(balance=1500, total=1500)
		self.track("Gift Card", gift_card.name)
		balance_before_order = flt(frappe.db.get_value("Gift Card", gift_card.name, "balance"))

		sales_order, _ = self.make_order_with_instruments(
			quantity=4, rate=250, ecommerce_status="Order Received", gift_card=gift_card, gift_card_amount=order_total
		)
		balance_after_redeem = flt(frappe.db.get_value("Gift Card", gift_card.name, "balance"))
		self.assertEqual(balance_after_redeem, balance_before_order - order_total)

		self.make_sales_invoice_for(sales_order)  # gift-card order: no gateway Payment Entry.
		forward = self.tracked_forward_dn(sales_order)

		helpers.submit_preset_forward(forward, awb="TEST-AWB-S12-FWD", tracking_id="TEST-TRK-S12-FWD")
		self.track("Shipment", frappe.get_all(
			"Shipment Delivery Note", {"delivery_note": forward.name, "parenttype": "Shipment"}, pluck="parent"
		)[0])

		# FULL return -> hook restores gift-card balance exactly once (+ real status recompute).
		self.make_full_return_dn(forward)

		balance_after_return = flt(frappe.db.get_value("Gift Card", gift_card.name, "balance"))
		self.assertEqual(
			balance_after_return,
			balance_before_order,
			f"gift card must be restored once to {balance_before_order}, got {balance_after_return}",
		)
		self.assertEqual(balance_after_return - balance_after_redeem, order_total)
		self.assertEqual(len(credit_notes_for(sales_order)), 1)
		self.assertEqual(refund_payment_entries_for(sales_order), [])
		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_ecommerce_status"), "Returned"
		)

		# --- AfterShip return shipment must NOT double-credit the gift card. ---
		balance_before_shipment = flt(frappe.db.get_value("Gift Card", gift_card.name, "balance"))
		return_dn = frappe.get_all(
			"Delivery Note", filters={"return_against": forward.name, "docstatus": 1}, pluck="name"
		)[0]
		return_shipment = helpers.submit_preset_return(
			frappe.get_doc("Delivery Note", return_dn), awb="TEST-AWB-S12-RET", tracking_id="TEST-TRK-S12-RET"
		)
		self.track("Shipment", return_shipment.name)

		self.assertEqual(
			frappe.db.get_value("Sales Order", sales_order.name, "custom_return_status"), "Scheduled"
		)
		# INVARIANT: gift-card balance unchanged by the shipment (no second credit).
		self.assertEqual(
			flt(frappe.db.get_value("Gift Card", gift_card.name, "balance")),
			balance_before_shipment,
			"AfterShip shipment must not touch the gift-card balance",
		)
