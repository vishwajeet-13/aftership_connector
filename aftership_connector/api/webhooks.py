# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import base64
import hashlib
import hmac

import frappe
from frappe import _

from aftership_connector.shipment import apply_tracking_update

SIGNATURE_HEADER = "aftership-hmac-sha256"


@frappe.whitelist(allow_guest=True)
def receive_tracking_webhook():
	"""AfterShip tracking webhook. Registered URL:
	/api/method/aftership_connector.api.webhooks.receive_tracking_webhook
	"""
	raw_body = frappe.request.get_data()
	signature = frappe.get_request_header(SIGNATURE_HEADER)
	return process_tracking_webhook(raw_body, signature)


def process_tracking_webhook(raw_bytes, signature_header):
	"""Pure helper (raw bytes + signature in, response dict out) so it is directly testable."""
	if not verify_signature(raw_bytes, signature_header):
		log_receipt(raw_bytes, signature_valid=False, error="Invalid or missing signature")
		frappe.throw(_("Invalid AfterShip webhook signature."), frappe.PermissionError)
	return dispatch_valid_webhook(raw_bytes)


def verify_signature(raw_bytes, signature_header):
	secret = frappe.get_cached_doc("AfterShip Settings").get_password("webhook_secret")
	if not secret or not signature_header:
		return False
	expected = base64.b64encode(hmac.new(secret.encode(), raw_bytes, hashlib.sha256).digest()).decode()
	return hmac.compare_digest(expected, signature_header)


def dispatch_valid_webhook(raw_bytes):
	"""Signature already trusted here. Never raise: a valid request always returns 200 so AfterShip stops retrying."""
	message = frappe.parse_json(_decode(raw_bytes)).get("msg") or {}
	shipment_name = find_shipment(message)
	if not shipment_name:
		log_receipt(raw_bytes, signature_valid=True, error="No matching shipment")
		return {"status": "ignored"}
	try:
		apply_to_shipment(shipment_name, message)
		log_receipt(raw_bytes, signature_valid=True, shipment=shipment_name)
		return {"status": "ok"}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "AfterShip webhook processing")
		log_receipt(raw_bytes, signature_valid=True, shipment=shipment_name, error=frappe.get_traceback())
		return {"status": "error"}


def find_shipment(message):
	tracking_id = message.get("id")
	tracking_number = message.get("tracking_number")
	for filters in _shipment_lookups(tracking_id, tracking_number):
		match = frappe.get_all(
			"Shipment",
			filters=filters,
			order_by="creation desc",
			limit=1,
			pluck="name",
		)
		if match:
			return match[0]
	return None


def _shipment_lookups(tracking_id, tracking_number):
	lookups = []
	if tracking_id:
		lookups.append({"custom_aftership_tracking_id": tracking_id, "docstatus": ["!=", 2]})
	if tracking_number:
		lookups.append({"awb_number": tracking_number, "docstatus": ["!=", 2]})
	return lookups


def apply_to_shipment(shipment_name, message):
	shipment = frappe.get_doc("Shipment", shipment_name)
	apply_tracking_update(
		shipment,
		message.get("tag"),
		subtag=message.get("subtag"),
		last_description=message.get("subtag_message"),
		checkpoint_time=latest_checkpoint_time(message),
	)


def latest_checkpoint_time(message):
	checkpoints = message.get("checkpoints") or []
	if not checkpoints:
		return None
	latest = checkpoints[-1]
	return latest.get("checkpoint_time") or latest.get("created_at")


def log_receipt(raw_bytes, signature_valid, shipment=None, error=None):
	message = _safe_message(raw_bytes)
	log = frappe.new_doc("AfterShip Webhook Log")
	log.event = _safe_event(raw_bytes)
	log.tracking_number = message.get("tracking_number")
	log.tag = message.get("tag")
	log.signature_valid = 1 if signature_valid else 0
	log.shipment = shipment
	log.error = error
	log.payload = _decode(raw_bytes)
	log.insert(ignore_permissions=True)


def _safe_message(raw_bytes):
	try:
		return frappe.parse_json(_decode(raw_bytes)).get("msg") or {}
	except Exception:
		return {}


def _safe_event(raw_bytes):
	try:
		return frappe.parse_json(_decode(raw_bytes)).get("event")
	except Exception:
		return None


def _decode(raw_bytes):
	if isinstance(raw_bytes, bytes):
		return raw_bytes.decode(errors="replace")
	return raw_bytes
