// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Operation", {
	setup(frm) {
		frm.set_query("cheque", "items", () => ({
			query: "erpnext.cheques.doctype.cheque_operation.cheque_operation.cheque_query",
			filters: {
				direction: frm.doc.direction,
				operation_type: frm.doc.operation_type,
				company: frm.doc.company,
				bank_account: frm.doc.bank_account,
			},
		}));
		frm.set_query("bank_account", () => ({
			filters: { company: frm.doc.company, is_company_account: 1, disabled: 0 },
		}));
		frm.set_query("paid_to", () => ({
			filters: { company: frm.doc.company, account_type: ["in", ["Cash", "Bank"]], is_group: 0, disabled: 0 },
		}));
		frm.set_query("return_reason", () => ({ filters: { disabled: 0 } }));
	},

	direction(frm) {
		frm.clear_table("items");
		frm.refresh_field("items");
	},

	operation_type(frm) {
		frm.clear_table("items");
		frm.refresh_field("items");
	},

	posting_date(frm) {
		frm.trigger("set_exchange_rate");
	},

	set_exchange_rate(frm) {
		if (!(frm.doc.company && frm.doc.currency)) return;
		const company_currency = erpnext.get_currency(frm.doc.company);
		if (frm.doc.currency === company_currency) {
			frm.set_value("exchange_rate", 1);
			return;
		}
		frappe
			.xcall("erpnext.setup.utils.get_exchange_rate", {
				from_currency: frm.doc.currency,
				to_currency: company_currency,
				transaction_date: frm.doc.posting_date,
			})
			.then((rate) => frm.set_value("exchange_rate", rate));
	},
});

frappe.ui.form.on("Cheque Operation Item", {
	cheque(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.cheque) return;
		frappe.db
			.get_value("Cheque", row.cheque, [
				"cheque_no",
				"party_type",
				"party",
				"due_date",
				"currency",
				"amount",
				"party_account_currency",
				"outstanding_amount",
				"status",
			])
			.then((r) => {
				const c = r.message;
				frappe.model.set_value(cdt, cdn, {
					cheque_no: c.cheque_no,
					party_type: c.party_type,
					party: c.party,
					due_date: c.due_date,
					currency: c.currency,
					amount: c.amount,
					party_account_currency: c.party_account_currency,
					outstanding_amount: c.outstanding_amount,
					from_status: c.status,
					allocated_amount: frm.doc.operation_type === "Settle" ? c.outstanding_amount : 0,
				});
				const currency = frm.doc.operation_type === "Settle" ? c.party_account_currency : c.currency;
				if (frm.doc.currency !== currency) {
					frm.set_value("currency", currency).then(() => frm.trigger("set_exchange_rate"));
				}
			});
	},
});
