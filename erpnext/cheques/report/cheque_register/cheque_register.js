// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Cheque Register"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "direction", label: __("Direction"), fieldtype: "Select", options: "\nIncoming\nOutgoing" },
		{
			fieldname: "status",
			label: __("Status"),
			fieldtype: "MultiSelectList",
			get_data: (txt) =>
				[
					"In Safe",
					"Deposited",
					"Collected",
					"Returned",
					"Partially Settled",
					"Settled",
					"Under Installment",
					"Replaced",
					"Settled by Asset",
					"Written Off",
					"Endorsed (With Recourse)",
					"Endorsed (Without Recourse)",
					"Endorsement Cleared",
					"Endorsed Returned",
					"Endorsed Dishonoured",
					"Cancelled",
					"Issued",
					"Cleared",
				]
					.filter((s) => !txt || s.toLowerCase().includes(txt.toLowerCase()))
					.map((s) => ({ value: s, description: "" })),
		},
		{ fieldname: "open_only", label: __("Open Cheques Only"), fieldtype: "Check" },
		{ fieldname: "from_due_date", label: __("From Due Date"), fieldtype: "Date" },
		{ fieldname: "to_due_date", label: __("To Due Date"), fieldtype: "Date" },
		{ fieldname: "party_type", label: __("Party Type"), fieldtype: "Link", options: "Party Type" },
		{
			fieldname: "party",
			label: __("Party"),
			fieldtype: "Dynamic Link",
			get_options: () => frappe.query_report.get_filter_value("party_type"),
		},
		{
			fieldname: "company_bank_account",
			label: __("Company Bank Account"),
			fieldtype: "Link",
			options: "Bank Account",
		},
		{ fieldname: "bank", label: __("Drawee Bank"), fieldtype: "Link", options: "Bank" },
		{ fieldname: "currency", label: __("Currency"), fieldtype: "Link", options: "Currency" },
	],
};
