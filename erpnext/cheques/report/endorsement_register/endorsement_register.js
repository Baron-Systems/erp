// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Endorsement Register"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "endorsee", label: __("Endorsee"), fieldtype: "Link", options: "Supplier" },
		{
			fieldname: "endorsement_type",
			label: __("Endorsement Type"),
			fieldtype: "Select",
			options: "\nWith Recourse\nWithout Recourse",
		},
		{ fieldname: "party", label: __("Customer"), fieldtype: "Link", options: "Customer" },
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date" },
	],
};
