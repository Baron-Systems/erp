// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Endorsed Cheques Company Liability"] = {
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
		{ fieldname: "as_on_date", label: __("As On Date"), fieldtype: "Date", default: frappe.datetime.get_today() },
	],
};
