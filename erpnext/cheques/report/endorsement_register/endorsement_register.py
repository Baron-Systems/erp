# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Every cheque endorsed to a supplier, with or without recourse."""

import frappe
from frappe import _

from erpnext.cheques.engine.ledger import get_return_debt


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
		{"label": _("Endorsement Type"), "fieldname": "endorsement_type", "fieldtype": "Data", "width": 130},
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
			"label": _("Amount"),
			"fieldname": "amount",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Accepted (Without Recourse)"),
			"fieldname": "endorsement_accepted_amount",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 160},
		{
			"label": _("Confirmed On"),
			"fieldname": "endorsement_confirmation_date",
			"fieldtype": "Date",
			"width": 100,
		},
		{
			"label": _("Owed to Endorsee"),
			"fieldname": "owed_to_endorsee",
			"fieldtype": "Float",
			"width": 120,
		},
		{
			"label": _("Endorsement Journal"),
			"fieldname": "endorsement_journal_entry",
			"fieldtype": "Link",
			"options": "Journal Entry",
			"width": 150,
		},
	]


def get_data(filters):
	conditions = {"company": filters.company, "endorsement_type": ("is", "set")}
	for field in ("endorsee", "endorsement_type", "status", "party"):
		if filters.get(field):
			conditions[field] = filters.get(field)
	if filters.get("from_date") and filters.get("to_date"):
		conditions["endorsement_date"] = ("between", [filters.from_date, filters.to_date])

	rows = frappe.get_list(
		"Cheque",
		filters=conditions,
		fields=[
			"name",
			"cheque_no",
			"party",
			"endorsee",
			"endorsee_account",
			"endorsement_type",
			"endorsement_date",
			"due_date",
			"currency",
			"amount",
			"endorsement_accepted_amount",
			"status",
			"endorsement_confirmation_date",
			"endorsement_journal_entry",
			"endorsee_debt_journal_entry",
		],
		order_by="endorsement_date desc, name desc",
	)
	for row in rows:
		# a cheque the endorsee returned: what is still to be paid back to it
		row.owed_to_endorsee = (
			get_return_debt(
				row.endorsee_debt_journal_entry, "Supplier", row.endorsee, row.endorsee_account
			).outstanding
			if row.endorsee_debt_journal_entry
			else 0
		)
	return rows
