// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Installment Payment", {
	setup(frm) {
		frm.set_query("installment_plan", () => ({ filters: { docstatus: 1, status: ["in", ["Active", "Overdue"]] } }));
		frm.set_query("paid_to", () => ({
			filters: {
				company: frm.doc.company,
				account_type: ["in", ["Cash", "Bank"]],
				account_currency: frm.doc.currency,
				is_group: 0,
				disabled: 0,
			},
		}));
	},
	installment_plan(frm) {
		if (!frm.doc.installment_plan) return;
		frappe.db.get_value("Cheque Installment Plan", frm.doc.installment_plan, "outstanding_amount").then((r) => {
			if (!frm.doc.amount) frm.set_value("amount", r.message.outstanding_amount);
		});
	},
});
