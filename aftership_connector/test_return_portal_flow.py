# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

"""Portal return-flow E2E: request -> approve -> label bought -> label email -> carrier progression,
all surfaced through ivendnext_ecommerce.api.return.get_return_status.

Keyless, network-free: the label buy uses the GUARD-PRESET technique (see test_helpers), the carrier
progression drives the same persisted custom_tag the webhook writes (webhook ingestion itself is covered
by api/test_webhooks.py). The ONLY substituted call is frappe.sendmail — the true outbound email boundary.

Run: bench --site ivendnext-test.localhost run-tests --module aftership_connector.test_return_portal_flow
"""

import importlib
from unittest.mock import patch

import frappe

from aftership_connector import test_helpers as helpers
from aftership_connector.test_return_flow import credit_notes_for, refund_payment_entries_for

# "return" is a keyword, so the module cannot be imported with from-import syntax.
return_api = importlib.import_module("ivendnext_ecommerce.api.return")

OTHER_USER = "return-flow-other@example.com"

ENTRY_KEYS = {
	"return_id",
	"status",
	"refunded",
	"requested_on",
	"items",
	"label_url",
	"tracking_url",
	"awb_number",
}


def restore_lifestyle_return_settings(values):
	# Cleanups run after the tracked-docs teardown commit, so the restore must commit itself too.
	for field, value in values.items():
		frappe.db.set_single_value("Lifestyle Settings", field, value)
	frappe.db.commit()


def ensure_other_user():
	if frappe.db.exists("User", OTHER_USER):
		return
	user = frappe.new_doc("User")
	user.email = OTHER_USER
	user.first_name = "Return Flow Other"
	user.send_welcome_email = 0
	user.flags.no_welcome_mail = True
	user.insert(ignore_permissions=True)


class ReturnPortalFlowTest(helpers.AfterShipTestBase):
	def setUp(self):
		super().setUp()
		snapshot = {
			field: frappe.db.get_single_value("Lifestyle Settings", field)
			for field in ("allow_return", "return_period")
		}
		self.addCleanup(restore_lifestyle_return_settings, snapshot)
		frappe.db.set_single_value("Lifestyle Settings", "allow_return", 1)
		frappe.db.set_single_value("Lifestyle Settings", "return_period", 30)

	# --- builders --------------------------------------------------------------

	def make_sales_invoice_for(self, sales_order):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		invoice = make_sales_invoice(sales_order.name)
		invoice.update_stock = 0
		invoice.insert(ignore_permissions=True)
		invoice.submit()
		self.track("Sales Invoice", invoice.name)
		return invoice

	def track_money_side_effects(self, sales_order):
		"""Track the hook's credit notes + refund PEs AFTER creation so reverse-order teardown cancels
		the dependents first (same discipline as test_return_flow)."""
		for credit_note in credit_notes_for(sales_order):
			self.track("Sales Invoice", credit_note)
		for refund in refund_payment_entries_for(sales_order):
			self.track("Payment Entry", refund.name)

	def submit_forward_chain(self, sales_order):
		forward = self.tracked_forward_dn(sales_order)
		helpers.submit_preset_forward(
			forward,
			awb=f"TEST-AWB-PRT-FWD-{frappe.generate_hash(length=6)}",
			tracking_id=f"TEST-TRK-PRT-FWD-{frappe.generate_hash(length=6)}",
		)
		self.track(
			"Shipment",
			frappe.get_all(
				"Shipment Delivery Note",
				{"delivery_note": forward.name, "parenttype": "Shipment"},
				pluck="parent",
			)[0],
		)
		return forward

	def status_entry(self, sales_order):
		entries = return_api.get_return_status(sales_order.name)
		self.assertEqual(len(entries), 1)
		return entries[0]

	def request_portal_return(self, sales_order, items):
		# frappe.copy_doc KEEPS docstatus under flags.in_test (frappe/__init__.py:1845), which would insert
		# the return DN already-submitted and skip the real "Requested" stage; run the request exactly as
		# production does (docstatus cleared -> draft).
		frappe.local.flags.in_test = False
		try:
			return return_api.return_items(sales_order.name, items)
		finally:
			frappe.local.flags.in_test = True

	# --- the E2E journey ---------------------------------------------------------

	def test_portal_return_journey_end_to_end(self):
		sales_order = self.tracked_sales_order(quantity=5, rate=250, ecommerce_status="Order Received")
		frappe.db.set_value("Sales Order", sales_order.name, "contact_email", "shopper@example.com")
		self.make_sales_invoice_for(sales_order)

		with patch.object(frappe, "sendmail") as sendmail:
			self.submit_forward_chain(sales_order)
		sendmail.assert_not_called()  # forward legs must never mail return labels

		self.assertEqual(return_api.get_return_status(sales_order.name), [])

		# 1. Customer requests the return from the portal -> draft return DN.
		return_dn_name = self.request_portal_return(
			sales_order, [{"item_code": helpers.ITEM, "reason": "Too small", "comment": "portal e2e"}]
		)
		self.track("Delivery Note", return_dn_name)

		entry = self.status_entry(sales_order)
		self.assertEqual(set(entry), ENTRY_KEYS)
		self.assertEqual(entry["return_id"], return_dn_name)
		self.assertEqual(entry["status"], "Requested")
		self.assertFalse(entry["refunded"])
		self.assertEqual(entry["items"], [{"item_code": helpers.ITEM, "qty": 5.0, "reason": "Too small"}])
		self.assertIsNone(entry["label_url"])

		# 2. Admin approves = submits the return DN; the full-return money path fires exactly here.
		return_dn = frappe.get_doc("Delivery Note", return_dn_name)
		return_dn.submit()
		self.track_money_side_effects(sales_order)
		helpers.recompute_ecommerce_status(sales_order.name)

		entry = self.status_entry(sales_order)
		self.assertEqual(entry["status"], "Approved")
		self.assertTrue(entry["refunded"])  # credit note issued at approval, before the parcel moves
		self.assertIsNone(entry["label_url"])

		# 3. Admin buys the return label (guard-preset, offline) -> shopper gets the label email.
		with patch.object(frappe, "sendmail") as sendmail:
			return_shipment = helpers.submit_preset_return(
				return_dn, awb="TEST-AWB-PRT-RET", tracking_id="TEST-TRK-PRT-RET"
			)
		self.track("Shipment", return_shipment.name)

		sendmail.assert_called_once()
		mail_kwargs = sendmail.call_args.kwargs
		self.assertEqual(mail_kwargs["recipients"], ["shopper@example.com"])
		self.assertIn(return_shipment.custom_label_url, mail_kwargs["message"])
		self.assertIn(return_shipment.tracking_url, mail_kwargs["message"])

		entry = self.status_entry(sales_order)
		self.assertEqual(entry["status"], "Label Ready")
		self.assertEqual(entry["awb_number"], "TEST-AWB-PRT-RET")
		self.assertEqual(entry["label_url"], return_shipment.custom_label_url)
		self.assertEqual(entry["tracking_url"], return_shipment.tracking_url)

		# 4. Carrier progression: the webhook persists custom_tag; the portal ladder follows it.
		frappe.db.set_value("Shipment", return_shipment.name, "custom_tag", "InTransit")
		self.assertEqual(self.status_entry(sales_order)["status"], "In Transit")

		frappe.db.set_value("Shipment", return_shipment.name, "custom_tag", "Delivered")
		self.assertEqual(self.status_entry(sales_order)["status"], "Received")

	# --- guards --------------------------------------------------------------------

	def test_return_status_is_owner_scoped(self):
		ensure_other_user()
		sales_order = self.tracked_sales_order(ecommerce_status="Order Received")
		frappe.set_user(OTHER_USER)
		try:
			with self.assertRaisesRegex(frappe.ValidationError, "not allowed"):
				return_api.get_return_status(sales_order.name)
		finally:
			frappe.set_user("Administrator")

	def test_label_email_falls_back_to_pickup_address_email(self):
		# Order without a contact_email: the shopper sits on the PICKUP side of the return leg, so the
		# pickup address email is the fallback recipient.
		sales_order = self.tracked_sales_order(quantity=5, rate=250)
		frappe.db.set_value("Sales Order", sales_order.name, "contact_email", None)
		forward = self.submit_forward_chain(sales_order)
		return_note = self.tracked_return_dn(forward, return_qty=1)

		with patch.object(frappe, "sendmail") as sendmail:
			return_shipment = helpers.submit_preset_return(
				return_note, awb="TEST-AWB-PRT-FBK", tracking_id="TEST-TRK-PRT-FBK"
			)
		self.track("Shipment", return_shipment.name)

		sendmail.assert_called_once()
		pickup_address_email = frappe.db.get_value("Address", return_shipment.pickup_address_name, "email_id")
		self.assertTrue(pickup_address_email)
		self.assertEqual(sendmail.call_args.kwargs["recipients"], [pickup_address_email])

	def test_email_failure_never_blocks_the_label_submit(self):
		sales_order = self.tracked_sales_order(quantity=5, rate=250)
		forward = self.submit_forward_chain(sales_order)
		return_note = self.tracked_return_dn(forward, return_qty=1)

		with patch.object(frappe, "sendmail", side_effect=ConnectionError("smtp down")):
			return_shipment = helpers.submit_preset_return(
				return_note, awb="TEST-AWB-PRT-ERR", tracking_id="TEST-TRK-PRT-ERR"
			)
		self.track("Shipment", return_shipment.name)

		self.assertEqual(frappe.db.get_value("Shipment", return_shipment.name, "docstatus"), 1)
