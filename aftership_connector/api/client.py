# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.integrations.utils import make_get_request, make_post_request
from frappe.utils import get_request_session
from frappe.utils.data import cstr, flt


class AfterShipClient:
	"""Base AfterShip HTTP client: headers, request wrappers, and meta-error surfacing."""

	def __init__(self):
		self.settings = frappe.get_cached_doc("AfterShip Settings")

	def _headers(self):
		return self.settings.headers()

	def _get(self, base, path):
		payload = self._request("GET", f"{base}{path}")
		self._raise_for_meta(payload)
		return payload.get("data", {})

	def _post(self, base, path, body, timeout=None):
		payload = self._request("POST", f"{base}{path}", body, timeout=timeout)
		self._raise_for_meta(payload)
		return payload.get("data", {})

	def _request(self, method, url, body=None, timeout=None):
		try:
			if timeout:
				return self._request_with_timeout(method, url, body, timeout)
			if method == "GET":
				return make_get_request(url, headers=self._headers())
			return make_post_request(url, headers=self._headers(), json=body)
		except Exception as error:
			return self._parse_error_response(error)

	def _request_with_timeout(self, method, url, body, timeout):
		# frappe's make_*_request cannot cap latency; checkout rate calls must not hang the page.
		response = get_request_session().request(
			method, url, headers=self._headers(), json=body, timeout=timeout
		)
		response.raise_for_status()
		return response.json()

	def _parse_error_response(self, error):
		response = getattr(error, "response", None)
		if response is None:
			frappe.throw(f"AfterShip request failed: {cstr(error)}")
		return frappe.parse_json(response.text)

	def _raise_for_meta(self, payload):
		meta = payload.get("meta", {})
		if flt(meta.get("code")) >= 300:
			frappe.throw(self._meta_message(meta))

	def _meta_message(self, meta):
		errors = meta.get("errors") or []
		detail = (
			", ".join(cstr(item.get("message")) for item in errors) if errors else cstr(meta.get("message"))
		)
		return f"AfterShip error {meta.get('code')}: {detail}"

	def clean_address(self, address):
		# AfterShip rejects empty-string fields (gotcha #3); send only populated keys.
		cleaned = {key: value for key, value in address.items() if value not in ("", None)}
		if cleaned.get("country"):
			cleaned["country"] = self._alpha_3_country(cleaned["country"])
		return cleaned

	def _alpha_3_country(self, country):
		code = cstr(country).strip().upper()
		if len(code) != 3:
			frappe.throw(f"AfterShip needs an ISO alpha-3 country code (e.g. USA), got '{country}'.")
		return code


class ShippingClient(AfterShipClient):
	"""AfterShip Shipping (Postmen): shipper accounts, rates, labels."""

	def _base(self):
		return self.settings.shipping_base()

	def list_shipper_accounts(self):
		data = self._get(self._base(), "/shipper-accounts")
		return data.get("shipper_accounts", [])

	def get_rates(self, shipment, shipper_account_id):
		return self.rate_shop(shipment, [shipper_account_id])

	def rate_shop(self, shipment, shipper_account_ids, timeout=None):
		body = {
			"async": False,
			"is_document": False,
			"shipper_accounts": [{"id": shipper_account_id} for shipper_account_id in shipper_account_ids],
			"shipment": self._clean_shipment(shipment),
		}
		data = self._post(self._base(), "/rates", body, timeout=timeout)
		quotes = [self._rate_quote(rate) for rate in data.get("rates", []) if self._is_valid_quote(rate)]
		return quotes

	def _is_valid_quote(self, rate):
		# Sandbox carriers return placeholder rows (service_type/total_charge null + error_message) — drop them.
		return bool(rate.get("service_type") and rate.get("total_charge")) and not rate.get("error_message")

	def _rate_quote(self, rate):
		charge = rate.get("total_charge", {})
		account = rate.get("shipper_account", {})
		return {
			"shipper_account_id": account.get("id"),
			"slug": account.get("slug"),
			"carrier": account.get("slug"),
			"service_type": rate.get("service_type"),
			"service_name": rate.get("service_name"),
			"amount": flt(charge.get("amount")),
			"currency": charge.get("currency"),
			"transit_time": rate.get("transit_time"),
			"delivery_date": rate.get("delivery_date"),
		}

	def buy_label(self, shipment, service_type, shipper_account_id, references):
		body = {
			"async": False,
			"is_document": False,
			"paper_size": "default",
			"service_type": service_type,
			"billing": {"paid_by": "shipper"},
			"shipper_account": {"id": shipper_account_id},
			"references": references,
			"shipment": self._clean_shipment(shipment),
		}
		data = self._post(self._base(), "/labels", body)
		return self._label_result(data)

	def cancel_label(self, label_id):
		return self._post(self._base(), "/cancel-labels", {"label": {"id": label_id}})

	def _clean_shipment(self, shipment):
		shipment = dict(shipment)
		shipment["ship_from"] = self.clean_address(shipment["ship_from"])
		shipment["ship_to"] = self.clean_address(shipment["ship_to"])
		return shipment

	def _label_result(self, data):
		charge = data.get("rate", {}).get("total_charge", {})
		return {
			"awb": (data.get("tracking_numbers") or [None])[0],
			"label_url": data.get("files", {}).get("label", {}).get("url"),
			"label_id": data.get("id"),
			"cost_amount": flt(charge.get("amount")),
			"cost_currency": charge.get("currency"),
			"status": data.get("status"),
		}


class TrackingClient(AfterShipClient):
	"""AfterShip Tracking: create/read trackings. Response data is FLAT (gotcha #4)."""

	def _base(self):
		return self.settings.tracking_base()

	def create_tracking(self, tracking_number, slug, title, order_id):
		body = {"tracking_number": tracking_number, "slug": slug, "title": title, "order_id": order_id}
		payload = self._request("POST", f"{self._base()}/trackings", body)
		if self._meta_code(payload) == 4003:
			return self.get_existing_tracking(slug, tracking_number)
		self._raise_for_meta(payload)
		return self._tracking_result(payload.get("data", {}))

	def get_tracking(self, tracking_id):
		payload = self._request("GET", f"{self._base()}/trackings/{tracking_id}")
		if self._meta_code(payload) == 4004:
			return None
		self._raise_for_meta(payload)
		return self._tracking_result(payload.get("data", {}))

	def get_existing_tracking(self, slug, tracking_number):
		data = self._get(self._base(), f"/trackings/{slug}/{tracking_number}")
		return self._tracking_result(data)

	def _tracking_result(self, data):
		return {
			"id": data.get("id"),
			"tag": data.get("tag"),
			"subtag": data.get("subtag"),
			"subtag_message": data.get("subtag_message"),
			"checkpoint_time": self._latest_checkpoint_time(data),
			"checkpoints": self._normalized_checkpoints(data),
		}

	def _latest_checkpoint_time(self, data):
		checkpoints = data.get("checkpoints") or []
		return checkpoints[-1].get("checkpoint_time") if checkpoints else None

	def _normalized_checkpoints(self, data):
		checkpoints = data.get("checkpoints") or []
		normalized = [self._normalized_checkpoint(checkpoint) for checkpoint in checkpoints]
		return list(reversed(normalized))

	def _normalized_checkpoint(self, checkpoint):
		return {
			"time": checkpoint.get("checkpoint_time") or checkpoint.get("created_at"),
			"message": checkpoint.get("message"),
			"location": self._checkpoint_location(checkpoint),
			"tag": checkpoint.get("tag"),
		}

	def _checkpoint_location(self, checkpoint):
		parts = [checkpoint.get("city"), checkpoint.get("state"), checkpoint.get("country_name")]
		populated = [cstr(part) for part in parts if part]
		return ", ".join(populated) or checkpoint.get("location")

	def _meta_code(self, payload):
		return int(flt(payload.get("meta", {}).get("code")))
