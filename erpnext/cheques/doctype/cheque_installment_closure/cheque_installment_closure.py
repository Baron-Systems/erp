# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque Installment Closure: end a plan that will not be paid as agreed.

Only once no installment cheque is pending (R6). Every open debt of the plan on
A6 is closed at the value it carries (no exchange difference), one journal per
cheque so each keeps its own debt document:

INS-05 Terminate     Dr Customer receivable (dimension = the cheque)   Cr A6
                     original cheque -> Returned with its remaining share;
                     a bounced installment cheque -> an ordinary returned cheque
                     on the customer receivable.
INS-06 Write Off     Dr E2 (company currency)                          Cr A6
                     Accounts Manager; cheques -> Written Off.

Original cheques whose share is fully paid are settled. Cancelling the closure
(LIFO) restores every cheque and the plan exactly.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, today

from erpnext.cheques.constants import ACC_WRITE_OFF, UNDER_INSTALLMENT
from erpnext.cheques.engine.accounts import get_account
from erpnext.cheques.engine.installments import (
	PLAN,
	get_open_debts,
	get_plan_position,
	refresh_plan,
	validate_latest_plan_document,
	validate_plan_open,
)
from erpnext.cheques.engine.journal import ChequeJournal, cancel_journal_entry
from erpnext.cheques.engine.ledger import get_return_settlements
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
	OP_INSTALLMENT_TERMINATE,
	OP_INSTALLMENT_WRITE_OFF,
	OP_MARK_SETTLED,
	validate_operation_role,
)

TERMINATE = "Terminate"
WRITE_OFF = "Write Off"


class ChequeInstallmentClosure(Document):
	# begin: auto-generated types
	# end: auto-generated types

	@property
	def operation(self):
		return OP_INSTALLMENT_TERMINATE if self.closure_type == TERMINATE else OP_INSTALLMENT_WRITE_OFF

	def validate(self):
		plan = frappe.get_doc(PLAN, self.installment_plan)
		validate_plan_open(plan, _(self.closure_type))
		self.company, self.currency = plan.company, plan.currency
		position = get_plan_position(plan)
		if position.pending:
			frappe.throw(
				_(
					"Installment cheques for {0} are still pending. Wait until they are collected or returned."
				).format(position.pending),
				title=_("Pending Cheques"),
			)
		if not (self.reason or "").strip():
			frappe.throw(_("Reason is required."))
		self.set("items", [])
		for debt in get_open_debts(plan):
			if debt.amount > 0:
				self.append(
					"items",
					{
						"cheque": debt.cheque,
						"debt_journal_entry": debt.journal_entry,
						"amount": debt.amount,
						"currency": plan.currency,
					},
				)
		self.total_amount = round_amount(sum(flt(i.amount) for i in self.items), plan.currency)
		if self.closure_type == WRITE_OFF:
			get_account(self.company, ACC_WRITE_OFF)

	def before_submit(self):
		validate_operation_role(self.operation)

	def on_submit(self):
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			frappe.db.get_value(PLAN, self.installment_plan, "name", for_update=True)
			self.close()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		refresh_plan(self.installment_plan, self)

	def on_cancel(self):
		validate_operation_role(OP_CANCEL)
		validate_latest_plan_document(self.installment_plan, self)
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			self.reopen()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		refresh_plan(self.installment_plan, self)

	# ------------------------------------------------------------------
	def close(self):
		plan = frappe.get_doc(PLAN, self.installment_plan)
		debts = {(d.journal_entry, d.cheque): d for d in get_open_debts(plan)}
		touched = set()
		for item in self.items:
			debt = debts.get((item.debt_journal_entry, item.cheque))
			if not debt or round_amount(debt.amount, plan.currency) != round_amount(
				item.amount, plan.currency
			):
				frappe.throw(_("The plan changed since this document was saved. Save it again."))
			cheque = lock_cheque(item.cheque)
			item.previous_values = snapshot(cheque)
			je = self.post_debt(plan, debt)
			original = cheque.status == UNDER_INSTALLMENT
			values = {"outstanding_amount": 0}
			if self.closure_type == TERMINATE:
				values = {
					"return_journal_entry": je.name,
					"return_date": self.posting_date,
					"return_amount": debt.amount,
					"outstanding_amount": debt.amount,
					"party_account": plan.party_account,
					"party_account_currency": plan.currency,
				}
			apply_operation(
				cheque,
				self.operation,
				self,
				self.posting_date,
				values=values,
				journal_entry=je.name,
				amount=debt.amount,
				remarks=_("{0} of installment plan {1} ({2}): {3}").format(
					_(self.closure_type),
					plan.name,
					_("original cheque") if original else _("installment cheque"),
					self.reason,
				),
			)
			item.db_set(
				{
					"previous_values": item.previous_values,
					"journal_entry": je.name,
					"to_status": cheque.status,
				}
			)
			touched.add(item.cheque)

		# originals whose share is fully paid
		for row in plan.cheques:
			if row.cheque in touched:
				continue
			cheque = lock_cheque(row.cheque)
			if cheque.status != UNDER_INSTALLMENT:
				continue
			previous = snapshot(cheque)
			apply_operation(cheque, OP_MARK_SETTLED, self, self.posting_date, remarks=_("Share fully paid"))
			self.append(
				"items",
				{
					"cheque": row.cheque,
					"amount": 0,
					"currency": plan.currency,
					"to_status": cheque.status,
					"previous_values": previous,
				},
			)
			self.items[-1].db_insert()

	def post_debt(self, plan, debt):
		journal = ChequeJournal(
			self.company,
			self.posting_date,
			self,
			_("[{0}] {1} installment plan {2}, cheque {3}").format(
				self.name, _(self.closure_type), plan.name, debt.cheque
			),
		)
		journal.add(
			plan.installments_account,
			debt.cheque,
			credit=debt.amount,
			exchange_rate=debt.exchange_rate,
			party_type="Customer",
			party=plan.customer,
			reference_type="Journal Entry",
			reference_name=debt.journal_entry,
		)
		if self.closure_type == TERMINATE:
			journal.add(
				plan.party_account,
				debt.cheque,
				debit=debt.amount,
				exchange_rate=debt.exchange_rate,
				party_type="Customer",
				party=plan.customer,
			)
		else:
			journal.add(
				get_account(self.company, ACC_WRITE_OFF),
				debt.cheque,
				debit=round_amount(
					flt(debt.amount) * flt(debt.exchange_rate),
					frappe.get_cached_value("Company", self.company, "default_currency"),
				),
				remark=_("Installment plan written off"),
			)
		return journal.post()

	def reopen(self):
		cheques = {item.name: lock_cheque(item.cheque) for item in self.items}
		for item in self.items:
			validate_is_latest(cheques[item.name], self)
			if item.journal_entry and self.closure_type == TERMINATE:
				settlements = get_return_settlements(item.journal_entry)
				if settlements:
					frappe.throw(
						_("Payments are matched against {0} ({1}). Cancel or unreconcile them first.").format(
							item.journal_entry, ", ".join(settlements)
						)
					)
		for item in self.items:
			if item.journal_entry:
				cancel_journal_entry(item.journal_entry)
		for item in reversed(self.items):
			cheque = reverse_operation(cheques[item.name], self, item.previous_values, today())
			sync_outstanding(cheque, today(), self)
