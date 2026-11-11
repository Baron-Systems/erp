// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Cheque Clearing Reconciliation"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "cheque", label: __("Cheque"), fieldtype: "Link", options: "Cheque" },
		{ fieldname: "account", label: __("Account"), fieldtype: "Link", options: "Account" },
		{ fieldname: "only_differences", label: __("Only Differences"), fieldtype: "Check", default: 1 },
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (column.fieldname === "difference" && data && data.difference) {
			value = `<span style="color: var(--red-600)">${value}</span>`;
		}
		return value;
	},
};
