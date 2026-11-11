# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque Installment Payment: cash / bank money paid on an installment plan.

INS-02  Dr Cash / Bank (plan currency, rate of the day)
        Cr A6 against the open debts of the plan: bounced installment cheques
           first, then the approval journal (R3), each at the rate it was booked at
        + exchange difference
A payment can never exceed what is outstanding (pending cheques excluded).

INS-08  Cancel: only the latest document of the plan (LIFO); the installments it
        paid open again automatically (the schedule is derived from the ledger).
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from erpnext.cheques.engine.installments import (
	PLAN,
	allocate_credit,
	get_plan_position,
	refresh_plan,
	validate_latest_plan_document,
	validate_plan_not_closed,
	validate_plan_open,
)
from erpnext.cheques.engine.journal import ChequeJournal, cancel_journal_entry
from erpnext.cheques.engine.outstanding import ENGINE_RUNNING_FLAG
from erpnext.cheques.engine.precision import round_amount
from erpnext.cheques.engine.state_machine import OP_CANCEL, OP_SETTLE, validate_operation_role
from erpnext.setup.utils import get_exchange_rate


class ChequeInstallmentPayment(Document):
	# begin: auto-generated types
	# end: auto-generated types

	def validate(self):
		plan = frappe.get_doc(PLAN, self.installment_plan)
		validate_plan_open(plan, _("a payment"))
		self.company, self.customer, self.currency = plan.company, plan.customer, plan.currency
		self.validate_paid_to()
		company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		if self.currency == company_currency:
			self.exchange_rate = 1
		elif not flt(self.exchange_rate):
			self.exchange_rate = get_exchange_rate(self.currency, company_currency, self.posting_date)
		self.amount = round_amount(self.amount, self.currency)
		if self.amount <= 0:
			frappe.throw(_("Amount must be greater than zero."))
		position = get_plan_position(plan)
		if self.amount > position.open:
			frappe.throw(
				_("{0} is more than the outstanding {1} of the plan (pending cheques {2} excluded).").format(
					self.amount, position.open, position.pending
				),
				title=_("Overpayment"),
			)

	def validate_paid_to(self):
		account = frappe.get_cached_value(
			"Account",
			self.paid_to,
			["company", "account_type", "account_currency", "is_group", "disabled"],
			as_dict=True,
		)
		if (
			not account
			or account.company != self.company
			or account.account_type not in ("Cash", "Bank")
			or account.is_group
			or account.disabled
		):
			frappe.throw(
				_("Cash / Bank Account must be an enabled Cash or Bank account of {0}.").format(self.company)
			)
		if account.account_currency != self.currency:
			frappe.throw(
				_("One currency per plan: the Cash / Bank Account must be in {0}.").format(self.currency),
				title=_("Currency"),
			)

	def before_submit(self):
		validate_operation_role(OP_SETTLE)

	def on_submit(self):
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			frappe.db.get_value(PLAN, self.installment_plan, "name", for_update=True)
			plan = frappe.get_doc(PLAN, self.installment_plan)
			validate_plan_open(plan, _("a payment"))
			rows = allocate_credit(plan, self.amount)  # re-checked under lock

			journal = ChequeJournal(
				self.company,
				self.posting_date,
				self,
				_("[{0}] Installment payment, plan {1}").format(self.name, plan.name),
			)
			journal.add(self.paid_to, rows[0].cheque, debit=self.amount, exchange_rate=self.exchange_rate)
			for row in rows:
				journal.add(
					plan.installments_account,
					row.cheque,
					credit=row.amount,
					exchange_rate=row.exchange_rate,
					party_type="Customer",
					party=plan.customer,
					reference_type="Journal Entry",
					reference_name=row.journal_entry,
				)
			journal.add_exchange_difference(rows[0].cheque, {r.cheque for r in rows})
			je = journal.post()
			self.db_set("journal_entry", je.name)
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		self.after_change()

	def on_cancel(self):
		validate_operation_role(OP_CANCEL)
		validate_plan_not_closed(self.installment_plan)
		validate_latest_plan_document(self.installment_plan, self)
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			cancel_journal_entry(self.journal_entry)
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		self.after_change()

	def after_change(self):
		"""Bounced installment cheques paid by this document follow their ledger."""
		from erpnext.cheques.engine.lifecycle import lock_cheque, sync_outstanding

		refresh_plan(self.installment_plan, self)
		for name in frappe.get_all(
			"Cheque",
			filters={"installment_plan": self.installment_plan, "is_installment_cheque": 1},
			pluck="name",
		):
			sync_outstanding(lock_cheque(name), self.posting_date, self)
		refresh_plan(self.installment_plan, self)
