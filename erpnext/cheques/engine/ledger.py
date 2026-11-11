# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Read cheque balances back from the ledgers.

- GL Entry (through the cheque dimension) gives the book value of a cheque in
  each clearing account.
- Payment Ledger Entry gives the outstanding of a returned cheque: everything
  matched against its return Journal Entry, from inside or outside the module.
"""

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import flt

from erpnext.cheques.constants import CHEQUE_DIMENSION_FIELD
from erpnext.cheques.engine.precision import currency_precision


def _precisions(account: str) -> tuple[int, int]:
	"""(account currency precision, company currency precision) of ``account``."""
	currency, company = frappe.get_cached_value("Account", account, ["account_currency", "company"])
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	return currency_precision(currency), currency_precision(company_currency)


def get_gl_balance(cheque: str, account: str) -> frappe._dict:
	"""Balance (debit - credit) of ``cheque`` in ``account``, in account and company currency."""
	gle = frappe.qb.DocType("GL Entry")
	row = (
		frappe.qb.from_(gle)
		.select(
			Sum(gle.debit_in_account_currency - gle.credit_in_account_currency).as_("amount"),
			Sum(gle.debit - gle.credit).as_("base_amount"),
		)
		.where((gle[CHEQUE_DIMENSION_FIELD] == cheque) & (gle.account == account) & (gle.is_cancelled == 0))
	).run(as_dict=True)[0]
	p, bp = _precisions(account)
	return frappe._dict(amount=flt(row.amount, p), base_amount=flt(row.base_amount, bp))


def get_gl_balances(cheque: str) -> dict[str, frappe._dict]:
	"""Non-zero balances of ``cheque`` per account."""
	gle = frappe.qb.DocType("GL Entry")
	rows = (
		frappe.qb.from_(gle)
		.select(
			gle.account,
			Sum(gle.debit_in_account_currency - gle.credit_in_account_currency).as_("amount"),
			Sum(gle.debit - gle.credit).as_("base_amount"),
		)
		.where((gle[CHEQUE_DIMENSION_FIELD] == cheque) & (gle.is_cancelled == 0))
		.groupby(gle.account)
	).run(as_dict=True)
	result = {}
	for r in rows:
		p, bp = _precisions(r.account)
		balance = frappe._dict(amount=flt(r.amount, p), base_amount=flt(r.base_amount, bp))
		if balance.amount or balance.base_amount:
			result[r.account] = balance
	return result


def get_book_value(cheque, account: str, credit: bool = False) -> frappe._dict:
	"""Book value of the cheque in ``account`` with the rate to move it out at.

	``credit`` is True for liability accounts (issued cheques, L1 / L2), whose
	balance is a credit. The full face amount must be there; anything else means
	the ledger and the cheque status disagree, and nothing may be posted on top.
	"""
	balance = get_gl_balance(cheque.name, account)
	sign = -1 if credit else 1
	precision = currency_precision(cheque.currency)
	if (
		flt(balance.amount * sign, precision) != flt(cheque.amount, precision)
		or balance.base_amount * sign <= 0
	):
		frappe.throw(
			_(
				"Cheque {0} should carry {1} in account {2}, but the ledger shows {3}. "
				"Run the Cheque GL Reconciliation before continuing."
			).format(frappe.bold(cheque.name), cheque.amount, frappe.bold(account), balance.amount)
		)
	balance.exchange_rate = balance.base_amount / balance.amount
	return balance


def get_return_debt(return_journal_entry: str, party_type: str, party: str, account: str) -> frappe._dict:
	"""Debt created by the return journal and what is still outstanding on it,
	both in the party account currency."""
	ple = frappe.qb.DocType("Payment Ledger Entry")
	rows = (
		frappe.qb.from_(ple)
		.select(ple.voucher_no, ple.amount_in_account_currency)
		.where(
			(ple.against_voucher_type == "Journal Entry")
			& (ple.against_voucher_no == return_journal_entry)
			& (ple.party_type == party_type)
			& (ple.party == party)
			& (ple.account == account)
			& (ple.delinked == 0)
		)
	).run(as_dict=True)
	debt = sum(
		flt(r.amount_in_account_currency)
		for r in rows
		if r.voucher_no == return_journal_entry and flt(r.amount_in_account_currency) > 0
	)
	outstanding = sum(flt(r.amount_in_account_currency) for r in rows)
	p, _bp = _precisions(account)
	return frappe._dict(debt=flt(debt, p), outstanding=flt(outstanding, p))


def get_return_settlements(return_journal_entry: str) -> list[str]:
	"""Vouchers (other than the return journal itself) matched against it."""
	ple = frappe.qb.DocType("Payment Ledger Entry")
	return [
		r[0]
		for r in (
			frappe.qb.from_(ple)
			.select(ple.voucher_no)
			.distinct()
			.where(
				(ple.against_voucher_type == "Journal Entry")
				& (ple.against_voucher_no == return_journal_entry)
				& (ple.voucher_no != return_journal_entry)
				& (ple.delinked == 0)
			)
		).run()
	]


def get_ledger_exchange_rate(journal_entry: str, account: str, cheque: str) -> float:
	"""Exchange rate of the row of ``journal_entry`` that booked ``account`` for ``cheque``
	(the debt row of a return journal: a debit for a customer, a credit for a supplier)."""
	rate = frappe.db.get_value(
		"Journal Entry Account",
		{"parent": journal_entry, "account": account, CHEQUE_DIMENSION_FIELD: cheque},
		"exchange_rate",
		order_by="idx asc",
	)
	return flt(rate) or 1


def get_returned_cheque_debt_row(cheque) -> frappe._dict:
	"""The party row of the return journal that charged back the cheque itself.

	The return journal books the cheque amount first and any recovered charges in
	a later row, so the first party row is the cheque's own debt. Returns its
	amount in the party account currency, its rate and its company currency value.
	"""
	row = frappe.db.get_value(
		"Journal Entry Account",
		{
			"parent": cheque.return_journal_entry,
			"account": cheque.party_account,
			CHEQUE_DIMENSION_FIELD: cheque.name,
		},
		[
			"debit_in_account_currency",
			"credit_in_account_currency",
			"debit",
			"credit",
			"exchange_rate",
		],
		as_dict=True,
		order_by="idx asc",
	)
	if not row:
		frappe.throw(_("Return journal of cheque {0} has no party row.").format(cheque.name))
	p, bp = _precisions(cheque.party_account)
	return frappe._dict(
		amount=flt(row.debit_in_account_currency or row.credit_in_account_currency, p),
		base_amount=flt(row.debit or row.credit, bp),
		exchange_rate=flt(row.exchange_rate) or 1,
	)


def get_return_journals(cheque) -> list[frappe._dict]:
	"""Every debt the cheque created on its party, oldest first.

	A cheque can be returned, deposited again and returned again; each return
	journal stays a debt of its own (e.g. charges recovered on an earlier return).
	Built from the history and the Payment Ledger, so it is always current.
	"""
	from erpnext.cheques.engine.state_machine import (
		OP_RESCIND_ENDORSEMENT,
		OP_RETURN,
		OP_TRANSFER_TO_CUSTOMER,
	)

	result = []
	for row in cheque.history:
		if row.is_reverted or row.operation not in (
			OP_RETURN,
			OP_TRANSFER_TO_CUSTOMER,
			OP_RESCIND_ENDORSEMENT,
		):
			continue
		if not row.journal_entry:
			continue
		ledger = get_return_debt(row.journal_entry, cheque.party_type, cheque.party, cheque.party_account)
		result.append(
			frappe._dict(
				journal_entry=row.journal_entry,
				posting_date=row.posting_date,
				operation=row.operation,
				debt=ledger.debt,
				outstanding=ledger.outstanding,
				is_current=row.journal_entry == cheque.return_journal_entry,
			)
		)
	return result


def get_return_charges(cheque) -> list[frappe._dict]:
	"""Every return charge recovered from the party on this cheque, oldest first.

	In a return journal the first party row is the cheque's own debt; any later
	party row with the cheque dimension is a charge recovered from the customer
	(IN-04). For an installment cheque the charge is on the customer receivable,
	not on the plan (R2), so it is a debt of its own; on the same account as the
	cheque's debt it is part of that debt's outstanding.
	"""
	from erpnext.cheques.constants import INCOMING
	from erpnext.cheques.engine.state_machine import OP_RETURN, OP_TRANSFER_TO_CUSTOMER

	if cheque.direction != INCOMING:
		return []
	result = []
	for row in cheque.history:
		if (
			row.is_reverted
			or row.operation not in (OP_RETURN, OP_TRANSFER_TO_CUSTOMER)
			or not row.journal_entry
		):
			continue
		party_rows = frappe.get_all(
			"Journal Entry Account",
			filters={
				"parent": row.journal_entry,
				CHEQUE_DIMENSION_FIELD: cheque.name,
				"party_type": cheque.party_type,
				"party": cheque.party,
			},
			fields=["account", "debit_in_account_currency", "credit_in_account_currency", "debit", "idx"],
			order_by="idx asc",
		)
		debt_row = next((r for r in party_rows if flt(r.debit_in_account_currency) > 0), None)
		for r in party_rows:
			if r is debt_row or flt(r.debit_in_account_currency) <= 0:
				continue
			p, bp = _precisions(r.account)
			charge = frappe._dict(
				journal_entry=row.journal_entry,
				posting_date=row.posting_date,
				operation=row.operation,
				account=r.account,
				account_currency=frappe.get_cached_value("Account", r.account, "account_currency"),
				amount=flt(r.debit_in_account_currency, p),
				base_amount=flt(r.debit, bp),
				is_current=row.journal_entry == cheque.return_journal_entry,
				separate_debt=bool(debt_row) and r.account != debt_row.account,
				outstanding=None,
			)
			if charge.separate_debt:
				charge.outstanding = get_return_debt(
					row.journal_entry, cheque.party_type, cheque.party, r.account
				).outstanding
			result.append(charge)
	return result
