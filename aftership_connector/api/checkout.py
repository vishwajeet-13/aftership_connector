# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils.data import cint, cstr, flt

from aftership_connector.api.client import ShippingClient
from aftership_connector.shipment import attach_company_amount


@frappe.whitelist()
def get_delivery_options():
	if frappe.session.user == "Guest":
		raise frappe.PermissionError(_("Log in to view delivery options."))
	settings = frappe.get_cached_doc("AfterShip Settings")
	return [customer_view(option) for option in settings.get_active_delivery_options()]


def customer_view(option):
	# Customer-facing shape only — carrier internals (slug/account/service) never reach the browser.
	return {
		"title": option.title,
		"description": option.description,
		"charge_amount": flt(option.charge_amount),
		"free_above": flt(option.free_above),
	}


def get_delivery_option(title):
	settings = frappe.get_cached_doc("AfterShip Settings")
	for option in settings.get_active_delivery_options():
		if option.title == title:
			return option
	frappe.throw(_("Delivery option {0} is not available.").format(title))


def delivery_charge_for(title, cart_total):
	# Matches the storefront free-shipping convention: charge at or below the threshold, free above it.
	option = get_delivery_option(title)
	if flt(option.free_above) and flt(cart_total) > flt(option.free_above):
		return 0.0
	return flt(option.charge_amount)


def has_delivery_options():
	settings = frappe.get_cached_doc("AfterShip Settings")
	return bool(settings.get_active_delivery_options())


def quote_delivery_options(
	parcels,
	ship_from,
	ship_to,
	cart_total,
	base_currency,
	cart_net_total=None,
	cart_weight=None,
	base_net_total=None,
	conversion_rate=None,
):
	"""Price every enabled delivery option: live carrier rate + markup + handling fee when a
	matching quote exists, otherwise the backup — a linked Shipping Rule's tiered amount when set,
	else the flat Backup Charge. Never throws — checkout must always render."""
	settings = frappe.get_cached_doc("AfterShip Settings")
	options = settings.get_active_delivery_options()
	quotes = get_live_quotes(settings, options, parcels, ship_from, ship_to)
	quote_by_service = {(quote["shipper_account_id"], quote["service_type"]): quote for quote in quotes}
	exchange_rates = {}
	cart = cart_context(cart_total, cart_net_total, cart_weight, base_net_total, conversion_rate)
	return [
		price_option(
			option,
			quote_by_service.get((option.shipper_account_id, option.service_type)),
			cart,
			base_currency,
			exchange_rates,
		)
		for option in options
	]


def cart_context(cart_total, cart_net_total, cart_weight, base_net_total, conversion_rate):
	# One bundle of the cart figures a linked Shipping Rule can need. Older ecommerce builds thread
	# only cart_total/cart_net_total, so base_net_total and conversion_rate fall back safely.
	net_total = flt(cart_total) if cart_net_total is None else flt(cart_net_total)
	return {
		"total": flt(cart_total),
		"net_total": net_total,
		"weight": flt(cart_weight),
		# Shipping Rule bands/amounts are in COMPANY currency — match Net Total on base_net_total.
		"base_net_total": net_total if base_net_total is None else flt(base_net_total),
		"conversion_rate": flt(conversion_rate) or 1.0,
	}


def get_live_quotes(settings, options, parcels, ship_from, ship_to):
	if not (parcels and ship_from and ship_to):
		return []
	shipper_account_ids = list(dict.fromkeys(option.shipper_account_id for option in options))
	if not shipper_account_ids:
		return []
	shipment = {"parcels": parcels, "ship_from": ship_from, "ship_to": ship_to}
	try:
		return ShippingClient().rate_shop(
			shipment, shipper_account_ids, timeout=cint(settings.rates_timeout_seconds) or 10
		)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "AfterShip checkout rates")
		return []


def price_option(option, quote, cart, base_currency, exchange_rates):
	amount, is_live_rate = option_amount(option, quote, cart, base_currency, exchange_rates)
	# free_above applies only to the unlinked backup path; a linked Shipping Rule owns its own free tiers.
	if not option.shipping_rule and flt(option.free_above) and cart["total"] > flt(option.free_above):
		amount = 0.0
	return {
		"title": option.title,
		"description": cstr(option.description),
		"amount": amount,
		# The storefront gates its "Free" label on is_free: any zero final amount is free, whatever produced it.
		"is_free": not amount,
		"is_live_rate": is_live_rate,
	}


def option_amount(option, quote, cart, base_currency, exchange_rates):
	live_amount = live_rate_amount(option, quote, base_currency, exchange_rates)
	if live_amount is not None:
		return live_amount, True
	return backup_amount(option, cart), False


def live_rate_amount(option, quote, base_currency, exchange_rates):
	# Returns the marked-up live carrier amount, or None when there's no usable quote (backup takes over).
	if not quote:
		return None
	attach_company_amount(quote, base_currency, exchange_rates)
	if quote.get("rate_unconverted"):
		# Mixed-currency quote (e.g. TNT in HKD) with no FX rate — charging it verbatim would be wrong.
		return None
	amount = flt(quote["amount_company"]) * (1 + flt(option.markup_percent) / 100) + flt(option.handling_fee)
	return flt(amount, 2)


def backup_amount(option, cart):
	if not option.shipping_rule:
		return flt(option.charge_amount, 2)
	return shipping_rule_amount(option, cart)


def shipping_rule_amount(option, cart):
	try:
		rule = frappe.get_cached_doc("Shipping Rule", option.shipping_rule)
	except frappe.DoesNotExistError:
		# Rule deleted since it was linked — fall back to the flat backup so checkout still prices.
		return flt(option.charge_amount, 2)
	if rule.disabled:
		# Linked rule turned off — treat as no usable rule, price the flat backup (never free by accident).
		return flt(option.charge_amount, 2)
	if rule.calculate_based_on == "Fixed":
		return flt(flt(rule.shipping_amount) / cart["conversion_rate"], 2)
	if rule.calculate_based_on == "Net Weight":
		# No usable weight (items carry none) — don't silently ship free; charge the flat backup.
		if not cart["weight"]:
			return flt(option.charge_amount, 2)
		# Weight is currency-agnostic so the MATCH stays unconverted, but the band amount is still
		# company currency — convert it back to txn currency like ERPNext's add_shipping_rule_to_tax_table.
		return band_amount(rule, cart["weight"], option, conversion_rate=cart["conversion_rate"])
	# Net Total: bands are company currency, so match on base_net_total and convert back to txn currency.
	return band_amount(rule, cart["base_net_total"], option, conversion_rate=cart["conversion_rate"])


def band_amount(rule, value, option, conversion_rate):
	# ERPNext's get_shipping_amount_from_rules returns 0.0 when NO band covers the value (cart above all
	# bands / below the lowest) — indistinguishable from a genuine free tier. Guard first: no covering
	# band -> the flat backup (NOT free); a matched 0-amount band stays free.
	if covering_condition(rule, value) is None:
		return flt(option.charge_amount, 2)
	amount = flt(rule.get_shipping_amount_from_rules(flt(value))) / conversion_rate
	return flt(amount, 2)


def covering_condition(rule, value):
	# Mirrors get_shipping_amount_from_rules' own match predicate so "no band" is detected rather than
	# masked as a 0 (free) amount.
	value = flt(value)
	for condition in rule.conditions:
		if not condition.to_value or (flt(condition.from_value) <= value <= flt(condition.to_value)):
			return condition
	return None


def get_delivery_option_any(title):
	# Non-throwing lookup across ALL options (enabled OR disabled) — payment must still price a
	# selection that was disabled mid-checkout. Returns None when the title no longer exists.
	settings = frappe.get_cached_doc("AfterShip Settings")
	for option in settings.delivery_options:
		if option.title == title:
			return option
	return None


def backup_charge_for(
	title,
	cart_total,
	base_currency,
	cart_net_total=None,
	cart_weight=None,
	base_net_total=None,
	conversion_rate=None,
):
	"""Non-throwing backup price for the selected option — active OR disabled — so a mid-checkout
	disable can't break payment. Prices the option's backup (linked rule or flat charge) the same way
	the live endpoint does. Unknown title (renamed/deleted) -> 0.0 + log, never throws."""
	option = get_delivery_option_any(title)
	if option is None:
		frappe.log_error(
			f"Delivery option {title!r} no longer exists; shipping priced at 0.", "AfterShip checkout"
		)
		return 0.0
	cart = cart_context(cart_total, cart_net_total, cart_weight, base_net_total, conversion_rate)
	return flt(price_option(option, None, cart, base_currency, {})["amount"], 2)


def delivery_charge_account(title):
	"""Account the delivery fee should post against: the linked Shipping Rule's account when set,
	else None so the caller falls back to the store default."""
	option = get_delivery_option_any(title)
	if option and option.shipping_rule:
		return frappe.get_cached_value("Shipping Rule", option.shipping_rule, "account")
	return None
