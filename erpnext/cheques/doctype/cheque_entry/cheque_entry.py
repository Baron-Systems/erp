# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque Entry: registers new cheques.

Receive (IN-01)
    Dr  Cheques in Safe (A1)            cheque currency, rate of the posting date
    Cr  Party receivable (AR)           allocated to invoices (FIFO), rest as advance

Issue (OUT-01)
    Dr  Party payable (AP)              allocated to invoices (FIFO), rest as advance
    Cr  Issued Cheques (L1) [bank]      bank currency, rate of the posting date

Replace an outgoing cheque (OUT-04): an issued cheque row with "Replaces Cheque"
    old cheque Issued:
        Dr  L1 [old bank]   old amount at its book value
        Cr  L1 [new bank]   new cheques
        difference: Dr AP (new money, allocated / advance) or Cr AP (still owed)
    old cheque Returned / Partially Settled (its debt is on AP, against the return journal):
        Dr  AP  against the return journal, up to its outstanding (must be fully covered)
        Cr  L1 [new bank]   new cheques; any excess is new money (allocated / advance)

Every journal is balanced in company currency with one exchange difference row
per group of cheques (a new cheque together with the cheque it replaces).

Cancel (IN-10 / OUT-06)
    Reverses the journal. Allowed only while every new cheque is still In Safe /
    Issued with no later operation; replaced cheques are restored exactly.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, money_in_words, today

from erpnext.accounts.party import get_party_account
from erpnext.cheques.constants import (
	ACC_IN_SAFE,
	ACC_NOTES_PAYABLE,
	CHEQUE_DIMENSION_DOCTYPE,
	IN_SAFE,
	INCOMING,
	ISSUED,
	LIMIT_ACTION_BLOCK,
	LOC_NONE,
	LOC_PARTY,
	LOC_SAFE,
	OUTGOING,
	PARTIALLY_SETTLED,
	RETURNED,
	UNDER_INSTALLMENT,
)
from erpnext.cheques.doctype.cheque.cheque import engine_write, find_duplicate_cheque
from erpnext.cheques.engine.accounts import get_account, get_settings
from erpnext.cheques.engine.journal import ChequeJournal, cancel_journal_entry, get_account_currency
from erpnext.cheques.engine.ledger import get_book_value, get_ledger_exchange_rate, get_return_debt
from erpnext.cheques.engine.lifecycle import (
	apply_operation,
	history_row,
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
	OP_ISSUE,
	OP_RECEIVE,
	OP_REPLACE,
	validate_operation_role,
	validate_transition,
)
from erpnext.setup.utils import get_exchange_rate

RECEIVE = "Receive"
ISSUE = "Issue"

# per entry type: (direction, operation, party types, account type, invoice doctype,
#                  invoice party field, invoice party account field, party name field)
ENTRY_TYPES = {
	RECEIVE: frappe._dict(
		direction=INCOMING,
		operation=OP_RECEIVE,
		party_types=("Customer",),
		account_type="Receivable",
		invoice="Sales Invoice",
		invoice_party="customer",
		invoice_account="debit_to",
		name_field="customer_name",
	),
	ISSUE: frappe._dict(
		direction=OUTGOING,
		operation=OP_ISSUE,
		party_types=("Supplier",),
		account_type="Payable",
		invoice="Purchase Invoice",
		invoice_party="supplier",
		invoice_account="credit_to",
		name_field="supplier_name",
	),
}


class ChequeEntry(Document):
	# begin: auto-generated types
	# end: auto-generated types

	@property
	def config(self):
		return ENTRY_TYPES[self.entry_type]

	@property
	def company_currency(self):
		return frappe.get_cached_value("Company", self.company, "default_currency")

	def validate(self):
		if self.entry_type not in ENTRY_TYPES:
			frappe.throw(_("Entry type {0} is not available.").format(self.entry_type))
		self.set_party_details()
		if self.entry_type == ISSUE:
			self.validate_company_bank_account()
		self.validate_party_account()
		self.set_exchange_rate()
		self.validate_items()
		self.validate_replacements()
		self.validate_references()
		self.set_totals()
		if self.entry_type == RECEIVE:
			self.check_returned_cheques_limit()

	def before_submit(self):
		validate_operation_role(self.config.operation)
		validate_transition(self.config.direction, None, self.config.operation)
		if self.get_replaced_cheques():
			validate_operation_role(OP_REPLACE)
		self.clearing_account()

	def on_submit(self):
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			self.register_cheques()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)

	def on_cancel(self):
		validate_operation_role(OP_CANCEL)
		frappe.flags[ENGINE_RUNNING_FLAG] = True
		try:
			self.cancel_cheques()
		finally:
			frappe.flags.pop(ENGINE_RUNNING_FLAG, None)

	# ------------------------------------------------------------------
	# validation
	# ------------------------------------------------------------------
	def set_party_details(self):
		if self.party_type not in self.config.party_types:
			frappe.throw(
				_("Party Type for {0} must be one of: {1}.").format(
					_(self.entry_type), ", ".join(self.config.party_types)
				)
			)
		self.party_name = (
			frappe.db.get_value(self.party_type, self.party, self.config.name_field) or self.party
		)
		if not self.party_account:
			self.party_account = get_party_account(self.party_type, self.party, self.company)

	def validate_company_bank_account(self):
		bank = frappe.db.get_value(
			"Bank Account",
			self.company_bank_account,
			["company", "is_company_account", "account", "disabled"],
			as_dict=True,
		)
		if not bank or bank.company != self.company or not bank.is_company_account or bank.disabled:
			frappe.throw(
				_("{0} is not an enabled bank account of company {1}.").format(
					frappe.bold(self.company_bank_account), self.company
				)
			)
		if not bank.account:
			frappe.throw(_("Bank Account {0} has no GL account.").format(self.company_bank_account))
		# an issued cheque is always in the currency of the account it is drawn on
		self.currency = get_account_currency(bank.account)

	def validate_party_account(self):
		account = frappe.get_cached_value(
			"Account",
			self.party_account,
			["company", "account_type", "account_currency", "is_group", "disabled"],
			as_dict=True,
		)
		if not account or account.company != self.company or account.account_type != self.config.account_type:
			frappe.throw(
				_("Party Account {0} must be a {1} account of company {2}.").format(
					frappe.bold(self.party_account), _(self.config.account_type), self.company
				)
			)
		if account.is_group or account.disabled:
			frappe.throw(_("Party Account {0} is a group or disabled.").format(self.party_account))
		self.party_account_currency = account.account_currency
		if self.party_account_currency not in (self.company_currency, self.currency):
			frappe.throw(
				_(
					"A {0} cheque cannot be booked on a {1} party account. Use an account in {0} or in the company currency."
				).format(self.currency, self.party_account_currency)
			)

	def set_exchange_rate(self):
		if self.currency == self.company_currency:
			self.exchange_rate = 1
		elif not flt(self.exchange_rate):
			self.exchange_rate = get_exchange_rate(self.currency, self.company_currency, self.posting_date)
		if flt(self.exchange_rate) <= 0:
			frappe.throw(_("Exchange Rate must be greater than zero."))

	def validate_items(self):
		if not self.items:
			frappe.throw(_("Add at least one cheque."))
		seen = set()
		for item in self.items:
			item.currency = self.currency
			item.cheque_no = (item.cheque_no or "").strip()
			item.drawer_account_no = (item.drawer_account_no or "").strip()
			if flt(item.amount) <= 0:
				frappe.throw(_("Row #{0}: Amount must be greater than zero.").format(item.idx))
			if item.issue_date and getdate(item.issue_date) > getdate(item.due_date):
				frappe.throw(_("Row #{0}: Issue Date cannot be after the Due Date.").format(item.idx))

			if self.entry_type == RECEIVE:
				if not item.bank:
					frappe.throw(_("Row #{0}: Drawee Bank is required.").format(item.idx))
				if item.replaces:
					frappe.throw(
						_("Row #{0}: Replacing incoming cheques is not available yet.").format(item.idx)
					)
				key = (item.bank, item.drawer_account_no, item.cheque_no)
				duplicate = find_duplicate_cheque(
					self.company,
					INCOMING,
					item.cheque_no,
					bank=item.bank,
					drawer_account_no=item.drawer_account_no,
				)
			else:
				key = item.cheque_no
				duplicate = find_duplicate_cheque(
					self.company, OUTGOING, item.cheque_no, company_bank_account=self.company_bank_account
				)

			if key in seen:
				frappe.throw(_("Row #{0}: Cheque No {1} is entered twice.").format(item.idx, item.cheque_no))
			seen.add(key)
			if duplicate:
				frappe.throw(
					_("Row #{0}: Cheque No {1} is already registered as {2}.").format(
						item.idx, frappe.bold(item.cheque_no), frappe.get_desk_link("Cheque", duplicate)
					)
				)

	def get_replaced_cheques(self) -> list[str]:
		return list(dict.fromkeys(item.replaces for item in self.items if item.replaces))

	def validate_replacements(self):
		"""OUT-04 checks; also stores how much of the new cheques goes to the old ones."""
		self._coverage = {}
		for name in self.get_replaced_cheques():
			old = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, name)
			rows = [item for item in self.items if item.replaces == name]
			label = _("Rows {0}").format(", ".join(str(r.idx) for r in rows))
			if (
				old.company != self.company
				or old.direction != self.config.direction
				or old.party_type != self.party_type
				or old.party != self.party
				or old.party_account != self.party_account
			):
				frappe.throw(
					_("{0}: cheque {1} must be an {2} cheque of {3} on account {4}.").format(
						label, name, _(self.config.direction), self.party, self.party_account
					)
				)
			validate_transition(old.direction, old.status, OP_REPLACE)
			if old.status == ISSUED:
				if old.currency != self.currency:
					frappe.throw(
						_("{0}: cheque {1} is in {2}; its replacement must be in the same currency.").format(
							label, name, old.currency
						)
					)
				self._coverage[name] = frappe._dict(
					kind=ISSUED, cheque=old, need=round_amount(old.amount, old.currency)
				)
			else:
				ledger = get_return_debt(
					old.return_journal_entry, old.party_type, old.party, old.party_account
				)
				new_total = self.party_round(sum(self.party_amount(r.amount) for r in rows))
				if new_total < ledger.outstanding:
					frappe.throw(
						_(
							"{0}: the new cheques ({1}) must cover the outstanding {2} of returned cheque {3}. "
							"Use a Settle operation for a partial payment."
						).format(label, new_total, ledger.outstanding, name)
					)
				self._coverage[name] = frappe._dict(kind=RETURNED, cheque=old, need=ledger.outstanding)

	def party_amount(self, amount: float) -> float:
		"""Cheque amount expressed in the party account currency."""
		if self.party_account_currency == self.currency:
			return self.party_round(amount)
		return self.party_round(flt(amount) * flt(self.exchange_rate))

	def party_round(self, amount) -> float:
		return round_amount(amount, self.party_account_currency)

	def cheque_round(self, amount) -> float:
		return round_amount(amount, self.currency)

	def validate_references(self):
		seen = set()
		config = self.config
		for ref in self.references:
			if not ref.reference_doctype:
				ref.reference_doctype = config.invoice
			if ref.reference_doctype != config.invoice:
				frappe.throw(_("Row #{0}: Only {1} can be allocated.").format(ref.idx, _(config.invoice)))
			if (ref.reference_doctype, ref.reference_name) in seen:
				frappe.throw(_("Row #{0}: {1} is allocated twice.").format(ref.idx, ref.reference_name))
			seen.add((ref.reference_doctype, ref.reference_name))

			invoice = frappe.db.get_value(
				ref.reference_doctype,
				ref.reference_name,
				[
					"docstatus",
					"company",
					f"{config.invoice_party} as party",
					f"{config.invoice_account} as account",
					"outstanding_amount",
					"due_date",
				],
				as_dict=True,
			)
			if (
				not invoice
				or invoice.docstatus != 1
				or invoice.company != self.company
				or invoice.party != self.party
				or invoice.account != self.party_account
			):
				frappe.throw(
					_(
						"Row #{0}: {1} must be a submitted invoice of {2} on account {3} in company {4}."
					).format(ref.idx, ref.reference_name, self.party, self.party_account, self.company)
				)
			ref.due_date = invoice.due_date
			ref.account_currency = self.party_account_currency
			ref.outstanding_amount = invoice.outstanding_amount
			if flt(ref.allocated_amount) <= 0:
				frappe.throw(_("Row #{0}: Allocated amount must be greater than zero.").format(ref.idx))
			if self.party_round(ref.allocated_amount) > self.party_round(invoice.outstanding_amount):
				frappe.throw(
					_("Row #{0}: Allocated amount {1} exceeds the outstanding {2} of {3}.").format(
						ref.idx, ref.allocated_amount, invoice.outstanding_amount, ref.reference_name
					)
				)

	def set_totals(self):
		self.total_amount = self.cheque_round(sum(flt(i.amount) for i in self.items))
		self.base_total_amount = round_amount(
			sum(
				round_amount(flt(i.amount) * flt(self.exchange_rate), self.company_currency)
				for i in self.items
			),
			self.company_currency,
		)
		self.total_party_amount = self.party_round(sum(self.party_amount(i.amount) for i in self.items))
		self.total_allocated_amount = self.party_round(sum(flt(r.allocated_amount) for r in self.references))
		split, _short = self.new_money_by_item()
		available = self.party_round(sum(left for _covered, left in split.values()))
		if self.total_allocated_amount > available:
			frappe.throw(
				_("Total allocated {0} cannot exceed the amount available for invoices {1}.").format(
					self.total_allocated_amount, available
				)
			)
		self.unallocated_amount = self.party_round(available - self.total_allocated_amount)

	def new_money_by_item(self) -> tuple[dict, dict]:
		"""Split each new cheque between the cheque it replaces and new money.

		Returns ``({item.idx: (covered, left)}, {replaced cheque: not covered})``.
		``covered`` and ``left`` are in the party account currency; ``not covered``
		is in the currency of the replaced cheque (Issued) or of the debt (Returned).
		Replaced cheques are consumed in row order."""
		need = {name: c.need for name, c in getattr(self, "_coverage", {}).items()}
		result = {}
		for item in self.items:
			covered = 0.0
			if item.replaces and item.replaces in need:
				kind = self._coverage[item.replaces].kind
				if kind == ISSUED:
					take = min(self.cheque_round(item.amount), need[item.replaces])  # cheque currency
					need[item.replaces] = self.cheque_round(need[item.replaces] - take)
					covered = self.party_amount(take)
				else:
					take = min(self.party_amount(item.amount), need[item.replaces])  # party currency
					need[item.replaces] = self.party_round(need[item.replaces] - take)
					covered = take
			result[item.idx] = (covered, self.party_round(self.party_amount(item.amount) - covered))
		return result, need

	def check_returned_cheques_limit(self):
		settings = get_settings(self.company)
		limit = settings.returned_cheques_limit
		if not limit:
			return
		count = frappe.db.count(
			CHEQUE_DIMENSION_DOCTYPE,
			{
				"company": self.company,
				"party_type": self.party_type,
				"party": self.party,
				"status": ("in", (RETURNED, PARTIALLY_SETTLED, UNDER_INSTALLMENT)),
			},
		)
		if count < limit:
			return
		message = _("{0} has {1} unsettled returned cheques (limit {2}).").format(
			frappe.bold(self.party_name), count, limit
		)
		if settings.returned_cheques_action == LIMIT_ACTION_BLOCK:
			frappe.throw(message, title=_("Returned Cheques Limit"))
		frappe.msgprint(message, indicator="orange", alert=True)

	# ------------------------------------------------------------------
	# Receive (IN-01) / Issue (OUT-01) / Replace (OUT-04)
	# ------------------------------------------------------------------
	def clearing_account(self) -> str:
		if self.entry_type == RECEIVE:
			return get_account(self.company, ACC_IN_SAFE, currency=self.currency)
		return get_account(self.company, ACC_NOTES_PAYABLE, bank_account=self.company_bank_account)

	def register_cheques(self):
		clearing = self.clearing_account()
		receive = self.entry_type == RECEIVE

		replaced = {}
		for name in self.get_replaced_cheques():
			old = lock_cheque(name)
			validate_transition(old.direction, old.status, OP_REPLACE)
			replaced[name] = old
			previous = snapshot(old)
			for item in self.items:
				if item.replaces == name:
					item.replaced_previous_values = previous
					item.db_set("replaced_previous_values", previous)
		self.validate_replacements()  # re-check against the locked state

		cheques = [self.create_cheque(item) for item in self.items]
		by_idx = {item.idx: cheque for item, cheque in zip(self.items, cheques, strict=True)}

		journal = ChequeJournal(
			self.company,
			self.posting_date,
			self,
			_("[{0}] {1} cheques: {2}").format(self.name, _(self.entry_type), self.party_name),
			cheque_no=self.items[0].cheque_no if len(self.items) == 1 else self.name,
			cheque_date=self.items[0].due_date if len(self.items) == 1 else self.posting_date,
		)
		party = {"party_type": self.party_type, "party": self.party}
		party_side = "credit" if receive else "debit"
		cheque_side = "debit" if receive else "credit"

		# 1. the new cheques in the clearing account (A1 / L1)
		for item, cheque in zip(self.items, cheques, strict=True):
			journal.add(clearing, cheque.name, **{cheque_side: item.amount}, exchange_rate=self.exchange_rate)

		# 2. what each new cheque pays: a replaced cheque first, then invoices / advance
		split, not_covered = self.new_money_by_item()
		for item in self.items:
			cheque = by_idx[item.idx]
			covered, _left = split[item.idx]
			if covered and self._coverage[item.replaces].kind != ISSUED:
				old = replaced[item.replaces]
				journal.add(
					self.party_account,
					cheque.name,
					debit=covered,
					exchange_rate=get_ledger_exchange_rate(
						old.return_journal_entry, old.party_account, old.name
					),
					reference_type="Journal Entry",
					reference_name=old.return_journal_entry,
					**party,
				)

		allocations = self.get_allocations({idx: left for idx, (_c, left) in split.items()})
		for item in self.items:
			for reference, amount in allocations[item.idx]:
				journal.add(
					self.party_account,
					by_idx[item.idx].name,
					**{party_side: amount},
					exchange_rate=self.party_rate(reference),
					reference_type=reference.reference_doctype if reference else None,
					reference_name=reference.reference_name if reference else None,
					is_advance="No" if reference else "Yes",
					**party,
				)

		# 3. the replaced issued cheques leave L1; any part not re-issued is owed again
		for name, coverage in self._coverage.items():
			if coverage.kind != ISSUED:
				continue
			old = replaced[name]
			old_clearing = get_account(self.company, ACC_NOTES_PAYABLE, bank_account=old.company_bank_account)
			book = get_book_value(old, old_clearing, credit=True)
			journal.add(old_clearing, old.name, debit=old.amount, base_amount=book.base_amount, clears=True)
			short = not_covered[name]
			if short > 0:
				journal.add(
					self.party_account,
					old.name,
					credit=self.party_amount(short),
					exchange_rate=self.party_rate(None),
					**party,
				)

		# 4. one exchange difference row per group (a new cheque with what it replaces)
		groups = {}
		for item in self.items:
			groups.setdefault(item.replaces or by_idx[item.idx].name, set()).add(by_idx[item.idx].name)
		for key, members in groups.items():
			journal.add_exchange_difference(key, members | ({key} if key in replaced else set()))
		je = journal.post()

		self.db_set("journal_entry", je.name)
		for item, cheque in zip(self.items, cheques, strict=True):
			item.db_set("cheque", cheque.name)
			cheque.journal_entry = je.name
			cheque.history[-1].journal_entry = je.name
			save_cheque(cheque)

		for name, old in replaced.items():
			first_new = next(by_idx[i.idx].name for i in self.items if i.replaces == name)
			apply_operation(
				old,
				OP_REPLACE,
				self,
				self.posting_date,
				values={"replaced_by": first_new, "location": LOC_NONE, "outstanding_amount": 0},
				journal_entry=je.name,
				remarks=_("Replaced by {0}").format(
					", ".join(by_idx[i.idx].name for i in self.items if i.replaces == name)
				),
			)

	def create_cheque(self, item):
		receive = self.entry_type == RECEIVE
		values = {
			"doctype": CHEQUE_DIMENSION_DOCTYPE,
			"direction": self.config.direction,
			"cheque_no": item.cheque_no,
			"amount": item.amount,
			"amount_in_words": money_in_words(item.amount, self.currency),
			"currency": self.currency,
			"status": IN_SAFE if receive else ISSUED,
			"location": LOC_SAFE if receive else LOC_PARTY,
			"due_date": item.due_date,
			"company": self.company,
			"party_type": self.party_type,
			"party": self.party,
			"party_name": self.party_name,
			"original_customer": self.party if self.party_type == "Customer" else None,
			"party_account": self.party_account,
			"party_account_currency": self.party_account_currency,
			"bank_branch": item.bank_branch,
			"exchange_rate": self.exchange_rate,
			"base_amount": round_amount(flt(item.amount) * flt(self.exchange_rate), self.company_currency),
			"replaces": item.replaces,
			"source_doctype": self.doctype,
			"source_name": self.name,
			"remarks": item.remarks,
		}
		if receive:
			values.update(
				bank=item.bank,
				drawer_account_no=item.drawer_account_no,
				drawer_name=item.drawer_name,
				issue_date=item.issue_date,
				receipt_date=self.posting_date,
			)
		else:
			bank = frappe.db.get_value(
				"Bank Account", self.company_bank_account, ["bank", "bank_account_no"], as_dict=True
			)
			values.update(
				bank=bank.bank,
				drawer_account_no=bank.bank_account_no,
				drawer_name=frappe.get_cached_value("Company", self.company, "company_name"),
				issue_date=item.issue_date or self.posting_date,
				company_bank_account=self.company_bank_account,
			)
		cheque = frappe.get_doc(values)
		cheque.append(
			"history",
			history_row(cheque, self.config.operation, None, cheque.status, self, self.posting_date),
		)
		with engine_write(cheque):
			cheque.insert(ignore_permissions=True)
		return cheque

	def party_rate(self, reference) -> float:
		if self.party_account_currency == self.company_currency:
			return 1
		if reference:
			# Journal Entry books a foreign invoice reference at the invoice rate
			return flt(
				frappe.db.get_value(reference.reference_doctype, reference.reference_name, "conversion_rate")
			)
		return self.exchange_rate

	def get_allocations(self, available: dict | None = None) -> dict:
		"""Split what each cheque leaves for invoices (party currency) over the
		references, oldest row first; the rest is an advance.

		Returns ``{item.idx: [(reference or None, amount), ...]}``.
		"""
		if available is None:
			available = {idx: left for idx, (_c, left) in self.new_money_by_item()[0].items()}
		remaining = [[ref, self.party_round(ref.allocated_amount)] for ref in self.references]
		result = {}
		for item in self.items:
			left = self.party_round(available[item.idx])
			parts = []
			for slot in remaining:
				if left <= 0:
					break
				if slot[1] <= 0:
					continue
				amount = min(left, slot[1])
				parts.append((slot[0], amount))
				slot[1] = self.party_round(slot[1] - amount)
				left = self.party_round(left - amount)
			if left > 0:
				parts.append((None, left))
			result[item.idx] = parts
		return result

	# ------------------------------------------------------------------
	# Cancel (IN-10 / OUT-06)
	# ------------------------------------------------------------------
	def cancel_cheques(self):
		cheques = [lock_cheque(item.cheque) for item in self.items if item.cheque]
		replaced = {name: lock_cheque(name) for name in self.get_replaced_cheques()}
		for cheque in cheques:
			validate_transition(cheque.direction, cheque.status, OP_CANCEL)
			validate_is_latest(cheque, self)
		for old in replaced.values():
			validate_is_latest(old, self)

		cancel_journal_entry(self.journal_entry)
		for cheque in cheques:
			apply_operation(
				cheque,
				OP_CANCEL,
				self,
				today(),
				values={"location": LOC_NONE},
				journal_entry=self.journal_entry,
				remarks=_("Cheque Entry cancelled"),
			)
		for name, old in replaced.items():
			previous = next(i.replaced_previous_values for i in self.items if i.replaces == name)
			old = reverse_operation(old, self, previous, today())
			sync_outstanding(old, today(), self)
