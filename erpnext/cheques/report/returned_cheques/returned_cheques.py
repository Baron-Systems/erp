# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Returned cheques with their live outstanding from the Payment Ledger.

The outstanding column is computed from Payment Ledger Entry at run time, so it
includes payments matched against the return journal from anywhere in ERPNext
(Payment Entry, Payment Reconciliation), even before the hourly sync runs.
"""

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.cheques.engine.ledger import get_return_charges
from erpnext.cheques.engine.precision import currency_precision
from erpnext.cheques.engine.state_machine import OUTSTANDING_STATUSES


def execute(filters=None):
	filters = frappe._dict(filters or {})
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{"label": _("Cheque"), "fieldname": "name", "fieldtype": "Link", "options": "Cheque", "width": 150},
		{"label": _("Cheque No"), "fieldname": "cheque_no", "fieldtype": "Data", "width": 100},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 120},
		{"label": _("Party Type"), "fieldname": "party_type", "fieldtype": "Data", "hidden": 1},
		{
			"label": _("Party"),
			"fieldname": "party",
			"fieldtype": "Dynamic Link",
			"options": "party_type",
			"width": 160,
		},
		{"label": _("Return Date"), "fieldname": "return_date", "fieldtype": "Date", "width": 100},
		{
			"label": _("Return Reason"),
			"fieldname": "return_reason",
			"fieldtype": "Link",
			"options": "Cheque Return Reason",
			"width": 160,
		},
		{"label": _("Due Date"), "fieldname": "due_date", "fieldtype": "Date", "width": 100},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		{
			"label": _("Cheque Amount"),
			"fieldname": "amount",
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		},
		{
			"label": _("Account Currency"),
			"fieldname": "party_account_currency",
			"fieldtype": "Link",
			"options": "Currency",
			"width": 80,
		},
		{
			"label": _("Returned Debt"),
			"fieldname": "return_amount",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 120,
		},
		{
			"label": _("Paid"),
			"fieldname": "paid_amount",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 120,
		},
		{
			"label": _("Outstanding"),
			"fieldname": "outstanding",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 120,
		},
		{
			"label": _("Return Charges (This Return)"),
			"fieldname": "current_charges",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 120,
		},
		{
			"label": _("Previous Return Charges"),
			"fieldname": "previous_charges",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 120,
		},
		{
			"label": _("Charges Outstanding on Customer Account"),
			"fieldname": "charges_outstanding",
			"fieldtype": "Currency",
			"options": "party_account_currency",
			"width": 140,
		},
		{"label": _("Days Since Return"), "fieldname": "age", "fieldtype": "Int", "width": 90},
		{"label": _("Times Returned"), "fieldname": "returned_count", "fieldtype": "Int", "width": 80},
		{
			"label": _("Party Returned Cheques"),
			"fieldname": "party_returned",
			"fieldtype": "Int",
			"width": 100,
		},
		{
			"label": _("Return Journal"),
			"fieldname": "return_journal_entry",
			"fieldtype": "Link",
			"options": "Journal Entry",
			"width": 150,
		},
	]


def get_data(filters):
	conditions = {"company": filters.company, "return_journal_entry": ("is", "set")}
	for field in ("party_type", "party", "return_reason", "direction"):
		if filters.get(field):
			conditions[field] = filters.get(field)
	if filters.get("from_date") and filters.get("to_date"):
		conditions["return_date"] = ("between", [filters.from_date, filters.to_date])
	statuses = list(OUTSTANDING_STATUSES)
	if not filters.get("include_settled"):
		statuses = [s for s in statuses if s != "Settled"]
	conditions["status"] = ("in", statuses)

	rows = frappe.get_list(
		"Cheque",
		filters=conditions,
		fields=[
			"name",
			"cheque_no",
			"status",
			"party_type",
			"party",
			"return_date",
			"return_reason",
			"due_date",
			"currency",
			"amount",
			"party_account_currency",
			"return_amount",
			"returned_count",
			"return_journal_entry",
		],
		order_by="return_date asc, name asc",
	)
	if not rows:
		return []

	outstanding = get_ledger_outstanding([r.return_journal_entry for r in rows])
	party_counts = get_party_returned_counts(filters.company, {(r.party_type, r.party) for r in rows})
	today = frappe.utils.getdate()
	for row in rows:
		precision = currency_precision(row.party_account_currency)
		row.outstanding = flt(outstanding.get(row.return_journal_entry), precision)
		row.paid_amount = flt(row.return_amount - row.outstanding, precision)
		row.age = (today - frappe.utils.getdate(row.return_date)).days if row.return_date else None
		row.party_returned = party_counts.get((row.party_type, row.party), 0)
		add_charges(row, precision)
	return rows


def add_charges(row, precision):
	"""Every return charge on the cheque, the earlier returns kept apart. The charge
	of an installment cheque is a debt on the customer receivable (R2): its
	outstanding is shown separately because it is not part of the plan."""
	charges = get_return_charges(frappe.get_doc("Cheque", row.name))
	row.current_charges = flt(sum(c.amount for c in charges if c.is_current), precision)
	row.previous_charges = flt(sum(c.amount for c in charges if not c.is_current), precision)
	row.charges_outstanding = flt(sum(flt(c.outstanding) for c in charges if c.separate_debt), precision)


def get_ledger_outstanding(journals: list[str]) -> dict:
	ple = frappe.qb.DocType("Payment Ledger Entry")
	return dict(
		(
			frappe.qb.from_(ple)
			.select(ple.against_voucher_no, Sum(ple.amount_in_account_currency))
			.where(
				(ple.against_voucher_type == "Journal Entry")
				& (ple.against_voucher_no.isin(journals))
				& (ple.delinked == 0)
			)
			.groupby(ple.against_voucher_no)
		).run()
	)


def get_party_returned_counts(company: str, parties: set) -> dict:
	"""Total number of returns (all time) per party."""
	cheque = frappe.qb.DocType("Cheque")
	rows = (
		frappe.qb.from_(cheque)
		.select(cheque.party_type, cheque.party, Sum(cheque.returned_count))
		.where(
			(cheque.company == company)
			& (cheque.returned_count > 0)
			& (cheque.party.isin([p[1] for p in parties]))
		)
		.groupby(cheque.party_type, cheque.party)
	).run()
	return {(party_type, party): int(count or 0) for party_type, party, count in rows}
