# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from erpnext.setup.utils import get_exchange_rate
from frappe import _
from frappe.utils.data import cstr, flt, now_datetime, today

from aftership_connector.api.client import ShippingClient, TrackingClient

DEFAULT_ITEM_WEIGHT = 0.5

FORWARD_STATUS_BY_TAG = {
	"Pending": "Preparing for Shipment",
	"InfoReceived": "Preparing for Shipment",
	"InTransit": "Shipped",
	"OutForDelivery": "Shipped",
	"AttemptFail": "Shipped",
	"AvailableForPickup": "Shipped",
	"Delivered": "Delivered",
}

RETURN_STATUS_BY_TAG = {
	"InTransit": "Return Collected",
	"OutForDelivery": "Return Collected",
	"Delivered": "Return Collected",
}

LEAVE_AND_LOG_TAGS = ("Exception", "Expired")

COUNTRY_ALPHA_3 = {
	"US": "USA",
	"USA": "USA",
	"UNITED STATES": "USA",
	"AU": "AUS",
	"AUS": "AUS",
	"AUSTRALIA": "AUS",
	"AE": "ARE",
	"ARE": "ARE",
	"UNITED ARAB EMIRATES": "ARE",
	"IN": "IND",
	"IND": "IND",
	"INDIA": "IND",
	"GB": "GBR",
	"GBR": "GBR",
	"UNITED KINGDOM": "GBR",
	"SA": "SAU",
	"SAU": "SAU",
	"SAUDI ARABIA": "SAU",
}


# --- Factory -----------------------------------------------------------------


@frappe.whitelist()
def create_aftership_shipment(delivery_note):
	source = frappe.get_doc("Delivery Note", delivery_note)
	sales_order = get_sales_order(source)
	block_store_pickup(sales_order)
	block_duplicate(source.name)
	shipment = build_draft(source, sales_order)
	shipment.insert()
	return shipment.name


def get_sales_order(delivery_note):
	for item in delivery_note.items:
		if item.against_sales_order:
			return item.against_sales_order
	frappe.throw(_("Delivery Note {0} has no linked Sales Order.").format(delivery_note.name))


def block_store_pickup(sales_order):
	if frappe.db.get_value("Sales Order", sales_order, "custom_is_store_pickup"):
		frappe.throw(_("Sales Order {0} is a store pickup; no shipment is required.").format(sales_order))


def block_duplicate(delivery_note):
	parents = frappe.get_all(
		"Shipment Delivery Note",
		filters={"delivery_note": delivery_note, "parenttype": "Shipment"},
		pluck="parent",
	)
	if not parents:
		return
	existing = frappe.get_all(
		"Shipment",
		filters={"name": ["in", parents], "docstatus": ["!=", 2]},
		limit=1,
		pluck="name",
	)
	if existing:
		frappe.throw(
			_("Shipment {0} already exists for Delivery Note {1}.").format(existing[0], delivery_note)
		)


def build_draft(source, sales_order):
	settings = frappe.get_single("AfterShip Settings")
	company_address = frappe.db.get_value("Delivery Note", source.name, "company_address")
	shipment = frappe.new_doc("Shipment")
	shipment.company = source.company
	set_parties(shipment, source, company_address)
	shipment.append(
		"shipment_delivery_note",
		{"delivery_note": source.name, "grand_total": source.base_grand_total},
	)
	shipment.value_of_goods = flt(source.base_grand_total)
	shipment.description_of_content = _("Goods for Sales Order {0}").format(sales_order)
	shipment.pickup_date = today()
	shipment.pickup_from = "09:00:00"
	shipment.pickup_to = "17:00:00"
	set_carrier_defaults(shipment, settings, sales_order)
	append_default_parcel(shipment, settings, source)
	return shipment


def set_parties(shipment, source, company_address):
	# Forward: pickup at Company, deliver to Customer. Return: swap the parties.
	if source.is_return:
		shipment.custom_is_return = 1
		shipment.pickup_from_type = "Customer"
		shipment.pickup_customer = source.customer
		shipment.pickup_address_name = source.shipping_address_name
		shipment.delivery_to_type = "Company"
		shipment.delivery_company = source.company
		shipment.delivery_address_name = company_address
	else:
		shipment.pickup_from_type = "Company"
		shipment.pickup_company = source.company
		shipment.pickup_address_name = company_address
		shipment.delivery_to_type = "Customer"
		shipment.delivery_customer = source.customer
		shipment.delivery_address_name = source.shipping_address_name


def set_carrier_defaults(shipment, settings, sales_order):
	shipment.service_provider = "AfterShip"
	if not shipment.custom_is_return and apply_customer_delivery_choice(shipment, sales_order):
		return
	shipment.custom_slug = settings.default_slug
	shipment.custom_shipper_account_id = settings.default_shipper_account_id
	shipment.custom_service_type = settings.default_service_type
	shipment.carrier = settings.default_slug


def apply_customer_delivery_choice(shipment, sales_order):
	# The customer paid for this service at checkout — pin it so auto-cheapest cannot override it.
	# Return legs always use the admin defaults (the customer's paid choice covers the forward leg only).
	choice = frappe.db.get_value(
		"Sales Order",
		sales_order,
		[
			"custom_delivery_option",
			"custom_shipping_slug",
			"custom_shipping_service_type",
			"custom_shipping_shipper_account_id",
		],
		as_dict=True,
	)
	if not (choice and choice.custom_shipping_service_type):
		return False
	shipment.custom_slug = choice.custom_shipping_slug
	shipment.custom_shipper_account_id = choice.custom_shipping_shipper_account_id
	shipment.custom_service_type = choice.custom_shipping_service_type
	shipment.carrier = choice.custom_shipping_slug
	shipment.carrier_service = choice.custom_delivery_option
	shipment.custom_rate_selected = 1
	return True


def append_default_parcel(shipment, settings, source):
	template_name = settings.get("default_parcel_template")
	if not template_name:
		return
	template = frappe.get_cached_doc("Shipment Parcel Template", template_name)
	shipment.append(
		"shipment_parcel",
		{
			"length": template.length,
			"width": template.width,
			"height": template.height,
			"weight": template.weight or suggested_weight(source),
			"count": 1,
		},
	)


def suggested_weight(delivery_note):
	# Auto-suggest sum(unit weight x qty) from the DN items; the user can override on the parcel row.
	total = 0.0
	for row in delivery_note.items:
		unit_weight = flt(row.weight_per_unit) or DEFAULT_ITEM_WEIGHT
		total += abs(flt(row.qty)) * unit_weight
	return flt(total)


# --- Payload helpers ---------------------------------------------------------


def shipment_payload(shipment):
	return {
		"parcels": build_parcels(shipment),
		"ship_from": build_address(shipment.pickup_address_name, pickup_contact_name(shipment)),
		"ship_to": build_address(shipment.delivery_address_name, delivery_contact_name(shipment)),
	}


def pickup_contact_name(shipment):
	return shipment.pickup_company or shipment.pickup_customer or shipment.pickup_supplier


def delivery_contact_name(shipment):
	return shipment.delivery_company or shipment.delivery_customer or shipment.delivery_supplier


def build_address(address_name, contact_name):
	if not address_name:
		frappe.throw(_("Shipment is missing a pickup or delivery address."))
	address = frappe.get_cached_doc("Address", address_name)
	return {
		"contact_name": contact_name,
		"company_name": address.address_title,
		"street1": address.address_line1,
		"city": address.city,
		"state": address.state,
		"postal_code": address.pincode,
		"country": alpha_3(address.country),
		"phone": address.phone,
		"email": address.email_id,
		"type": "business" if address.is_shipping_address else "residential",
	}


def build_parcels(shipment):
	origin_country = alpha_3(frappe.db.get_value("Address", shipment.pickup_address_name, "country"))
	items = delivery_note_items(shipment, origin_country)
	return [parcel_payload(row, items) for row in shipment.shipment_parcel]


def parcel_payload(row, items):
	# Postmen 4104s when the parcel weighs less than its contents; the box tare (from the parcel
	# template) is often below the item weight, so raise it to at least the content total.
	content_weight = sum(flt(item["weight"]["value"]) * flt(item["quantity"]) for item in items)
	return {
		"box_type": "custom",
		"weight": {"value": max(flt(row.weight), content_weight), "unit": "kg"},
		"dimension": {
			"width": flt(row.width),
			"height": flt(row.height),
			"depth": flt(row.length),
			"unit": "cm",
		},
		"items": items,
	}


def delivery_note_items(shipment, origin_country):
	items = []
	for row in shipment.shipment_delivery_note:
		delivery_note = frappe.get_cached_doc("Delivery Note", row.delivery_note)
		for item in delivery_note.items:
			items.append(build_item(item, delivery_note.currency, origin_country))
	return items


def build_item(row, currency, origin_country):
	# Return Delivery Notes carry negative qty/weight; a physical parcel is always positive (AfterShip 4104).
	quantity = abs(flt(row.qty))
	weight = abs(flt(row.total_weight)) or quantity * DEFAULT_ITEM_WEIGHT
	return {
		"description": row.item_name,
		"origin_country": origin_country,
		"quantity": quantity,
		"price": {"amount": flt(row.rate), "currency": currency},
		"weight": {"value": weight, "unit": "kg"},
		"sku": row.item_code,
	}


def alpha_3(country):
	code = cstr(country).strip()
	try:
		import pycountry

		match = pycountry.countries.get(alpha_2=code.upper()) or pycountry.countries.get(name=code)
		if match:
			return match.alpha_3
	except ImportError:
		pass
	resolved = COUNTRY_ALPHA_3.get(code.upper())
	if not resolved:
		frappe.throw(_("Cannot resolve ISO alpha-3 country code for '{0}'.").format(country))
	return resolved


def company_currency(shipment):
	if shipment.pickup_company:
		currency = frappe.get_cached_value("Company", shipment.pickup_company, "default_currency")
		if currency:
			return currency
	return frappe.defaults.get_global_default("currency") or frappe.db.get_default("currency")


# --- Validation --------------------------------------------------------------


def validate_parcels(shipment):
	if not shipment.shipment_parcel:
		frappe.throw(_("Add at least one parcel before buying a label."))
	for row in shipment.shipment_parcel:
		if not (flt(row.length) and flt(row.width) and flt(row.height) and flt(row.weight)):
			frappe.throw(_("Every parcel needs length, width, height and weight."))


# --- Rate shopping -----------------------------------------------------------


@frappe.whitelist()
def get_shipment_rates(shipment):
	doc = frappe.get_doc("Shipment", shipment)
	doc.check_permission("read")
	validate_parcels(doc)
	shipper_account_ids = [account["id"] for account in ShippingClient().list_shipper_accounts()]
	if not shipper_account_ids:
		return []
	rates = ShippingClient().rate_shop(shipment_payload(doc), shipper_account_ids)
	return normalize_rates(doc, rates)


@frappe.whitelist()
def select_shipment_rate(shipment, rate):
	doc = frappe.get_doc("Shipment", shipment)
	doc.check_permission("write")
	apply_rate(doc, frappe.parse_json(rate))
	doc.save(ignore_permissions=True)
	return doc.name


def maybe_select_cheapest_rate(shipment):
	if shipment.custom_rate_selected:
		return
	if not frappe.db.get_single_value("AfterShip Settings", "auto_select_cheapest_rate"):
		return
	shipper_account_ids = [account["id"] for account in ShippingClient().list_shipper_accounts()]
	rates = (
		ShippingClient().rate_shop(shipment_payload(shipment), shipper_account_ids)
		if shipper_account_ids
		else []
	)
	if not rates:
		# No quotes from any carrier — keep the configured default and let buy_label proceed (no throw).
		frappe.msgprint(_("No live rates returned; using the default carrier for {0}.").format(shipment.name))
		frappe.log_error(f"No AfterShip rates for {shipment.name}", "AfterShip auto-cheapest")
		return
	normalized = normalize_rates(shipment, rates)
	apply_rate(shipment, min(normalized, key=lambda rate: flt(rate.get("amount_company"))))


def apply_rate(shipment, rate):
	shipment.carrier = rate.get("carrier") or rate.get("slug")
	shipment.carrier_service = rate.get("service_name") or rate.get("service_type")
	shipment.custom_slug = rate.get("slug")
	shipment.custom_shipper_account_id = rate.get("shipper_account_id")
	shipment.custom_service_type = rate.get("service_type")
	# Store the ORIGINAL carrier amount/currency — we pay the carrier in its own currency.
	# amount_company is a comparison/display value only and must not overwrite the real charge.
	shipment.custom_cost_amount = flt(rate.get("amount"))
	shipment.custom_cost_currency = rate.get("currency")
	shipment.custom_rate_selected = 1


def normalize_rates(shipment, rates):
	base_currency = company_currency(shipment)
	exchange_rates = {}
	for rate in rates:
		attach_company_amount(rate, base_currency, exchange_rates)
	return sorted(rates, key=lambda rate: flt(rate.get("amount_company")))


def attach_company_amount(rate, base_currency, exchange_rates):
	amount = flt(rate.get("amount"))
	currency = rate.get("currency")
	rate["company_currency"] = base_currency
	conversion = exchange_rate(currency, base_currency, exchange_rates)
	if conversion:
		rate["amount_company"] = flt(amount * conversion)
		rate["rate_unconverted"] = False
	else:
		# FX lookup unavailable — compare on the raw amount rather than crash, and flag the row.
		rate["amount_company"] = amount
		rate["rate_unconverted"] = True


def exchange_rate(currency, base_currency, exchange_rates):
	if not currency or currency == base_currency:
		return 1.0
	if currency in exchange_rates:
		return exchange_rates[currency]
	try:
		conversion = flt(get_exchange_rate(currency, base_currency))
	except Exception:
		conversion = 0.0
	if not conversion:
		frappe.log_error(
			f"No exchange rate {currency} -> {base_currency}",
			"AfterShip rate conversion",
		)
	exchange_rates[currency] = conversion
	return conversion


# --- doc_events --------------------------------------------------------------


def is_aftership(doc):
	return doc.service_provider == "AfterShip" or bool(doc.custom_shipper_account_id)


def before_submit(doc, method=None):
	if not is_aftership(doc):
		return
	maybe_select_cheapest_rate(doc)
	validate_parcels(doc)
	payload = shipment_payload(doc)
	# The submit chain commits mid-flow (native Shipment/stock + the DN on_submit hooks), so a later
	# failure can orphan a paid label; guard on the persisted ids so a retry never double-buys/double-tracks.
	if not doc.awb_number:
		buy_label(doc, payload)
	if not doc.custom_aftership_tracking_id:
		try:
			create_tracking(doc)
		except Exception:
			frappe.log_error(title="AfterShip tracking creation failed")
			frappe.msgprint(
				_("Label bought, but tracking creation failed (see Error Log). Continuing without tracking."),
				indicator="orange",
				alert=True,
			)


def buy_label(doc, payload):
	sales_order = linked_sales_order(doc)
	result = ShippingClient().buy_label(
		payload,
		doc.custom_service_type,
		doc.custom_shipper_account_id,
		references=[sales_order],
	)
	doc.awb_number = result["awb"]
	doc.custom_label_url = result["label_url"]
	doc.shipment_id = result["label_id"]
	doc.shipment_amount = flt(result["cost_amount"])
	doc.custom_cost_amount = flt(result["cost_amount"])
	doc.custom_cost_currency = result["cost_currency"]
	doc.service_provider = "AfterShip"
	doc.tracking_url = f"https://track.aftership.com/{doc.custom_slug}/{doc.awb_number}"


def create_tracking(doc):
	sales_order = linked_sales_order(doc)
	result = TrackingClient().create_tracking(
		doc.awb_number, doc.custom_slug, title=sales_order, order_id=sales_order
	)
	doc.custom_aftership_tracking_id = result["id"]
	doc.custom_tag = result["tag"]
	doc.custom_subtag = result["subtag"]
	doc.tracking_status = "In Progress"


def on_submit(doc, method=None):
	if not is_aftership(doc):
		return
	if doc.custom_is_return:
		write_back_return(doc)
	else:
		write_back_forward(doc)


def write_back_forward(doc):
	# Sales Order is submitted; db.set_value bypasses the update-after-submit guard on these seam fields.
	set_sales_order_shipment(doc, doc.awb_number, doc.custom_label_url)
	frappe.db.set_value("Sales Order", linked_sales_order(doc), "custom_ecommerce_status", "Shipped")


def write_back_return(doc):
	# ecommerce app's return-DN hook owns accounting + custom_ecommerce_status; we only flag return progress.
	frappe.db.set_value("Sales Order", linked_sales_order(doc), "custom_return_status", "Scheduled")


def on_cancel(doc, method=None):
	if not is_aftership(doc):
		return
	if doc.shipment_id:
		ShippingClient().cancel_label(doc.shipment_id)
	if not doc.custom_is_return:
		set_sales_order_shipment(doc, None, None)
	doc.db_set("tracking_status", "Returned")


# --- Sales Order write-back --------------------------------------------------


def linked_sales_order(doc):
	for row in doc.shipment_delivery_note:
		sales_order = frappe.db.get_value(
			"Delivery Note Item", {"parent": row.delivery_note}, "against_sales_order"
		)
		if sales_order:
			return sales_order
	frappe.throw(_("Shipment {0} has no linked Sales Order.").format(doc.name))


def set_sales_order_shipment(doc, awb_number, label_url):
	sales_order = linked_sales_order(doc)
	values = {"custom_awb_number": awb_number, "custom_label_url": label_url}
	frappe.db.set_value("Sales Order", sales_order, values)
	for row_name in frappe.get_all("Sales Order Item", filters={"parent": sales_order}, pluck="name"):
		frappe.db.set_value("Sales Order Item", row_name, values)


# --- Tracking update (poll + webhook shared) ---------------------------------


@frappe.whitelist()
def sync_status(shipment):
	doc = frappe.get_doc("Shipment", shipment)
	doc.check_permission("read")
	tracking_id = doc.custom_aftership_tracking_id
	if not tracking_id:
		frappe.throw(_("Shipment {0} has no AfterShip tracking id yet.").format(doc.name))
	# get_tracking returns None on an unknown id (AfterShip 4004); nothing to apply.
	tracking = TrackingClient().get_tracking(tracking_id)
	if not tracking:
		return doc.custom_tag
	apply_tracking_update(
		doc,
		tracking.get("tag"),
		subtag=tracking.get("subtag"),
		last_description=tracking.get("subtag_message"),
		checkpoint_time=tracking.get("checkpoint_time"),
	)
	return tracking.get("tag")


def apply_tracking_update(shipment, tag, subtag=None, last_description=None, checkpoint_time=None):
	shipment.db_set("custom_tag", tag)
	shipment.db_set("custom_subtag", subtag)
	if tag in LEAVE_AND_LOG_TAGS:
		frappe.log_error(f"Shipment {shipment.name} tracking tag {tag}", "AfterShip Shipment status")
		return
	if tag == "Delivered":
		shipment.db_set("tracking_status", "Delivered")
	update_sales_order_status(shipment, tag, checkpoint_time)


def update_sales_order_status(shipment, tag, checkpoint_time=None):
	mapping = RETURN_STATUS_BY_TAG if shipment.custom_is_return else FORWARD_STATUS_BY_TAG
	new_status = mapping.get(tag)
	if not new_status:
		return
	sales_order = linked_sales_order(shipment)
	field = "custom_return_status" if shipment.custom_is_return else "custom_ecommerce_status"
	frappe.db.set_value("Sales Order", sales_order, field, new_status)
	if not shipment.custom_is_return and tag == "Delivered":
		set_delivery_time(sales_order, checkpoint_time)


def set_delivery_time(sales_order, checkpoint_time=None):
	# Idempotent: a real delivery timestamp is set once; re-applying Delivered must not clobber it.
	if frappe.db.get_value("Sales Order", sales_order, "custom_delivery_time"):
		return
	frappe.db.set_value(
		"Sales Order",
		sales_order,
		"custom_delivery_time",
		checkpoint_time or now_datetime(),
	)


@frappe.whitelist()
def simulate_delivered(shipment):
	# Test-mode helper: sandbox tracking numbers never get real carrier scans, so drive the
	# shipment to Delivered exactly as a real "Delivered" tracking webhook would.
	if not frappe.db.get_single_value("AfterShip Settings", "test_mode"):
		frappe.throw(_("Marking delivered manually is only available in test mode."))
	doc = frappe.get_doc("Shipment", shipment)
	apply_tracking_update(doc, "Delivered", "Delivered_001", "Delivered (test)", now_datetime())
	return "Delivered"
