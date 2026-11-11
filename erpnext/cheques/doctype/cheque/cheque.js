// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque", {
	refresh(frm) {
		// The register is read only: every change goes through Cheque Entry / Cheque Operation.
		frm.disable_save();
		frm.set_intro(__("Cheques are created by Cheque Entry and changed by Cheque Operation only."), "blue");
		if (frm.is_new()) return;

		frappe
			.xcall("erpnext.cheques.doctype.cheque_operation.cheque_operation.get_available_operations", {
				cheque: frm.doc.name,
			})
			.then((operations) => {
				(operations || []).forEach((operation) => {
					frm.add_custom_button(
						__(operation),
						() => {
							frappe.new_doc("Cheque Operation", {
								direction: frm.doc.direction,
								operation_type: operation,
								company: frm.doc.company,
							}).then(() => {
								const op = cur_frm;
								op.clear_table("items");
								const row = op.add_child("items", { cheque: frm.doc.name });
								op.refresh_field("items");
								frappe.model.trigger("cheque", row.cheque, row);
							});
						},
						__("Operations")
					);
				});
			});

		if (frm.doc.status && ["Returned", "Partially Settled", "Settled"].includes(frm.doc.status)) {
			frm.dashboard.add_indicator(
				__("Outstanding: {0}", [format_currency(frm.doc.outstanding_amount, frm.doc.party_account_currency)]),
				frm.doc.outstanding_amount > 0 ? "orange" : "green"
			);
		}
	},
});
