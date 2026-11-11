# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _

from erpnext.cheques.constants import FINAL_STATUSES


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"label": _("Cheque"), "fieldname": "name", "fieldtype": "Link", "options": "Cheque", "width": 150},
		{"label": _("Cheque No"), "fieldname": "cheque_no", "fieldtype": "Data", "width": 100},
		{"label": _("Direction"), "fieldname": "direction", "fieldtype": "Data", "width": 90},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 130},
		{"label": _("Location"), "fieldname": "location", "fieldtype": "Data", "width": 80},
		{"label": _("Party Type"), "fieldname": "party_type", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Party"),
			"fieldname": "party",
			"fieldtype": "Dynamic Link",
			"options": "party_type",
			"width": 160,
		},
		{
			"label": _("Drawee Bank"),
			"fieldname": "bank",
			"fieldtype": "Link",
			"options": "Bank",
			"width": 120,
		},
		{"label": _("Drawer"), "fieldname": "drawer_name", "fieldtype": "Data", "width": 120},
		{"label": _("Due Date"), "fieldname": "due_date", "fieldtype": "Date", "width": 100},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		{
			"label": _("Amount"),
			"fieldname": "amount",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Amount (Company Currency)"),
			"fieldname": "base_amount",
			"fieldtype": "Currency",
			"options": "company_currency",
			"width": 140,
		},
		{"label": _("Company Currency"), "fieldname": "company_currency", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Company Bank Account"),
			"fieldname": "company_bank_account",
			"fieldtype": "Link",
			"options": "Bank Account",
			"width": 150,
		},
		{"label": _("Received / Issued"), "fieldname": "receipt_date", "fieldtype": "Date", "width": 100},
		{"label": _("Deposited"), "fieldname": "deposit_date", "fieldtype": "Date", "width": 100},
		{"label": _("Collected"), "fieldname": "collection_date", "fieldtype": "Date", "width": 100},
		{"label": _("Returned"), "fieldname": "return_date", "fieldtype": "Date", "width": 100},
	]


def get_data(filters):
	conditions = {"company": filters.company}
	for field in ("direction", "party_type", "party", "company_bank_account", "currency", "bank"):
		if filters.get(field):
			conditions[field] = filters.get(field)
	if filters.get("status"):
		conditions["status"] = ("in", filters.status) if isinstance(filters.status, list) else filters.status
	elif filters.get("open_only"):
		conditions["status"] = ("not in", list(FINAL_STATUSES))
	if filters.get("from_due_date") and filters.get("to_due_date"):
		conditions["due_date"] = ("between", [filters.from_due_date, filters.to_due_date])
	elif filters.get("from_due_date"):
		conditions["due_date"] = (">=", filters.from_due_date)
	elif filters.get("to_due_date"):
		conditions["due_date"] = ("<=", filters.to_due_date)

	company_currency = frappe.get_cached_value("Company", filters.company, "default_currency")
	rows = frappe.get_list(
		"Cheque",
		filters=conditions,
		fields=[
			"name",
			"cheque_no",
			"direction",
			"status",
			"location",
			"party_type",
			"party",
			"bank",
			"drawer_name",
			"due_date",
			"currency",
			"amount",
			"base_amount",
			"company_bank_account",
			"receipt_date",
			"issue_date",
			"deposit_date",
			"collection_date",
			"return_date",
		],
		order_by="due_date asc, name asc",
	)
	for row in rows:
		row.company_currency = company_currency
		if row.direction == "Outgoing":
			row.receipt_date = row.issue_date
	return rows
