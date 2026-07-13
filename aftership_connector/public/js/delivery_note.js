frappe.ui.form.on("Delivery Note", {
	refresh(frm) {
		if (frm.doc.docstatus !== 1) {
			return;
		}

		frm.add_custom_button(
			__("AfterShip"),
			async () => {
				const response = await frappe.call({
					method: "aftership_connector.shipment.create_aftership_shipment",
					args: { delivery_note: frm.doc.name },
				});

				const shipment = response.message;
				frappe.show_alert({
					message: __("Shipment {0} created", [shipment]),
					indicator: "green",
				});
				frappe.set_route("Form", "Shipment", shipment);
			},
			__("Create"),
		);
	},
});
