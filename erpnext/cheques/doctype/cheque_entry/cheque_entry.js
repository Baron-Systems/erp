// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.ui.form.on("Cheque Entry", {
	setup(frm) {
		const issue = () => frm.doc.entry_type === "Issue";
		frm.set_query("party_type", () => ({ filters: { name: ["in", [issue() ? "Supplier" : "Customer"]] } }));
		frm.set_query("party_account", () => ({
			filters: {
				company: frm.doc.company,
				account_type: issue() ? "Payable" : "Receivable",
				is_group: 0,
				disabled: 0,
			},
		}));
		frm.set_query("company_bank_account", () => ({
			filters: { company: frm.doc.company, is_company_account: 1, disabled: 0 },
		}));
		frm.set_query("reference_doctype", "references", () => ({
			filters: { name: ["in", [issue() ? "Purchase Invoice" : "Sales Invoice"]] },
		}));
		frm.set_query("reference_name", "references", () => ({
			filters: {
				company: frm.doc.company,
				[issue() ? "supplier" : "customer"]: frm.doc.party,
				[issue() ? "credit_to" : "debit_to"]: frm.doc.party_account,
				docstatus: 1,
				outstanding_amount: [">", 0],
			},
		}));
		frm.set_query("installment_plan", () => ({
			filters: { customer: frm.doc.party, docstatus: 1, status: ["in", ["Active", "Overdue"]] },
		}));
		frm.set_query("replaces", "items", () => ({
			filters: {
				company: frm.doc.company,
				direction: issue() ? "Outgoing" : "Incoming",
				party: frm.doc.party,
				status: ["in", [issue() ? "Issued" : "In Safe", "Returned", "Partially Settled"]],
			},
		}));
	},

	refresh(frm) {
		if (frm.doc.docstatus === 1 && frm.doc.journal_entry) {
			frm.add_custom_button(__("Journal Entry"), () =>
				frappe.set_route("Form", "Journal Entry", frm.doc.journal_entry)
			);
		}
	},

	entry_type(frm) {
		frm.set_value("party_type", frm.doc.entry_type === "Issue" ? "Supplier" : "Customer");
		frm.set_value("party", null);
		frm.set_value("party_account", null);
		frm.clear_table("references");
		frm.refresh_field("references");
	},

	company_bank_account(frm) {
		if (!frm.doc.company_bank_account) return;
		frappe.db
			.get_value("Bank Account", frm.doc.company_bank_account, "account")
			.then((r) => r.message.account && frappe.db.get_value("Account", r.message.account, "account_currency"))
			.then((r) => r && frm.set_value("currency", r.message.account_currency));
	},

	company(frm) {
		frm.trigger("set_party_account");
	},

	party(frm) {
		frm.trigger("set_party_account");
	},

	set_party_account(frm) {
		if (!(frm.doc.company && frm.doc.party_type && frm.doc.party)) return;
		frappe
			.xcall("erpnext.accounts.party.get_party_account", {
				party_type: frm.doc.party_type,
				party: frm.doc.party,
				company: frm.doc.company,
			})
			.then((account) => frm.set_value("party_account", account));
	},

	currency(frm) {
		frm.trigger("set_exchange_rate");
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

frappe.ui.form.on("Cheque Entry Reference", {
	reference_name(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.reference_name) return;
		frappe.db.get_value(row.reference_doctype, row.reference_name, ["outstanding_amount", "due_date"]).then((r) => {
			frappe.model.set_value(cdt, cdn, {
				outstanding_amount: r.message.outstanding_amount,
				due_date: r.message.due_date,
				allocated_amount: row.allocated_amount || r.message.outstanding_amount,
			});
		});
	},
});
