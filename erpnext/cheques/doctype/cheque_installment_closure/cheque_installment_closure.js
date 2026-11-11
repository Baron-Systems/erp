// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Installment Closure", {
	setup(frm) {
		frm.set_query("installment_plan", () => ({ filters: { docstatus: 1, status: ["in", ["Active", "Overdue"]] } }));
	},
});
