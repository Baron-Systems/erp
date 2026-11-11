# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque clearing accounts (A1, A2, A7, L2, L1) against the General Ledger.

Every cheque must sit, at its face value, exactly on the accounts its status
implies and nowhere else. A row is a (cheque, account) pair; balances on those
accounts without a cheque dimension are listed separately. Read only.
"""

import frappe
from frappe import _

from erpnext.cheques.engine.reconciliation import get_clearing_differences


def execute(filters=None):
	filters = frappe._dict(filters or {})
	rows = get_clearing_differences(
		filters.company,
		cheque=filters.get("cheque"),
		only_differences=bool(filters.get("only_differences")),
	)
	for row in rows:
		row.status = _(row.status) if row.get("status") else None
		row.direction = _(row.direction) if row.get("direction") else None
		row.cause = _(row.cause) if row.cause else (_("Matches") if not row.difference else "")
	if filters.get("account"):
		rows = [r for r in rows if r.account == filters.account]
	return get_columns(), rows


def get_columns():
	def money(label, fieldname):
		return {
			"label": label,
			"fieldname": fieldname,
			"fieldtype": "Currency",
			"options": "currency",
			"width": 130,
		}

	return [
		{"label": _("Cheque"), "fieldname": "cheque", "fieldtype": "Link", "options": "Cheque", "width": 140},
		{"label": _("Cheque No"), "fieldname": "cheque_no", "fieldtype": "Data", "width": 100},
		{"label": _("Direction"), "fieldname": "direction", "fieldtype": "Data", "width": 80},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 140},
		{"label": _("Party Type"), "fieldname": "party_type", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Party"),
			"fieldname": "party",
			"fieldtype": "Dynamic Link",
			"options": "party_type",
			"width": 150,
		},
		{
			"label": _("Account"),
			"fieldname": "account",
			"fieldtype": "Link",
			"options": "Account",
			"width": 190,
		},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		money(_("Expected (by Status)"), "expected"),
		money(_("GL Balance"), "gl_balance"),
		money(_("Difference"), "difference"),
		{
			"label": _("GL Balance (Company Currency)"),
			"fieldname": "gl_base_balance",
			"fieldtype": "Currency",
			"width": 140,
		},
		{"label": _("Explanation"), "fieldname": "cause", "fieldtype": "Data", "width": 300},
	]
