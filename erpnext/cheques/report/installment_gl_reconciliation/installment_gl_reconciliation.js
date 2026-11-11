// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Installment GL Reconciliation"] = {
	filters: [
		{
			fieldname: "company",
			label: __("Company"),
			fieldtype: "Link",
			options: "Company",
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
		},
		{ fieldname: "customer", label: __("Customer"), fieldtype: "Link", options: "Customer" },
		{
			fieldname: "installment_plan",
			label: __("Installment Plan"),
			fieldtype: "Link",
			options: "Cheque Installment Plan",
			get_query: () => ({ filters: { docstatus: 1 } }),
		},
		{ fieldname: "only_differences", label: __("Only Plans with Differences"), fieldtype: "Check" },
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (["difference", "unexplained"].includes(column.fieldname) && data && data[column.fieldname]) {
			value = `<span style="color: var(--red-600)">${value}</span>`;
		}
		if (data && data.indent === 0 && column.fieldname === "row_type") {
			value = `<b>${value}</b>`;
		}
		return value;
	},
};
