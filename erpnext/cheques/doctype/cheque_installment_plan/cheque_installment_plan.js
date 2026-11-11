// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Installment Plan", {
	setup(frm) {
		frm.set_query("cheque", "cheques", () => ({
			filters: {
				company: frm.doc.company,
				party_type: "Customer",
				party: frm.doc.customer,
				direction: "Incoming",
				status: ["in", ["Returned", "Partially Settled"]],
				is_installment_cheque: 0,
			},
		}));
	},

	refresh(frm) {
		if (frm.doc.docstatus === 0) {
			frm.add_custom_button(__("Get Returned Cheques"), () => frm.trigger("get_returned_cheques"));
			frm.add_custom_button(__("Generate Installments"), () => frm.trigger("generate_installments"));
		}
		if (frm.doc.docstatus === 1 && ["Active", "Overdue"].includes(frm.doc.status)) {
			frm.add_custom_button(
				__("Payment"),
				() => frappe.new_doc("Cheque Installment Payment", { installment_plan: frm.doc.name }),
				__("Create")
			);
			frm.add_custom_button(
				__("Installment Cheque"),
				() =>
					frappe.new_doc("Cheque Entry", {
						entry_type: "Receive",
						company: frm.doc.company,
						party_type: "Customer",
						party: frm.doc.customer,
						installment_plan: frm.doc.name,
						currency: frm.doc.currency,
					}),
				__("Create")
			);
			frm.add_custom_button(
				__("Terminate / Write Off"),
				() => frappe.new_doc("Cheque Installment Closure", { installment_plan: frm.doc.name }),
				__("Create")
			);
		}
	},

	get_returned_cheques(frm) {
		if (!(frm.doc.company && frm.doc.customer)) {
			frappe.msgprint(__("Select the company and the customer first."));
			return;
		}
		frappe
			.xcall("erpnext.cheques.doctype.cheque_installment_plan.cheque_installment_plan.get_returned_cheques", {
				company: frm.doc.company,
				customer: frm.doc.customer,
			})
			.then((rows) => {
				frm.clear_table("cheques");
				(rows || []).forEach((r) => frm.add_child("cheques", { cheque: r.name, cheque_no: r.cheque_no }));
				frm.refresh_field("cheques");
				frm.save();
			});
	},

	generate_installments(frm) {
		const total = frm.doc.total_amount;
		if (!total) {
			frappe.msgprint(__("Add the returned cheques and save first."));
			return;
		}
		frappe.prompt(
			[
				{ fieldname: "count", label: __("Number of Installments"), fieldtype: "Int", reqd: 1, default: 3 },
				{
					fieldname: "first_due_date",
					label: __("First Due Date"),
					fieldtype: "Date",
					reqd: 1,
					default: frappe.datetime.add_months(frappe.datetime.get_today(), 1),
				},
			],
			(values) => {
				const digits = precision("total_amount") || 2;
				const base = flt(total / values.count, digits);
				frm.clear_table("installments");
				for (let i = 0; i < values.count; i++) {
					// the last installment takes the rounding remainder: the sum is exactly the debt
					const amount = i === values.count - 1 ? flt(total - base * (values.count - 1), digits) : base;
					frm.add_child("installments", {
						due_date: frappe.datetime.add_months(values.first_due_date, i),
						amount,
					});
				}
				frm.refresh_field("installments");
			},
			__("Generate Installments")
		);
	},
});
