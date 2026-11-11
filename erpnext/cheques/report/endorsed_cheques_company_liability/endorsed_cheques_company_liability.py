# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheques endorsed with recourse that the company is still liable for.

The liability of each cheque is read from the ledger (Endorsed Cheques Liability,
L2, through the cheque dimension), so the report total always equals the L2
balance. Cheques past due by more than the confirmation period are flagged.
"""

import frappe
from frappe import _
from frappe.utils import add_days, date_diff, getdate

from erpnext.cheques.constants import ACC_ENDORSED_WR_LIABILITY, ENDORSED_WR
from erpnext.cheques.engine.accounts import get_account, get_settings
from erpnext.cheques.engine.ledger import get_gl_balance


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"label": _("Cheque"), "fieldname": "name", "fieldtype": "Link", "options": "Cheque", "width": 150},
		{"label": _("Cheque No"), "fieldname": "cheque_no", "fieldtype": "Data", "width": 100},
		{
			"label": _("Customer"),
			"fieldname": "party",
			"fieldtype": "Link",
			"options": "Customer",
			"width": 150,
		},
		{
			"label": _("Endorsee"),
			"fieldname": "endorsee",
			"fieldtype": "Link",
			"options": "Supplier",
			"width": 150,
		},
		{"label": _("Endorsed On"), "fieldname": "endorsement_date", "fieldtype": "Date", "width": 100},
		{"label": _("Due Date"), "fieldname": "due_date", "fieldtype": "Date", "width": 100},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		{
			"label": _("Liability"),
			"fieldname": "liability",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Liability (Company Currency)"),
			"fieldname": "base_liability",
			"fieldtype": "Currency",
			"options": "company_currency",
			"width": 140,
		},
		{"label": _("Company Currency"), "fieldname": "company_currency", "fieldtype": "Data", "hidden": 1},
		{"label": _("Days Past Due"), "fieldname": "days_past_due", "fieldtype": "Int", "width": 90},
		{"label": _("Confirmation Overdue"), "fieldname": "overdue", "fieldtype": "Check", "width": 90},
	]


def get_data(filters):
	conditions = {"company": filters.company, "status": ENDORSED_WR}
	if filters.get("endorsee"):
		conditions["endorsee"] = filters.endorsee
	rows = frappe.get_list(
		"Cheque",
		filters=conditions,
		fields=["name", "cheque_no", "party", "endorsee", "endorsement_date", "due_date", "currency"],
		order_by="due_date asc, name asc",
	)
	if not rows:
		return []

	company_currency = frappe.get_cached_value("Company", filters.company, "default_currency")
	grace = get_settings(filters.company).endorsement_confirmation_days or 0
	today = getdate(filters.get("as_on_date"))
	for row in rows:
		balance = get_gl_balance(
			row.name, get_account(filters.company, ACC_ENDORSED_WR_LIABILITY, currency=row.currency)
		)
		row.liability = -balance.amount
		row.base_liability = -balance.base_amount
		row.company_currency = company_currency
		row.days_past_due = max(date_diff(today, row.due_date), 0)
		row.overdue = int(today > getdate(add_days(row.due_date, grace)))
	return rows
