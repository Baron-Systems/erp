# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque Installment Plan: returned cheques paid back in installments.

No interest and no fees: the installments add up exactly to the outstanding of
the returned cheques taken over. One currency per plan (the currency of the
customer receivable those cheques are on).

INS-01 Approve (submit)
    Dr  Cheque Installments Receivable (A6), one row per returned cheque (its dimension)
    Cr  Customer receivable, against each cheque's return journal
    Both at the value the debt carries in the ledger: no exchange difference.
    The cheques become Under Installment.

INS-07 Cancel: only while nothing at all happened on the plan; the journal is
    reversed and every cheque is back exactly as before.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, today

from erpnext.cheques.constants import (
	ACC_INSTALLMENTS_RECEIVABLE,
	CHEQUE_DIMENSION_DOCTYPE,
	INCOMING,
	PARTIALLY_SETTLED,
	RETURNED,
)
from erpnext.cheques.engine.accounts import get_account
from erpnext.cheques.engine.installments import (
	get_installment_cheques,
	get_plan_documents,
	refresh_plan,
)
from erpnext.cheques.engine.journal import ChequeJournal, cancel_journal_entry, get_account_currency
from erpnext.cheques.engine.ledger import (
	get_ledger_exchange_rate,
	get_return_debt,
	get_return_settlements,
)
from erpnext.cheques.engine.lifecycle import (
	apply_operation,
	lock_cheque,
	reverse_operation,
	snapshot,
	sync_outstanding,
	validate_is_latest,
)
from erpnext.cheques.engine.outstanding import ENGINE_RUNNING_FLAG
from erpnext.cheques.engine.precision import round_amount
from erpnext.cheques.engine.state_machine import (
	OP_CANCEL,
	OP_INSTALLMENT_PLAN,
	validate_operation_role,
)


class ChequeInstallmentPlan(Document):
	# begin: auto-generated types
	# end: auto-generated types

	def validate(self):
		if self.docstatus == 0:
			self.status = "Draft"
		self.validate_cheques()
		self.validate_installments()

	def before_submit(self):
		validate_operation_role(OP_INSTALLMENT_PLAN)

	def on_submit(self):
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			self.approve()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		refresh_plan(self.name)

	def on_cancel(self):
		validate_operation_role(OP_CANCEL)
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			self.cancel_plan()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		self.db_set("status", "Cancelled")

	# ------------------------------------------------------------------
	def validate_cheques(self):
		if not self.cheques:
			frappe.throw(_("Add the returned cheques to put under installment."))
		seen = set()
		accounts = set()
		for row in self.cheques:
			if row.cheque in seen:
				frappe.throw(_("Row #{0}: Cheque {1} is entered twice.").format(row.idx, row.cheque))
			seen.add(row.cheque)
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, row.cheque)
			if (
				cheque.company != self.company
				or cheque.direction != INCOMING
				or cheque.party_type != "Customer"
				or cheque.party != self.customer
			):
				frappe.throw(
					_("Row #{0}: Cheque {1} is not an incoming cheque of {2} in company {3}.").format(
						row.idx, row.cheque, self.customer, self.company
					)
				)
			if cheque.status not in (RETURNED, PARTIALLY_SETTLED):
				frappe.throw(
					_("Row #{0}: Only returned cheques can be put under installment; {1} is {2}.").format(
						row.idx, row.cheque, _(cheque.status)
					)
				)
			if cheque.is_installment_cheque:
				frappe.throw(
					_(
						"Row #{0}: {1} is a cheque of installment plan {2}; its debt is already in that plan."
					).format(row.idx, row.cheque, cheque.installment_plan)
				)
			accounts.add(cheque.party_account)
			ledger = get_return_debt(
				cheque.return_journal_entry, "Customer", self.customer, cheque.party_account
			)
			row.update(
				{
					"cheque_no": cheque.cheque_no,
					"return_journal_entry": cheque.return_journal_entry,
					"return_date": cheque.return_date,
					"account_currency": cheque.party_account_currency,
					"exchange_rate": get_ledger_exchange_rate(
						cheque.return_journal_entry, cheque.party_account, cheque.name
					),
				}
			)
			if self.docstatus == 0 or not row.outstanding_amount:
				row.outstanding_amount = ledger.outstanding
			if ledger.outstanding <= 0:
				frappe.throw(_("Row #{0}: Cheque {1} has nothing outstanding.").format(row.idx, row.cheque))

		if len(accounts) > 1:
			frappe.throw(
				_(
					"All cheques of a plan must be on the same customer receivable account (one currency per plan)."
				)
			)
		self.party_account = accounts.pop()
		self.currency = get_account_currency(self.party_account)
		self.installments_account = get_account(
			self.company, ACC_INSTALLMENTS_RECEIVABLE, currency=self.currency
		)
		self.total_amount = round_amount(sum(flt(r.outstanding_amount) for r in self.cheques), self.currency)

	def validate_installments(self):
		if not self.installments:
			frappe.throw(_("Add the installments."))
		for row in self.installments:
			row.currency = self.currency
			row.amount = round_amount(row.amount, self.currency)
			if row.amount <= 0:
				frappe.throw(_("Installment #{0}: Amount must be greater than zero.").format(row.idx))
			if self.docstatus == 0 and getdate(row.due_date) < getdate(self.posting_date):
				frappe.throw(_("Installment #{0}: Due Date is before the approval date.").format(row.idx))
		total = round_amount(sum(flt(r.amount) for r in self.installments), self.currency)
		if total != self.total_amount:
			frappe.throw(
				_(
					"The installments add up to {0} but the outstanding taken over is {1}. "
					"No interest or fees: they must be equal."
				).format(total, self.total_amount),
				title=_("Installments Do Not Match"),
			)
		if self.docstatus == 0:
			for row in self.installments:
				row.paid_amount = row.pending_amount = 0
				row.outstanding_amount = row.amount
				row.status = "Pending"

	# ------------------------------------------------------------------
	# INS-01
	# ------------------------------------------------------------------
	def approve(self):
		cheques = {}
		for row in self.cheques:
			cheque = lock_cheque(row.cheque)
			ledger = get_return_debt(
				cheque.return_journal_entry, "Customer", self.customer, cheque.party_account
			)
			if ledger.outstanding != round_amount(row.outstanding_amount, self.currency):
				frappe.throw(
					_(
						"Row #{0}: the outstanding of cheque {1} changed to {2} since the plan was saved. "
						"Save the plan again."
					).format(row.idx, row.cheque, ledger.outstanding)
				)
			row.previous_values = snapshot(cheque)
			row.db_set("previous_values", row.previous_values)
			cheques[row.name] = cheque

		journal = ChequeJournal(
			self.company,
			self.posting_date,
			self,
			_("[{0}] Installment plan for {1}").format(self.name, self.customer_name or self.customer),
			cheque_no=self.name,
			cheque_date=self.posting_date,
		)
		party = {"party_type": "Customer", "party": self.customer}
		for row in self.cheques:
			# the debt moves at the value it carries: same amount, same rate on both sides
			journal.add(
				self.installments_account,
				row.cheque,
				debit=row.outstanding_amount,
				exchange_rate=row.exchange_rate,
				**party,
			)
			journal.add(
				self.party_account,
				row.cheque,
				credit=row.outstanding_amount,
				exchange_rate=row.exchange_rate,
				reference_type="Journal Entry",
				reference_name=row.return_journal_entry,
				**party,
			)
		je = journal.post()
		self.db_set({"journal_entry": je.name, "status": "Active"})

		for row in self.cheques:
			apply_operation(
				cheques[row.name],
				OP_INSTALLMENT_PLAN,
				self,
				self.posting_date,
				values={"installment_plan": self.name, "outstanding_amount": 0},
				journal_entry=je.name,
				amount=row.outstanding_amount,
				remarks=_("Installment plan {0}").format(self.name),
			)

	# ------------------------------------------------------------------
	# INS-07
	# ------------------------------------------------------------------
	def cancel_plan(self):
		blockers = [frappe.get_desk_link(d.doctype, d.name) for d in get_plan_documents(self.name)]
		blockers += [frappe.get_desk_link("Cheque", c.name) for c in get_installment_cheques(self.name)]
		blockers += get_return_settlements(self.journal_entry) if self.journal_entry else []
		if blockers:
			frappe.throw(
				_(
					"Installment plan {0} cannot be cancelled: payments or cheques exist on it ({1}). "
					"Close it with a termination instead, or cancel those documents first."
				).format(self.name, ", ".join(blockers))
			)
		cheques = {row.name: lock_cheque(row.cheque) for row in self.cheques}
		for cheque in cheques.values():
			validate_is_latest(cheque, self)
		cancel_journal_entry(self.journal_entry)
		for row in self.cheques:
			cheque = reverse_operation(cheques[row.name], self, row.previous_values, today())
			sync_outstanding(cheque, today(), self)


@frappe.whitelist()
def get_returned_cheques(company: str, customer: str) -> list[dict]:
	"""Returned cheques of a customer that can be put under installment."""
	frappe.has_permission("Cheque", "read", throw=True)
	return frappe.get_all(
		"Cheque",
		filters={
			"company": company,
			"party_type": "Customer",
			"party": customer,
			"direction": INCOMING,
			"status": ("in", (RETURNED, PARTIALLY_SETTLED)),
			"is_installment_cheque": 0,
		},
		fields=[
			"name",
			"cheque_no",
			"outstanding_amount",
			"party_account",
			"party_account_currency",
			"return_date",
		],
		order_by="return_date asc",
	)
