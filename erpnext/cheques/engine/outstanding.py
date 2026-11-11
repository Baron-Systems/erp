# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Keep the outstanding of returned cheques in step with the Payment Ledger.

A returned cheque's debt is its return Journal Entry, so anything matched
against that journal reduces it, whether it was posted by the Cheques module, a
Payment Entry or Payment Reconciliation. Three things keep the cheque in sync:

1. the engine syncs every cheque it touches;
2. a Payment Ledger Entry hook queues affected cheques and syncs them right
   before the transaction commits (so it reads the final ledger state);
3. an hourly job re-checks every open returned cheque (delinking done with a
   plain SQL update fires no hook).
"""

import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.cheques.engine.lifecycle import lock_cheque, sync_outstanding
from erpnext.cheques.engine.precision import currency_precision
from erpnext.cheques.engine.state_machine import OUTSTANDING_STATUSES

ENGINE_RUNNING_FLAG = "in_cheque_engine"
_PENDING_KEY = "cheques_pending_outstanding_sync"


def on_payment_ledger_entry_submit(doc, method=None):
	if frappe.flags.get(ENGINE_RUNNING_FLAG):
		return  # the engine syncs its own cheques at the end of the operation
	if doc.against_voucher_type != "Journal Entry" or not doc.against_voucher_no:
		return
	cheque = frappe.db.get_value(
		"Cheque", {"return_journal_entry": doc.against_voucher_no}, ["name", "installment_plan"], as_dict=True
	)
	plan = frappe.db.get_value("Cheque Installment Plan", {"journal_entry": doc.against_voucher_no}, "name")
	if not cheque and not plan:
		return

	pending = frappe.flags.get(_PENDING_KEY)
	if pending is None:
		pending = frappe.flags[_PENDING_KEY] = set()
		frappe.db.before_commit.add(sync_pending_cheques)
	if cheque:
		pending.add(("Cheque", cheque.name))
		plan = plan or cheque.installment_plan
	if plan:
		pending.add(("Cheque Installment Plan", plan))


def sync_pending_cheques():
	pending = frappe.flags.pop(_PENDING_KEY, None) or set()
	# cheques first: a plan reads the state of its installment cheques
	for doctype, name in sorted(pending):
		if doctype == "Cheque":
			_safe_sync(name)
	for doctype, name in sorted(pending):
		if doctype == "Cheque Installment Plan":
			_safe_refresh_plan(name)


def _safe_refresh_plan(name: str):
	from erpnext.cheques.engine.installments import refresh_plan

	save_point = "cheque_plan_refresh"
	frappe.db.savepoint(save_point)
	try:
		refresh_plan(name)
	except Exception:
		frappe.db.rollback(save_point=save_point)
		frappe.log_error(
			title=f"Installment plan refresh failed: {name}", reference_doctype="Cheque Installment Plan"
		)
	else:
		frappe.db.release_savepoint(save_point)


def refresh_open_plans():
	"""Hourly: overdue installments and payments matched outside the module."""
	for name in frappe.get_all(
		"Cheque Installment Plan",
		filters={"docstatus": 1, "status": ("in", ("Active", "Overdue", "Completed"))},
		pluck="name",
	):
		_safe_refresh_plan(name)


def _safe_sync(name: str):
	"""A sync problem must never block a payment; log it for the hourly job instead."""
	save_point = "cheque_outstanding_sync"
	frappe.db.savepoint(save_point)
	try:
		sync_outstanding(lock_cheque(name))
	except Exception:
		frappe.db.rollback(save_point=save_point)
		frappe.log_error(title=f"Cheque outstanding sync failed: {name}", reference_doctype="Cheque")
	else:
		frappe.db.release_savepoint(save_point)


def sync_all_returned_cheques():
	"""Hourly job: resync every returned cheque whose stored outstanding differs from the ledger."""
	cheques = frappe.get_all(
		"Cheque",
		filters={"status": ("in", OUTSTANDING_STATUSES), "return_journal_entry": ("is", "set")},
		fields=["name", "return_journal_entry", "outstanding_amount", "party_account_currency"],
	)
	if not cheques:
		return

	ple = frappe.qb.DocType("Payment Ledger Entry")
	ledger = dict(
		(
			frappe.qb.from_(ple)
			.select(ple.against_voucher_no, Sum(ple.amount_in_account_currency))
			.where(
				(ple.against_voucher_type == "Journal Entry")
				& (ple.against_voucher_no.isin([c.return_journal_entry for c in cheques]))
				& (ple.delinked == 0)
			)
			.groupby(ple.against_voucher_no)
		).run()
	)
	for cheque in cheques:
		precision = currency_precision(cheque.party_account_currency)
		if flt(ledger.get(cheque.return_journal_entry), precision) != flt(
			cheque.outstanding_amount, precision
		):
			_safe_sync(cheque.name)
