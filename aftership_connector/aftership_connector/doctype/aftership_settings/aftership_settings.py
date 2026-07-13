# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.integrations.utils import make_get_request
from frappe.model.document import Document

USER_AGENT = "ivend-aftership-connector/1.0"


class AfterShipSettings(Document):
	def validate(self):
		self.block_duplicate_delivery_option_titles()

	def block_duplicate_delivery_option_titles(self):
		# The title is the identifier persisted on Quotation/Sales Order, so it must be unique.
		titles = [option.title for option in self.delivery_options]
		for title in titles:
			if titles.count(title) > 1:
				frappe.throw(_("Delivery option title {0} is used more than once.").format(title))

	def get_active_delivery_options(self):
		return [option for option in self.delivery_options if option.enabled]

	def headers(self):
		return {
			"as-api-key": self.get_password("api_key"),
			"content-type": "application/json",
			"user-agent": USER_AGENT,
		}

	def shipping_base(self):
		if self.test_mode:
			return self.shipping_test_host
		return self.shipping_production_host

	def tracking_base(self):
		return f"{self.tracking_host}/{self.tracking_api_version}"

	@frappe.whitelist()
	def test_connection(self):
		url = f"{self.shipping_base()}/shipper-accounts"
		try:
			response = make_get_request(url, headers=self.headers())
		except Exception as error:
			frappe.throw(f"AfterShip connection failed: {error}")
		accounts = response.get("data", {}).get("shipper_accounts", [])
		return [
			{
				"id": account.get("id"),
				"slug": account.get("slug"),
				"description": account.get("description"),
			}
			for account in accounts
		]
