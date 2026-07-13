# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.utils.data import cstr

from aftership_connector.api.client import TrackingClient


@frappe.whitelist()
def get_order_tracking(order_id):
	order = OrderTracking(order_id)
	order.check_permission()
	return order.build()


class OrderTracking:
	"""Customer-facing tracking view for a storefront Sales Order."""

	def __init__(self, order_id):
		self.order = frappe.get_doc("Sales Order", order_id)

	def check_permission(self):
		if self.order.owner == frappe.session.user:
			return
		if self.order.has_permission("read"):
			return
		raise frappe.PermissionError

	def build(self):
		shipment = self._latest_forward_shipment()
		if not shipment or not shipment.get("custom_aftership_tracking_id"):
			return {"has_tracking": False}
		return self._tracking_response(shipment)

	def _latest_forward_shipment(self):
		# Linkage mirrors the factory: SO -> its Delivery Notes -> the Shipment listing one of them
		# via the `shipment_delivery_note` child (same child the factory writes on create).
		delivery_notes = frappe.get_all(
			"Delivery Note Item",
			filters={"against_sales_order": self.order.name, "docstatus": ["!=", 2]},
			pluck="parent",
			distinct=True,
		)
		if not delivery_notes:
			return None
		shipment_names = frappe.get_all(
			"Shipment Delivery Note",
			filters={"delivery_note": ["in", delivery_notes], "parenttype": "Shipment"},
			pluck="parent",
		)
		if not shipment_names:
			return None
		shipments = frappe.get_all(
			"Shipment",
			filters={"name": ["in", shipment_names], "custom_is_return": 0, "docstatus": ["!=", 2]},
			fields=["awb_number", "custom_slug", "custom_aftership_tracking_id", "custom_tag"],
			order_by="creation desc",
			limit=1,
		)
		return shipments[0] if shipments else None

	def _tracking_response(self, shipment):
		base = {
			"has_tracking": True,
			"carrier": self._carrier_name(shipment),
			"awb": shipment.get("awb_number"),
			"status": self.order.custom_ecommerce_status,
			"tag": shipment.get("custom_tag"),
			"tracking_page_url": self._tracking_page_url(shipment),
		}
		return {**base, **self._fetch_checkpoints(shipment)}

	def _tracking_page_url(self, shipment):
		slug, awb = shipment.get("custom_slug"), shipment.get("awb_number")
		return f"https://track.aftership.com/{slug}/{awb}" if slug and awb else None

	def _fetch_checkpoints(self, shipment):
		try:
			tracking = TrackingClient().get_tracking(shipment.get("custom_aftership_tracking_id"))
			return {"checkpoints": (tracking or {}).get("checkpoints") or []}
		except Exception as error:
			return {"checkpoints": [], "error": self._clean_error(error)}

	def _clean_error(self, error):
		return cstr(error).splitlines()[0] if cstr(error) else "Tracking is temporarily unavailable."

	def _carrier_name(self, shipment):
		slug = shipment.get("custom_slug")
		return slug.replace("-", " ").title() if slug else None
