# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Installments receivable (A6) against the General Ledger.

Per plan: the open debt from the Payment Ledger (what the plan says is owed),
the GL balance on the cheque dimensions, and the credits matched from outside
the module that carry no cheque dimension (one row per voucher). Read only:
nothing is corrected automatically.
"""

import frappe
from frappe import _

from erpnext.cheques.engine.installments import PLAN
from erpnext.cheques.engine.reconciliation import get_plan_gl_reconciliation, get_unlinked_a6_balances

ROW_PLAN = "Plan"
ROW_CHEQUE = "Cheque"
ROW_EXTERNAL = "External Credit"
ROW_UNLINKED = "Not Linked to a Plan"


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	def money(label, fieldname, width=130):
		return {
			"label": label,
			"fieldname": fieldname,
			"fieldtype": "Currency",
			"options": "currency",
			"width": width,
		}

	return [
		{"label": _("Plan"), "fieldname": "plan", "fieldtype": "Link", "options": PLAN, "width": 170},
		{"label": _("Row"), "fieldname": "row_type", "fieldtype": "Data", "width": 130},
		{"label": _("Cheque"), "fieldname": "cheque", "fieldtype": "Link", "options": "Cheque", "width": 140},
		{"label": _("Voucher Type"), "fieldname": "voucher_type", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Voucher"),
			"fieldname": "voucher_no",
			"fieldtype": "Dynamic Link",
			"options": "voucher_type",
			"width": 160,
		},
		{"label": _("Date"), "fieldname": "posting_date", "fieldtype": "Date", "width": 95},
		{
			"label": _("Customer"),
			"fieldname": "customer",
			"fieldtype": "Link",
			"options": "Customer",
			"width": 150,
		},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 90},
		{
			"label": _("Account"),
			"fieldname": "account",
			"fieldtype": "Link",
			"options": "Account",
			"width": 170,
		},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		money(_("Open Debt (Payment Ledger)"), "ple_open", 150),
		money(_("GL Balance on Cheque Dimension"), "gl_balance", 150),
		money(_("External Credits without Dimension"), "external", 150),
		money(_("GL - Payment Ledger"), "difference"),
		money(_("Unexplained"), "unexplained"),
		{"label": _("Explanation"), "fieldname": "remarks", "fieldtype": "Data", "width": 320},
	]


def get_data(filters):
	plan_filters = {"company": filters.company, "docstatus": 1}
	for field in ("customer",):
		if filters.get(field):
			plan_filters[field] = filters.get(field)
	if filters.get("installment_plan"):
		plan_filters["name"] = filters.installment_plan
	data = []
	for name in frappe.get_list(
		PLAN, filters=plan_filters, pluck="name", order_by="posting_date asc, name asc"
	):
		r = get_plan_gl_reconciliation(frappe.get_doc(PLAN, name))
		if filters.get("only_differences") and not (r.difference or r.unexplained):
			continue
		data.append(
			{
				"indent": 0,
				"plan": r.plan,
				"row_type": _(ROW_PLAN),
				"customer": r.customer,
				"status": _(r.status),
				"account": r.account,
				"currency": r.currency,
				"ple_open": r.ple_open,
				"gl_balance": r.gl_balance,
				"external": r.external,
				"difference": r.difference,
				"unexplained": r.unexplained,
				"remarks": _plan_remarks(r),
			}
		)
		for c in r.cheques:
			data.append(
				{
					"indent": 1,
					"plan": r.plan,
					"row_type": _(ROW_CHEQUE) + f" ({_(c.role)})",
					"cheque": c.cheque,
					"currency": r.currency,
					"ple_open": c.ple_open,
					"gl_balance": c.gl_balance,
					"difference": c.difference,
					"remarks": _(
						"External credits allocated to this cheque's debt (R3) are not on its dimension in GL"
					)
					if c.difference
					else "",
				}
			)
		for e in r.external_rows:
			data.append(
				{
					"indent": 1,
					"plan": r.plan,
					"row_type": _(ROW_EXTERNAL),
					"voucher_type": e.voucher_type,
					"voucher_no": e.voucher_no,
					"posting_date": e.posting_date,
					"currency": r.currency,
					"external": e.amount,
					"remarks": _("Against {0}; no cheque dimension, not distributed in GL").format(
						e.debt_journal_entry
					),
				}
			)

	if not filters.get("installment_plan"):
		for u in get_unlinked_a6_balances(filters.company, filters.get("customer")):
			data.append(
				{
					"indent": 0,
					"row_type": _(ROW_UNLINKED),
					"customer": u.customer,
					"account": u.account,
					"currency": u.currency,
					"gl_balance": u.amount,
					"unexplained": u.amount,
					"remarks": _("Balance on the installments account that no plan explains"),
				}
			)
	return data


def _plan_remarks(r) -> str:
	if r.unexplained:
		return _("Difference not explained by external credits: review the ledger")
	if r.external:
		return _("Plan reconciled through the Payment Ledger; GL keeps {0} on the cheque dimensions").format(
			-r.external
		)
	return _("Reconciled")
