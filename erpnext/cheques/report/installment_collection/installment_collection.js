// Copyright (c) 2026, AL Baron Systems and contributors
// For license information, please see license.txt

frappe.query_reports["Installment Collection"] = {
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
		{ fieldname: "from_date", label: __("From Due Date"), fieldtype: "Date" },
		{ fieldname: "to_date", label: __("To Due Date"), fieldtype: "Date" },
		{
			fieldname: "status",
			label: __("Installment Status"),
			fieldtype: "Select",
			options: "\nOverdue\nPending\nPartially Paid\nPending Cheque\nPaid\nTransferred\nWritten Off",
		},
		{ fieldname: "include_closed", label: __("Include Completed and Closed Plans"), fieldtype: "Check" },
	],
	formatter(value, row, column, data, default_formatter) {
		value = default_formatter(value, row, column, data);
		if (!data) return value;
		if (column.fieldname === "overdue_amount" && data.overdue_amount) {
			value = `<span style="color: var(--red-600)">${value}</span>`;
		}
		if (data.indent === 0 && ["plan", "status"].includes(column.fieldname)) {
			value = `<b>${value}</b>`;
		}
		return value;
	},
};
