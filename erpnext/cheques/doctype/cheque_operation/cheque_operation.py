# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque Operation: moves existing cheques through their life cycle.

Deposit (IN-02)        Dr A2 [bank]            Cr A1                   book value, one journal
Collect (IN-03)        Dr Bank                 Cr A2                   rate of the day, + FX
                       Dr E1 (charges)         Cr Bank
Cash Collect (IN-04)   Dr Cash / Bank          Cr A1                   rate of the day, + FX
Return (IN-05/05b)     Dr AR (party)           Cr A2 or A1             rate of the day, + FX
                       Dr E1 (charges)         Cr Bank                 (IN-05c, deposited only)
                       Dr AR (party)           Cr I1                   (IN-05d, optional)
Settle (IN-06)         Dr Cash / Bank          Cr AR, against the return journal, + FX
Redeposit (IN-11)      Dr A2 [bank]            Cr AR, against the return journal
                       at the value the debt was booked at: no exchange difference;
                       recovered charges stay a separate debt on the return journal

Clear (OUT-02)         Dr L1 [bank]            Cr Bank                 L1 at book value, bank at rate of the day, + FX
                       Dr E1 (charges)         Cr Bank
Return (OUT-03)        Dr L1 [bank]            Cr AP (party)           the supplier debt is owed again, + FX
                       Dr E1 (charges)         Cr Bank
Settle (OUT-05)        Dr AP, against the return journal   Cr Cash / Bank, + FX

Collect, Cash Collect, Return and Settle post one journal per cheque (bank
reconciliation and the debt of a returned cheque are per cheque).

Cancelling an operation reverses its journals and restores each cheque exactly
as it was. Only the latest operation of a cheque can be cancelled (LIFO).
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, today

from erpnext.cheques.constants import (
	ACC_BANK_CHARGES,
	ACC_IN_SAFE,
	ACC_NOTES_PAYABLE,
	ACC_RETURNED_FEE_INCOME,
	ACC_SETTLEMENT_ASSETS,
	ACC_SETTLEMENT_GAIN,
	ACC_UNDER_COLLECTION,
	ACC_WRITE_OFF,
	CHEQUE_DIMENSION_DOCTYPE,
	DEPOSIT_POLICY_BLOCK,
	DEPOSIT_POLICY_WARN,
	DEPOSITED,
	INCOMING,
	LOC_BANK,
	LOC_NONE,
	LOC_PARTY,
	LOC_SAFE,
	OUTGOING,
)
from erpnext.cheques.doctype.cheque_operation.endorsement import (
	ENDORSE_OPERATIONS,
	ENDORSEMENT_OPERATIONS,
	EndorsementOperations,
)
from erpnext.cheques.engine.accounts import get_account, get_settings
from erpnext.cheques.engine.installments import refresh_plans_of_cheques, validate_cheque_change_allowed
from erpnext.cheques.engine.journal import ChequeJournal, cancel_journal_entry, get_account_currency
from erpnext.cheques.engine.ledger import (
	get_book_value,
	get_ledger_exchange_rate,
	get_return_debt,
	get_return_settlements,
	get_returned_cheque_debt_row,
)
from erpnext.cheques.engine.lifecycle import (
	apply_operation,
	lock_cheque,
	reverse_operation,
	save_cheque,
	snapshot,
	sync_outstanding,
	validate_is_latest,
)
from erpnext.cheques.engine.outstanding import ENGINE_RUNNING_FLAG
from erpnext.cheques.engine.precision import round_amount
from erpnext.cheques.engine.state_machine import (
	OP_CANCEL,
	OP_CASH_COLLECT,
	OP_CLEAR,
	OP_COLLECT,
	OP_DEPOSIT,
	OP_ENDORSEMENT_RETURN,
	OP_REDEPOSIT,
	OP_RESCIND_ENDORSEMENT,
	OP_RETURN,
	OP_SETTLE,
	OP_SETTLE_BY_ASSET,
	OP_SETTLE_ENDORSEE,
	OP_TRANSFER_TO_CUSTOMER,
	OP_WRITE_OFF,
	derive_outstanding_status,
	get_next_status,
	validate_operation_role,
)
from erpnext.setup.utils import get_exchange_rate

# Operations available on Cheque Operation per direction (more are added by later phases)
IMPLEMENTED_OPERATIONS = {
	INCOMING: (
		OP_DEPOSIT,
		OP_COLLECT,
		OP_CASH_COLLECT,
		OP_RETURN,
		OP_REDEPOSIT,
		OP_SETTLE,
		OP_SETTLE_BY_ASSET,
		OP_WRITE_OFF,
		*ENDORSEMENT_OPERATIONS,
	),
	OUTGOING: (OP_CLEAR, OP_RETURN, OP_SETTLE),
}


class ChequeOperation(EndorsementOperations, Document):
	# begin: auto-generated types
	# end: auto-generated types

	def validate(self):
		self.direction = self.direction or INCOMING
		if self.operation_type not in IMPLEMENTED_OPERATIONS.get(self.direction, ()):
			frappe.throw(
				_("Operation {0} is not available for {1} cheques.").format(
					_(self.operation_type), _(self.direction)
				)
			)
		self.validate_items()
		self.set_exchange_rate()
		getattr(self, f"validate_{frappe.scrub(self.operation_type)}")()
		self.set_totals()

	def before_submit(self):
		validate_operation_role(self.operation_type)

	def on_submit(self):
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			for item in self.items:
				cheque = lock_cheque(item.cheque)
				self.validate_cheque_unchanged(item, cheque)
				item.previous_values = snapshot(cheque)
				getattr(self, f"submit_{frappe.scrub(self.operation_type)}")(item, cheque)
				item.db_set(
					{
						"previous_values": item.previous_values,
						"to_status": item.to_status,
						"journal_entry": item.journal_entry,
					}
				)
			self.post_grouped_journal()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		refresh_plans_of_cheques([item.cheque for item in self.items], self)
		if self.operation_type == OP_RETURN:
			from erpnext.cheques.engine.notifications import notify_returned

			notify_returned(self)

	def on_cancel(self):
		validate_operation_role(OP_CANCEL)
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			cheques = {item.name: lock_cheque(item.cheque) for item in self.items}
			for item in self.items:
				cheque = cheques[item.name]
				validate_is_latest(cheque, self)
				validate_cheque_change_allowed(cheque)
				# an operation that created a debt cannot be undone once it is being paid
				if self.operation_type in (OP_RETURN, OP_TRANSFER_TO_CUSTOMER, OP_RESCIND_ENDORSEMENT):
					self.validate_debt_not_settled(cheque, cheque.return_journal_entry)
				if self.operation_type in (OP_ENDORSEMENT_RETURN, OP_RESCIND_ENDORSEMENT):
					self.validate_debt_not_settled(cheque, cheque.endorsee_debt_journal_entry)

			for journal_entry in {self.journal_entry, *(item.journal_entry for item in self.items)} - {None}:
				cancel_journal_entry(journal_entry)
			for item in reversed(self.items):
				cheque = reverse_operation(cheques[item.name], self, item.previous_values, today())
				sync_outstanding(cheque, today(), self)
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)
		refresh_plans_of_cheques([item.cheque for item in self.items], self)

	def fee_account(self, cheque) -> str:
		if cheque.is_installment_cheque:
			return frappe.db.get_value("Cheque Installment Plan", cheque.installment_plan, "party_account")
		return cheque.party_account

	# ------------------------------------------------------------------
	# common validation
	# ------------------------------------------------------------------
	@property
	def company_currency(self):
		return frappe.get_cached_value("Company", self.company, "default_currency")

	def validate_items(self):
		if not self.items:
			frappe.throw(_("Add at least one cheque."))
		seen = set()
		for item in self.items:
			if item.cheque in seen:
				frappe.throw(_("Row #{0}: Cheque {1} is entered twice.").format(item.idx, item.cheque))
			seen.add(item.cheque)

			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			if self._action == "submit":
				# the user confirmed this operation for the status shown when the draft
				# was saved; never post it silently against another status
				self.validate_cheque_unchanged(item, cheque)
			if cheque.company != self.company:
				frappe.throw(
					_("Row #{0}: Cheque {1} belongs to company {2}.").format(
						item.idx, item.cheque, cheque.company
					)
				)
			if cheque.direction != self.direction:
				frappe.throw(
					_("Row #{0}: Cheque {1} is not an {2} cheque.").format(
						item.idx, item.cheque, _(self.direction)
					)
				)
			if not get_next_status(cheque.direction, cheque.status, self.operation_type):
				frappe.throw(
					_("Row #{0}: {1} is not possible on cheque {2} with status {3}.").format(
						item.idx,
						_(self.operation_type),
						frappe.bold(cheque.name),
						frappe.bold(_(cheque.status)),
					)
				)
			last = [h for h in cheque.history if not h.is_reverted]
			if last and getdate(last[-1].posting_date) > getdate(self.posting_date):
				frappe.throw(
					_(
						"Row #{0}: Posting Date cannot be before the last operation on cheque {1} ({2})."
					).format(item.idx, item.cheque, frappe.format(last[-1].posting_date, "Date"))
				)

			item.update(
				{
					"cheque_no": cheque.cheque_no,
					"party_type": cheque.party_type,
					"party": cheque.party,
					"due_date": cheque.due_date,
					"currency": cheque.currency,
					"amount": cheque.amount,
					"party_account_currency": cheque.party_account_currency,
					"from_status": cheque.status,
				}
			)

		currencies = {self.operation_currency(item) for item in self.items}
		if len(currencies) > 1:
			frappe.throw(_("All cheques of one operation must be in the same currency."))
		self.currency = currencies.pop()

	def operation_currency(self, item) -> str:
		"""Currency the amounts of this operation are given in."""
		if self.operation_type in (OP_SETTLE, OP_SETTLE_BY_ASSET, OP_WRITE_OFF):
			return item.party_account_currency
		if self.operation_type == OP_SETTLE_ENDORSEE:
			account = frappe.db.get_value(CHEQUE_DIMENSION_DOCTYPE, item.cheque, "endorsee_account")
			return get_account_currency(account)
		return item.currency

	def set_exchange_rate(self):
		if self.currency == self.company_currency:
			self.exchange_rate = 1
		elif not flt(self.exchange_rate):
			self.exchange_rate = get_exchange_rate(self.currency, self.company_currency, self.posting_date)
		if flt(self.exchange_rate) <= 0:
			frappe.throw(_("Exchange Rate must be greater than zero."))

	def set_totals(self):
		self.total_amount = flt(sum(flt(i.amount) for i in self.items), self.precision("total_amount"))
		self.total_charges = flt(sum(flt(i.charges) for i in self.items), self.precision("total_charges"))
		self.total_allocated_amount = flt(
			sum(flt(i.allocated_amount) for i in self.items), self.precision("total_allocated_amount")
		)

	def validate_no_charges(self):
		for item in self.items:
			if flt(item.charges):
				frappe.throw(
					_("Row #{0}: Bank charges are not allowed for {1}.").format(
						item.idx, _(self.operation_type)
					)
				)
			if self.operation_type != OP_SETTLE:
				item.allocated_amount = 0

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
				_("Paid To must be an enabled Cash or Bank account of company {0}.").format(self.company)
			)
		if account.account_currency not in (self.currency, self.company_currency):
			frappe.throw(
				_("Paid To account currency must be {0} or the company currency {1}.").format(
					self.currency, self.company_currency
				)
			)

	def validate_cheque_unchanged(self, item, cheque):
		"""Another operation may have moved the cheque since this one was saved."""
		if cheque.status != item.from_status:
			frappe.throw(
				_(
					"Row #{0}: Cheque {1} is now {2} (it was {3} when this document was saved). Save the document again to review the change."
				).format(item.idx, cheque.name, frappe.bold(_(cheque.status)), _(item.from_status))
			)

	def bank_gl_account(self, bank_account: str) -> str:
		account = frappe.db.get_value("Bank Account", bank_account, "account")
		if not account:
			frappe.throw(_("Bank Account {0} has no GL account.").format(bank_account))
		return account

	def journal(self, cheque, title: str) -> ChequeJournal:
		return ChequeJournal(
			self.company,
			self.posting_date,
			self,
			f"[{cheque.name}] {title}",
			cheque_no=cheque.cheque_no,
			cheque_date=self.posting_date,
		)

	def to_company(self, amount: float) -> float:
		return round_amount(flt(amount) * flt(self.exchange_rate), self.company_currency)

	def money_in(self, account: str, amount: float) -> tuple[float, float]:
		"""(amount in ``account`` currency, rate) for ``amount`` given in the operation currency."""
		if get_account_currency(account) == self.currency:
			return round_amount(amount, self.currency), self.exchange_rate
		return self.to_company(amount), 1

	# ------------------------------------------------------------------
	# Deposit (IN-02)
	# ------------------------------------------------------------------
	def validate_deposit(self):
		self.validate_no_charges()
		self.validate_deposit_bank()
		if self.operation_type == OP_REDEPOSIT:
			return

		policy = get_settings(self.company).deposit_before_due_date
		early = [i for i in self.items if getdate(i.due_date) > getdate(self.posting_date)]
		if early and policy in (DEPOSIT_POLICY_BLOCK, DEPOSIT_POLICY_WARN):
			message = _("Cheques not yet due: {0}").format(
				", ".join(f"{i.cheque_no} ({frappe.format(i.due_date, 'Date')})" for i in early)
			)
			if policy == DEPOSIT_POLICY_BLOCK:
				frappe.throw(message, title=_("Deposit Before Due Date"))
			frappe.msgprint(message, indicator="orange", alert=True)

	def validate_deposit_bank(self):
		if not self.bank_account:
			frappe.throw(_("Company Bank Account is required for a deposit."))
		bank = frappe.db.get_value(
			"Bank Account", self.bank_account, ["company", "is_company_account", "account"], as_dict=True
		)
		if not bank or bank.company != self.company or not bank.is_company_account:
			frappe.throw(
				_("{0} is not a bank account of company {1}.").format(self.bank_account, self.company)
			)
		if get_account_currency(bank.account) != self.currency:
			frappe.throw(
				_("{0} cheques cannot be deposited in bank account {1} ({2}).").format(
					self.currency, self.bank_account, get_account_currency(bank.account)
				)
			)
		get_account(self.company, ACC_UNDER_COLLECTION, bank_account=self.bank_account)

	def submit_deposit(self, item, cheque):
		item.to_status = DEPOSITED
		apply_operation(
			cheque,
			OP_DEPOSIT,
			self,
			self.posting_date,
			values={
				"location": LOC_BANK,
				"company_bank_account": self.bank_account,
				"deposit_date": self.posting_date,
				"deposit_count": (cheque.deposit_count or 0) + 1,
			},
		)

	def post_grouped_journal(self):
		if self.operation_type in ENDORSE_OPERATIONS:
			return self.post_endorsement_journal()
		if self.operation_type != OP_DEPOSIT:
			return
		in_safe = get_account(self.company, ACC_IN_SAFE, currency=self.currency)
		under_collection = get_account(self.company, ACC_UNDER_COLLECTION, bank_account=self.bank_account)
		journal = ChequeJournal(
			self.company,
			self.posting_date,
			self,
			_("[{0}] Deposit cheques in {1}").format(self.name, self.bank_account),
			cheque_no=self.name,
			cheque_date=self.posting_date,
		)
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			book = get_book_value(cheque, in_safe)
			journal.add(under_collection, cheque.name, debit=cheque.amount, base_amount=book.base_amount)
			journal.add(in_safe, cheque.name, credit=cheque.amount, base_amount=book.base_amount, clears=True)
		je = journal.post()
		self.db_set("journal_entry", je.name)
		for item in self.items:
			cheque = lock_cheque(item.cheque)
			cheque.history[-1].journal_entry = je.name
			save_cheque(cheque)

	# ------------------------------------------------------------------
	# Redeposit (IN-11)
	# ------------------------------------------------------------------
	def validate_redeposit(self):
		self.validate_deposit()
		for item in self.items:
			self.validate_fully_unpaid(item, frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque))

	def validate_fully_unpaid(self, item, cheque):
		"""The status may lag behind a payment matched elsewhere: check the ledger."""
		ledger = get_return_debt(
			cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
		)
		if ledger.outstanding < ledger.debt:
			frappe.throw(
				_(
					"Row #{0}: Part of the debt of returned cheque {1} is already paid ({2} of {3} outstanding). "
					"A partly paid cheque cannot be deposited again."
				).format(item.idx, cheque.name, ledger.outstanding, ledger.debt)
			)

	def submit_redeposit(self, item, cheque):
		self.validate_fully_unpaid(item, cheque)
		under_collection = get_account(self.company, ACC_UNDER_COLLECTION, bank_account=self.bank_account)
		debt = get_returned_cheque_debt_row(cheque)
		# the cheque goes back to the bank at the value its debt carries in the ledger,
		# so moving it out of the receivable creates no exchange difference

		journal = self.journal(cheque, _("Cheque {0} deposited again").format(cheque.cheque_no))
		journal.add(under_collection, cheque.name, debit=cheque.amount, base_amount=debt.base_amount)
		journal.add(
			cheque.party_account,
			cheque.name,
			credit=debt.amount,
			exchange_rate=debt.exchange_rate,
			party_type=cheque.party_type,
			party=cheque.party,
			reference_type="Journal Entry",
			reference_name=cheque.return_journal_entry,
		)
		# both rows carry exactly debt.base_amount: there is nothing to balance
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_REDEPOSIT)
		apply_operation(
			cheque,
			OP_REDEPOSIT,
			self,
			self.posting_date,
			values={
				"location": LOC_BANK,
				"company_bank_account": self.bank_account,
				"deposit_date": self.posting_date,
				"deposit_count": (cheque.deposit_count or 0) + 1,
				"outstanding_amount": 0,
			},
			journal_entry=je.name,
		)

	# ------------------------------------------------------------------
	# Collect (IN-03)
	# ------------------------------------------------------------------
	def validate_collect(self):
		banks = {
			frappe.db.get_value(CHEQUE_DIMENSION_DOCTYPE, i.cheque, "company_bank_account")
			for i in self.items
		}
		if len(banks) > 1:
			frappe.throw(_("All cheques of one operation must belong to the same company bank account."))
		self.bank_account = banks.pop()
		for item in self.items:
			item.allocated_amount = 0
		if self.total_charges_set():
			get_account(self.company, ACC_BANK_CHARGES)

	def total_charges_set(self) -> bool:
		return any(flt(i.charges) for i in self.items)

	def submit_collect(self, item, cheque):
		under_collection = get_account(
			self.company, ACC_UNDER_COLLECTION, bank_account=cheque.company_bank_account
		)
		bank = self.bank_gl_account(cheque.company_bank_account)
		book = get_book_value(cheque, under_collection)

		journal = self.journal(cheque, _("Collect cheque {0}").format(cheque.cheque_no))
		journal.add(bank, cheque.name, debit=cheque.amount, exchange_rate=self.exchange_rate)
		journal.add(
			under_collection, cheque.name, credit=cheque.amount, base_amount=book.base_amount, clears=True
		)
		self.add_bank_charges(journal, cheque, item, bank)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()
		# the money is in the bank statement already: the bank line is reconciled
		frappe.db.set_value("Journal Entry", je.name, "clearance_date", self.posting_date)

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_COLLECT)
		apply_operation(
			cheque,
			OP_COLLECT,
			self,
			self.posting_date,
			values={"location": LOC_NONE, "collection_date": self.posting_date},
			journal_entry=je.name,
		)

	def add_bank_charges(self, journal, cheque, item, bank: str):
		"""IN-03b / IN-05c: bank charges in the bank currency (= cheque currency)."""
		if not flt(item.charges):
			return
		journal.add(
			get_account(self.company, ACC_BANK_CHARGES),
			cheque.name,
			debit=self.to_company(item.charges),
			remark=_("Bank charges"),
		)
		journal.add(bank, cheque.name, credit=item.charges, exchange_rate=self.exchange_rate)

	# ------------------------------------------------------------------
	# Clear (OUT-02)
	# ------------------------------------------------------------------
	def validate_clear(self):
		self.validate_collect()

	def submit_clear(self, item, cheque):
		issued = get_account(self.company, ACC_NOTES_PAYABLE, bank_account=cheque.company_bank_account)
		bank = self.bank_gl_account(cheque.company_bank_account)
		book = get_book_value(cheque, issued, credit=True)

		journal = self.journal(cheque, _("Issued cheque {0} cleared").format(cheque.cheque_no))
		journal.add(issued, cheque.name, debit=cheque.amount, base_amount=book.base_amount, clears=True)
		journal.add(bank, cheque.name, credit=cheque.amount, exchange_rate=self.exchange_rate)
		self.add_bank_charges(journal, cheque, item, bank)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()
		# the payment is on the bank statement: the bank line is reconciled
		frappe.db.set_value("Journal Entry", je.name, "clearance_date", self.posting_date)

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_CLEAR)
		apply_operation(
			cheque,
			OP_CLEAR,
			self,
			self.posting_date,
			values={"location": LOC_NONE, "collection_date": self.posting_date},
			journal_entry=je.name,
		)

	# ------------------------------------------------------------------
	# Cash Collect (IN-04)
	# ------------------------------------------------------------------
	def validate_cash_collect(self):
		self.validate_no_charges()
		self.validate_paid_to()

	def submit_cash_collect(self, item, cheque):
		in_safe = get_account(self.company, ACC_IN_SAFE, currency=cheque.currency)
		book = get_book_value(cheque, in_safe)
		amount, rate = self.money_in(self.paid_to, cheque.amount)

		journal = self.journal(cheque, _("Cash collection of cheque {0}").format(cheque.cheque_no))
		journal.add(self.paid_to, cheque.name, debit=amount, exchange_rate=rate)
		journal.add(in_safe, cheque.name, credit=cheque.amount, base_amount=book.base_amount, clears=True)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_CASH_COLLECT)
		apply_operation(
			cheque,
			OP_CASH_COLLECT,
			self,
			self.posting_date,
			values={"location": LOC_PARTY, "collection_date": self.posting_date},
			journal_entry=je.name,
		)

	# ------------------------------------------------------------------
	# Return (IN-05, IN-05b, IN-05c, IN-05d)
	# ------------------------------------------------------------------
	def validate_return(self):
		if not self.return_reason:
			frappe.throw(_("Return Reason is required."))
		if frappe.db.get_value("Cheque Return Reason", self.return_reason, "disabled"):
			frappe.throw(_("Return Reason {0} is disabled.").format(self.return_reason))
		outgoing = self.direction == OUTGOING
		if outgoing:
			self.recover_charges = 0
		for item in self.items:
			item.allocated_amount = 0
			if flt(item.charges) and item.from_status != DEPOSITED and not outgoing:
				frappe.throw(
					_("Row #{0}: Bank charges apply only to cheques returned by the bank.").format(item.idx)
				)
			if item.party_account_currency not in (item.currency, self.company_currency):
				frappe.throw(_("Row #{0}: Unsupported party account currency.").format(item.idx))
		if self.total_charges_set():
			get_account(self.company, ACC_BANK_CHARGES)
			if self.recover_charges:
				get_account(self.company, ACC_RETURNED_FEE_INCOME)
		elif self.recover_charges:
			self.recover_charges = 0

	def submit_return(self, item, cheque):
		if cheque.direction == OUTGOING:
			return self.submit_outgoing_return(item, cheque)
		if cheque.status == DEPOSITED:
			source = get_account(self.company, ACC_UNDER_COLLECTION, bank_account=cheque.company_bank_account)
		else:
			source = get_account(self.company, ACC_IN_SAFE, currency=cheque.currency)
		book = get_book_value(cheque, source)
		debt, rate = self.money_in(cheque.party_account, cheque.amount)

		journal = self.journal(
			cheque, _("Returned cheque {0}: {1}").format(cheque.cheque_no, self.return_reason)
		)
		party = {"party_type": cheque.party_type, "party": cheque.party}
		journal.add(cheque.party_account, cheque.name, debit=debt, exchange_rate=rate, **party)
		journal.add(source, cheque.name, credit=cheque.amount, base_amount=book.base_amount, clears=True)

		if flt(item.charges):
			self.add_bank_charges(journal, cheque, item, self.bank_gl_account(cheque.company_bank_account))
			if self.recover_charges:
				# R2: the charges of a returned installment cheque are an ordinary customer
				# debt, never part of the plan (no fees on installments)
				fee_account = self.fee_account(cheque)
				fee, fee_rate = self.money_in(fee_account, item.charges)
				journal.add(fee_account, cheque.name, debit=fee, exchange_rate=fee_rate, **party)
				journal.add(
					get_account(self.company, ACC_RETURNED_FEE_INCOME),
					cheque.name,
					credit=self.to_company(item.charges),
					remark=_("Returned cheque charges recovered from the customer"),
				)
				if fee_account == cheque.party_account:
					debt = round_amount(debt + fee, cheque.party_account_currency)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_RETURN)
		apply_operation(
			cheque,
			OP_RETURN,
			self,
			self.posting_date,
			values={
				"location": LOC_SAFE,
				"return_date": self.posting_date,
				"return_reason": self.return_reason,
				"return_journal_entry": je.name,
				"return_amount": debt,
				"outstanding_amount": debt,
				"returned_count": (cheque.returned_count or 0) + 1,
			},
			journal_entry=je.name,
			remarks=self.return_reason,
		)

	def submit_outgoing_return(self, item, cheque):
		"""OUT-03: the bank did not pay our cheque; the supplier is owed again."""
		issued = get_account(self.company, ACC_NOTES_PAYABLE, bank_account=cheque.company_bank_account)
		book = get_book_value(cheque, issued, credit=True)
		debt, rate = self.money_in(cheque.party_account, cheque.amount)

		journal = self.journal(
			cheque, _("Returned issued cheque {0}: {1}").format(cheque.cheque_no, self.return_reason)
		)
		journal.add(issued, cheque.name, debit=cheque.amount, base_amount=book.base_amount, clears=True)
		journal.add(
			cheque.party_account,
			cheque.name,
			credit=debt,
			exchange_rate=rate,
			party_type=cheque.party_type,
			party=cheque.party,
		)
		self.add_bank_charges(journal, cheque, item, self.bank_gl_account(cheque.company_bank_account))
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_RETURN)
		apply_operation(
			cheque,
			OP_RETURN,
			self,
			self.posting_date,
			values={
				"location": LOC_PARTY,
				"return_date": self.posting_date,
				"return_reason": self.return_reason,
				"return_journal_entry": je.name,
				"return_amount": debt,
				"outstanding_amount": debt,
				"returned_count": (cheque.returned_count or 0) + 1,
			},
			journal_entry=je.name,
			remarks=self.return_reason,
		)

	def validate_debt_not_settled(self, cheque, journal_entry):
		settlements = get_return_settlements(journal_entry) if journal_entry else []
		if settlements:
			frappe.throw(
				_(
					"{0} cannot be cancelled: payments are matched against the debt of cheque {1} ({2}). "
					"Cancel or unreconcile them first."
				).format(_(self.operation_type), frappe.bold(cheque.name), ", ".join(settlements))
			)

	# ------------------------------------------------------------------
	# Settle by Asset (IN-08) / Write Off (IN-09)
	# ------------------------------------------------------------------
	def validate_open_debt(self, item, cheque):
		ledger = get_return_debt(
			cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
		)
		item.outstanding_amount = ledger.outstanding
		if ledger.outstanding <= 0:
			frappe.throw(_("Row #{0}: Cheque {1} has nothing outstanding.").format(item.idx, cheque.name))
		return ledger

	def validate_settle_by_asset(self):
		self.validate_no_charges()
		if not (self.asset_description or "").strip() or not self.valuation_document:
			frappe.throw(_("Describe the asset received and attach its valuation."))
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			self.validate_open_debt(item, cheque)
			if flt(item.asset_value) <= 0:
				frappe.throw(_("Row #{0}: Asset Fair Value must be greater than zero.").format(item.idx))
			get_account(self.company, ACC_SETTLEMENT_ASSETS, currency=cheque.party_account_currency)
		get_account(self.company, ACC_SETTLEMENT_GAIN)
		get_account(self.company, ACC_WRITE_OFF)

	def submit_settle_by_asset(self, item, cheque):
		"""IN-08: Dr A5 at fair value / Cr the debt (all of it); the difference is a
		settlement gain (G1) or loss (E2), the rate difference an exchange difference."""
		ledger = self.validate_open_debt(item, cheque)
		asset_account = get_account(
			self.company, ACC_SETTLEMENT_ASSETS, currency=cheque.party_account_currency
		)
		value, value_rate = self.money_in(asset_account, item.asset_value)
		debt_rate = get_ledger_exchange_rate(cheque.return_journal_entry, cheque.party_account, cheque.name)
		difference = self.to_company(flt(item.asset_value) - ledger.outstanding)

		journal = self.journal(cheque, _("Cheque {0} settled by an asset").format(cheque.cheque_no))
		journal.add(
			asset_account, cheque.name, debit=value, exchange_rate=value_rate, remark=self.asset_description
		)
		journal.add(
			cheque.party_account,
			cheque.name,
			credit=ledger.outstanding,
			exchange_rate=debt_rate,
			party_type=cheque.party_type,
			party=cheque.party,
			reference_type="Journal Entry",
			reference_name=cheque.return_journal_entry,
		)
		if difference:
			journal.add(
				get_account(self.company, ACC_SETTLEMENT_GAIN if difference > 0 else ACC_WRITE_OFF),
				cheque.name,
				credit=difference if difference > 0 else 0,
				debit=-difference if difference < 0 else 0,
				remark=_("Asset value above the debt") if difference > 0 else _("Asset value below the debt"),
			)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_SETTLE_BY_ASSET)
		apply_operation(
			cheque,
			OP_SETTLE_BY_ASSET,
			self,
			self.posting_date,
			values={"outstanding_amount": 0},
			journal_entry=je.name,
			amount=ledger.outstanding,
			remarks=self.asset_description,
		)

	def validate_write_off(self):
		self.validate_no_charges()
		if not (self.write_off_reason or "").strip():
			frappe.throw(_("Reason is required for a write-off."))
		get_account(self.company, ACC_WRITE_OFF)
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			if cheque.is_installment_cheque:
				frappe.throw(
					_(
						"Row #{0}: {1} pays installment plan {2}; write it off with the plan closure (INS-06)."
					).format(item.idx, cheque.name, cheque.installment_plan)
				)
			self.validate_open_debt(item, cheque)

	def submit_write_off(self, item, cheque):
		"""IN-09: Dr E2 / Cr the debt at the value it carries: no exchange difference."""
		ledger = self.validate_open_debt(item, cheque)
		debt_rate = get_ledger_exchange_rate(cheque.return_journal_entry, cheque.party_account, cheque.name)
		journal = self.journal(cheque, _("Cheque {0} written off").format(cheque.cheque_no))
		journal.add(
			cheque.party_account,
			cheque.name,
			credit=ledger.outstanding,
			exchange_rate=debt_rate,
			party_type=cheque.party_type,
			party=cheque.party,
			reference_type="Journal Entry",
			reference_name=cheque.return_journal_entry,
		)
		journal.add(
			get_account(self.company, ACC_WRITE_OFF),
			cheque.name,
			debit=round_amount(ledger.outstanding * debt_rate, self.company_currency),
			remark=self.write_off_reason,
		)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_WRITE_OFF)
		apply_operation(
			cheque,
			OP_WRITE_OFF,
			self,
			self.posting_date,
			values={"outstanding_amount": 0},
			journal_entry=je.name,
			amount=ledger.outstanding,
			remarks=self.write_off_reason,
		)

	# ------------------------------------------------------------------
	# Settle (IN-06)
	# ------------------------------------------------------------------
	def validate_settle(self):
		self.validate_paid_to()
		for item in self.items:
			if flt(item.charges):
				frappe.throw(_("Row #{0}: Bank charges are not allowed for Settle.").format(item.idx))
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			ledger = get_return_debt(
				cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
			)
			item.outstanding_amount = ledger.outstanding
			if flt(item.allocated_amount) <= 0:
				frappe.throw(_("Row #{0}: Settled Amount must be greater than zero.").format(item.idx))
			if round_amount(item.allocated_amount, cheque.party_account_currency) > ledger.outstanding:
				frappe.throw(
					_("Row #{0}: Settled Amount {1} exceeds the outstanding {2} of cheque {3}.").format(
						item.idx, item.allocated_amount, ledger.outstanding, cheque.name
					)
				)

	def submit_settle(self, item, cheque):
		ledger = get_return_debt(
			cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
		)
		if round_amount(item.allocated_amount, cheque.party_account_currency) > ledger.outstanding:
			frappe.throw(
				_("Row #{0}: Settled Amount exceeds the outstanding {1} of cheque {2}.").format(
					item.idx, ledger.outstanding, cheque.name
				)
			)
		amount, rate = self.money_in(self.paid_to, item.allocated_amount)
		debt_rate = get_ledger_exchange_rate(cheque.return_journal_entry, cheque.party_account, cheque.name)

		# incoming: money comes in and the customer debt goes down;
		# outgoing: money goes out and the supplier debt goes down
		incoming = cheque.direction == INCOMING
		money_side, debt_side = ("debit", "credit") if incoming else ("credit", "debit")

		journal = self.journal(cheque, _("Settlement of returned cheque {0}").format(cheque.cheque_no))
		journal.add(self.paid_to, cheque.name, **{money_side: amount}, exchange_rate=rate)
		journal.add(
			cheque.party_account,
			cheque.name,
			**{debt_side: item.allocated_amount},
			exchange_rate=debt_rate,
			party_type=cheque.party_type,
			party=cheque.party,
			reference_type="Journal Entry",
			reference_name=cheque.return_journal_entry,
		)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		ledger = get_return_debt(
			cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
		)
		item.journal_entry = je.name
		item.to_status = derive_outstanding_status(ledger.outstanding, cheque.return_amount)
		apply_operation(
			cheque,
			OP_SETTLE,
			self,
			self.posting_date,
			values={"outstanding_amount": ledger.outstanding},
			journal_entry=je.name,
			amount=item.allocated_amount,
			to_status=item.to_status,
		)


# ---------------------------------------------------------------------------
# Client helpers
# ---------------------------------------------------------------------------
@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def cheque_query(doctype, txt, searchfield, start, page_len, filters):
	"""Cheques that the selected operation can be applied to."""
	from erpnext.cheques.engine.state_machine import TRANSITIONS

	operation = filters.get("operation_type")
	direction = filters.get("direction") or INCOMING
	statuses = [s for (d, s, op) in TRANSITIONS if d == direction and op == operation and s]
	if not statuses:
		return []
	conditions = {
		"company": filters.get("company"),
		"direction": direction,
		"status": ("in", statuses),
	}
	if filters.get("bank_account") and operation in (OP_COLLECT, OP_CLEAR):
		conditions["company_bank_account"] = filters.get("bank_account")
	return frappe.get_all(
		CHEQUE_DIMENSION_DOCTYPE,
		filters=conditions,
		or_filters={
			"name": ("like", f"%{txt}%"),
			"cheque_no": ("like", f"%{txt}%"),
			"party": ("like", f"%{txt}%"),
		}
		if txt
		else None,
		fields=["name", "cheque_no", "party", "amount", "currency", "due_date"],
		order_by="due_date asc",
		start=start,
		page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
def get_available_operations(cheque: str) -> list[str]:
	"""Operations the current user can start on ``cheque`` from Cheque Operation."""
	from erpnext.cheques.engine.state_machine import get_allowed_operations

	doc = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, cheque)
	doc.check_permission("read")
	allowed = get_allowed_operations(doc.direction, doc.status, frappe.get_roles())
	return [op for op in allowed if op in IMPLEMENTED_OPERATIONS.get(doc.direction, ())]
