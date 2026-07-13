# AfterShip Connector

A Frappe / ERPNext app that integrates **AfterShip** as a shipping aggregator (multi-carrier
labels/AWB via the Postmen Shipping API) and a tracking provider (AfterShip Tracking API).

Instead of inventing its own shipment doctype, it **customizes ERPNext's native `Shipment`**
(a few Custom Fields + `doc_events`), so it drops into a standard ERPNext selling flow. It also adds an
**Amazon-style customer delivery-option picker** (live carrier rates at checkout, with markup and a backup
price) and a **returns status/label API** for storefronts.

> Requires **Frappe v15 + ERPNext**. Shipping (labels/rates) needs an AfterShip account with the **Postmen /
> Shipping** API enabled and at least one shipper (carrier) account connected; tracking needs the **AfterShip
> Tracking** API. A sandbox key is enough to try everything.

---

## Features

### 1. ERPNext Shipment integration (labels, rates, tracking, webhooks)
- **Buy a real carrier label** from a Delivery Note: *Create → AfterShip Shipment* builds a `Shipment` from
  the DN, you pick a parcel/box (native `shipment_parcel` + `parcel_template`), optionally *Get Rates*, and on
  **submit** it buys the label (AWB + PDF), creates a tracking, and writes the AWB / label URL / status back
  onto the Sales Order (and items).
- **Parcel accuracy**: hard-throws if a parcel is missing dimensions/weight before rating or buying. Weight is
  auto-suggested from item weights and editable.
- **Returns**: a return Delivery Note (`make_sales_return`) produces a `Shipment` with pickup/delivery parties
  swapped → return label + tracking. Deliberately does **not** touch accounting.
- **Tracking updates** via inbound webhook (HMAC-SHA256 verified) or a poll, mapped to the Sales Order status.
- **Rate shopping**: multi-carrier `/rates`, cheapest-first, with optional auto-select-cheapest on submit.

### 2. Customer delivery options (checkout pricing engine)
Configure named delivery choices (e.g. *Free / Standard / Express*) that map a customer-facing title to an
AfterShip carrier service. At checkout, once the shipping address is known, the app fetches **live carrier
rates** and prices each option:

```
live rate available?  price = live_rate (in store currency) x (1 + Markup %) + Handling Fee
no live quote         price = the option's Backup Shipping Rule tier, else the flat Backup Charge
either way            cart total above "Free Above" (unlinked) -> Free
```

- **Backup Shipping Rule**: link an ERPNext **Shipping Rule** to price the backup by value/weight **tiers**
  (bands), reusing ERPNext's native shipping-rule engine. A cart outside every band safely falls back to the
  flat Backup Charge (never accidentally free).
- **Money-safe**: the charged amount is always recomputed server-side from the cart — the browser never sends
  a price, so the displayed total and the charged total can't diverge. Prices convert to the store currency.
- The chosen service is snapshotted onto the Sales Order and **pinned** on the resulting `Shipment`, so
  auto-select-cheapest never overrides what the customer paid for.

> The pricing engine and the whitelisted endpoints ship here; the **storefront checkout UI wiring is
> consumer-specific** (this app was built alongside a Frappe storefront). See "Using the delivery-option API"
> below to wire it into your own checkout.

### 3. Returns status + label email (storefront-facing)
- `get_return_status(sales_order)` — an owner-scoped status ladder (Requested → Approved → Label Ready →
  In Transit → Received, plus a `refunded` flag) with label/tracking URLs, for a customer returns portal.
- Emails the shopper the return label + tracking when a return `Shipment` is submitted.

---

## Install

```bash
# from your bench
bench get-app https://github.com/Rl0007/aftership_connector
bench --site <your-site> install-app aftership_connector
bench --site <your-site> migrate
```

## Configure

1. Open **AfterShip Settings** (search it in the desk).
   - **API Key**, **Test Mode**, and the hosts (sandbox defaults are pre-filled).
   - **Defaults**: Default Shipper Account ID, Default Slug/Service Type, Default Parcel Template,
     **Default Pickup Address** (ship-from used for live-rate quotes), Rates Timeout.
2. Seed a couple of **Shipment Parcel Template** records (box sizes).
3. (Optional) **Customer Delivery Options** table — add rows: Title, Description, Backup Charge, Free Above,
   Markup %, Handling Fee, an optional **Backup Shipping Rule**, and the carrier mapping (Slug / Shipper
   Account ID / Service Type). Titles must be unique.

## Usage

### Buying a label
Sales Order → Delivery Note → **Create → AfterShip Shipment** → pick a box → (Get Rates) → **Submit**. The AWB,
label PDF, tracking and status are written back to the Sales Order.

### Using the delivery-option API (wire into your checkout)
Whitelisted endpoints (call them from your storefront):

- `aftership_connector.api.checkout.get_delivery_options()` → customer-safe option list (no carrier internals).
- `aftership_connector.api.checkout.quote_delivery_options(parcels, ship_from, ship_to, cart_total, base_currency, cart_net_total, cart_weight, base_net_total, conversion_rate)`
  → each option priced `{title, description, amount, is_live_rate, is_free}`. Never throws — always returns a
  price (live, tier, or backup).

Persist the customer's pick on your cart/quotation, then apply it as a charge before payment (compute the fee
server-side from the same quote so displayed == charged). At fulfilment, copy the chosen carrier/service onto
the Sales Order; the `Shipment` factory reads it and pins the service.

### Returns
`aftership_connector` exposes the return `Shipment` flow (swapped parties, default carrier). Storefront-facing
`get_return_status(sales_order)` returns the status ladder + label/tracking for a returns portal.

## Custom fields added (via fixtures)
On **Sales Order / Sales Order Item**: `custom_awb_number`, `custom_label_url`, `custom_delivery_time`,
`custom_return_status`, plus `custom_delivery_option` and `custom_shipping_slug/_service_type/_shipper_account_id`.
On **Shipment**: carrier/slug/service/tracking/tag/cost fields. On **Quotation**: the `custom_shipping_*`
snapshot fields.

## Tests

```bash
bench --site <your-site> run-tests --app aftership_connector
```

Tests use a real (rolled-back) DB and mock only the outbound AfterShip HTTP boundary — no key needed. The
`test_sandbox.py` suite is the exception: it hits the live AfterShip sandbox and is skipped unless a key is set.

## Notes & caveats

- **Country codes**: the Postmen API needs ISO alpha-3; the connector converts (uses `pycountry` if installed).
- **Sandbox**: carrier `/rates` may return no quotes in sandbox — the connector treats empty quotes as
  non-fatal and buys the label by a configured `service_type`, reading the real cost from the label response.
- **Currency**: shipping-rule bands are in company currency and are converted to the transaction currency.
- **Webhook endpoint** to register in AfterShip:
  `/api/method/aftership_connector.api.webhooks.receive_tracking_webhook` (set the signing secret in Settings).

## License

MIT — see `license.txt`.
