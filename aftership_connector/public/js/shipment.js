frappe.ui.form.on("Shipment", {
	refresh(frm) {
		if (!frm.doc.custom_shipper_account_id && !frm.doc.custom_slug) {
			return;
		}

		if (frm.doc.docstatus === 0) {
			add_get_rates_button(frm);
			return;
		}

		if (frm.doc.docstatus === 1) {
			if (frm.doc.custom_label_url) {
				add_download_label_button(frm);
			}
			add_refresh_status_button(frm);
			if (frm.doc.custom_tag !== "Delivered") {
				add_mark_delivered_button(frm);
			}
		}
	},
});

function add_mark_delivered_button(frm) {
	frm.add_custom_button(__("Mark Delivered (Test)"), async () => {
		await frappe.call({
			method: "aftership_connector.shipment.simulate_delivered",
			args: { shipment: frm.doc.name },
		});
		frappe.show_alert({ message: __("Marked as Delivered (test)"), indicator: "green" });
		frm.reload_doc();
	});
}

function add_get_rates_button(frm) {
	frm.add_custom_button(__("Get Rates"), async () => {
		frappe.dom.freeze(__("Fetching rates..."));
		try {
			const response = await frappe.call({
				method: "aftership_connector.shipment.get_shipment_rates",
				args: { shipment: frm.doc.name },
			});
			const rates = response.message || [];
			if (!rates.length) {
				frappe.msgprint(__("No rates returned by any carrier."));
				return;
			}
			show_rates_dialog(frm, rates);
		} finally {
			frappe.dom.unfreeze();
		}
	});
}

function show_rates_dialog(frm, rates) {
	const dialog = new frappe.ui.Dialog({
		title: __("Shipping Rates"),
		size: "extra-large",
		primary_action_label: __("Select Cheapest"),
		primary_action: async () => {
			dialog.hide();
			await select_rate(frm, rates[0]);
		},
	});

	const wrapper = dialog.$body;
	wrapper.html(build_rates_table());
	const tbody = wrapper.find("tbody");

	rates.forEach((rate, index) => {
		const row = $("<tr></tr>");
		row.append($("<td></td>").text(carrier_label(rate, index)));
		row.append($("<td></td>").text(service_label(rate)));
		row.append($("<td></td>").text(eta_label(rate)));
		row.append($("<td></td>").text(price_label(rate)));
		row.append($("<td></td>").text(normalized_label(rate)));

		const select_button = $(
			`<button class="btn btn-xs btn-default">${__("Select")}</button>`,
		);
		select_button.on("click", async () => {
			dialog.hide();
			await select_rate(frm, rate);
		});
		row.append($("<td></td>").append(select_button));
		tbody.append(row);
	});

	dialog.show();
}

function build_rates_table() {
	return `
		<div class="table-responsive">
			<table class="table table-bordered">
				<thead>
					<tr>
						<th>${__("Carrier")}</th>
						<th>${__("Service")}</th>
						<th>${__("ETA")}</th>
						<th>${__("Price")}</th>
						<th>${__("Normalized")}</th>
						<th></th>
					</tr>
				</thead>
				<tbody></tbody>
			</table>
		</div>`;
}

function carrier_label(rate, index) {
	const carrier = rate.carrier || rate.slug || "";
	return index === 0 ? `${carrier} (${__("Cheapest")})` : carrier;
}

function service_label(rate) {
	return rate.service_name || rate.service_type || "";
}

function eta_label(rate) {
	if (rate.delivery_date) {
		return rate.delivery_date;
	}
	if (rate.transit_time) {
		return __("{0} days", [rate.transit_time]);
	}
	return "—";
}

function price_label(rate) {
	if (rate.amount == null) {
		return "—";
	}
	return `${format_number(rate.amount)} ${rate.currency || ""}`.trim();
}

function normalized_label(rate) {
	if (rate.rate_unconverted) {
		return "—/no FX";
	}
	return `${format_number(rate.amount_company)} ${rate.company_currency || ""}`.trim();
}

async function select_rate(frm, rate) {
	frappe.dom.freeze(__("Applying rate..."));
	try {
		await frappe.call({
			method: "aftership_connector.shipment.select_shipment_rate",
			args: { shipment: frm.doc.name, rate: JSON.stringify(rate) },
		});
		frappe.show_alert({
			message: __("Rate {0} selected", [service_label(rate)]),
			indicator: "green",
		});
		await frm.reload_doc();
	} finally {
		frappe.dom.unfreeze();
	}
}

function add_download_label_button(frm) {
	frm.add_custom_button(__("Download Label"), () => {
		window.open(frm.doc.custom_label_url, "_blank");
	});
}

function add_refresh_status_button(frm) {
	frm.add_custom_button(__("Refresh Status"), async () => {
		frappe.dom.freeze(__("Refreshing status..."));
		try {
			const response = await frappe.call({
				method: "aftership_connector.shipment.sync_status",
				args: { shipment: frm.doc.name },
			});
			frappe.show_alert({
				message: __("Status: {0}", [response.message || __("unchanged")]),
				indicator: "blue",
			});
			await frm.reload_doc();
		} finally {
			frappe.dom.unfreeze();
		}
	});
}
