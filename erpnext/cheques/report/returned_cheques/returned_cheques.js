// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Returned Cheques"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "direction", label: __("Direction"), fieldtype: "Select", options: "\nIncoming\nOutgoing", default: "Incoming" },
		{ fieldname: "from_date", label: __("From Return Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Return Date"), fieldtype: "Date" },
		{ fieldname: "party_type", label: __("Party Type"), fieldtype: "Link", options: "Party Type", default: "Customer" },
		{
			fieldname: "party",
			label: __("Party"),
			fieldtype: "Dynamic Link",
			get_options: () => frappe.query_report.get_filter_value("party_type"),
		},
		{ fieldname: "return_reason", label: __("Return Reason"), fieldtype: "Link", options: "Cheque Return Reason" },
		{ fieldname: "include_settled", label: __("Include Settled"), fieldtype: "Check" },
	],
};
