// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Settings", {
	setup(frm) {
		const account_query = (filters) => () => ({
			filters: { company: frm.doc.company, is_group: 0, disabled: 0, ...filters },
		});
		const clearing = { account_type: ["not in", ["Receivable", "Payable", "Bank", "Cash", "Stock"]] };

		frm.set_query("cost_center", () => ({ filters: { company: frm.doc.company, is_group: 0 } }));
		frm.set_query("bank_charges_account", account_query({ root_type: "Expense" }));
		frm.set_query("write_off_account", account_query({ root_type: "Expense" }));
		frm.set_query("returned_fee_income_account", account_query({ root_type: "Income" }));
		frm.set_query("settlement_gain_account", account_query({ root_type: "Income" }));

		const row_query = (filters) => (doc, cdt, cdn) => {
			const row = locals[cdt][cdn];
			return {
				filters: {
					company: frm.doc.company,
					is_group: 0,
					disabled: 0,
					...(row.currency ? { account_currency: row.currency } : {}),
					...filters,
				},
			};
		};

		frm.set_query("cheques_in_safe_account", "currency_accounts", row_query({ root_type: "Asset", ...clearing }));
		frm.set_query(
			"installments_receivable_account",
			"currency_accounts",
			row_query({ root_type: "Asset", account_type: "Receivable" })
		);
		frm.set_query(
			"endorsed_with_recourse_account",
			"currency_accounts",
			row_query({ root_type: "Asset", ...clearing })
		);
		frm.set_query(
			"endorsed_liability_account",
			"currency_accounts",
			row_query({ root_type: "Liability", ...clearing })
		);
		frm.set_query(
			"settlement_assets_account",
			"currency_accounts",
			row_query({ root_type: "Asset", account_type: ["not in", ["Receivable", "Payable", "Bank", "Cash"]] })
		);

		frm.set_query("bank_account", "bank_accounts", () => ({
			filters: { company: frm.doc.company, is_company_account: 1, disabled: 0 },
		}));
		frm.set_query("under_collection_account", "bank_accounts", row_query({ root_type: "Asset", ...clearing }));
		frm.set_query("notes_payable_account", "bank_accounts", row_query({ root_type: "Liability", ...clearing }));
	},
});

frappe.ui.form.on("Cheque Settings Bank Account", {
	bank_account(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.bank_account) return;
		frappe.db.get_value("Bank Account", row.bank_account, "account").then(({ message }) => {
			if (!message?.account) return;
			frappe.db.get_value("Account", message.account, "account_currency").then((r) => {
				frappe.model.set_value(cdt, cdn, "currency", r.message?.account_currency);
			});
		});
	},
});
