# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Build and post the Journal Entries of the cheque engine.

Every row carries the cheque accounting dimension, and every journal points to
the cheque document that created it. Amounts are given in the account currency
together with an explicit exchange rate:

- internal moves (safe -> bank) use the book rate of the cheque, so revaluations
  done in between are preserved;
- settlements with the outside world (collection, return, payment) use the rate
  of the operation date.

When both sides differ in company currency, one exchange gain / loss row is added
to the same journal, so every journal is balanced in both currencies.
"""

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.cheques.constants import (
	CHEQUE_DIMENSION_FIELD,
	JE_REFERENCE_NAME_FIELD,
	JE_REFERENCE_TYPE_FIELD,
)
from erpnext.cheques.doctype.cheque.cheque import engine_write
from erpnext.cheques.engine.accounts import get_settings
from erpnext.cheques.engine.precision import currency_precision, solve_exchange_rate


class ChequeLedgerResidue(frappe.ValidationError):
	pass


def get_cost_center(company: str) -> str:
	return get_settings(company).cost_center or frappe.get_cached_value("Company", company, "cost_center")


def get_account_currency(account: str) -> str:
	return frappe.get_cached_value("Account", account, "account_currency")


def get_exchange_gain_loss_account(company: str) -> str:
	account = frappe.get_cached_value("Company", company, "exchange_gain_loss_account")
	if not account:
		frappe.throw(
			_("Please set the Exchange Gain / Loss Account in company {0}.").format(frappe.bold(company))
		)
	return account


class ChequeJournal:
	"""Collects rows and posts one Journal Entry for the cheque engine."""

	def __init__(
		self,
		company: str,
		posting_date,
		reference_doc,
		title: str,
		cheque_no: str | None = None,
		cheque_date=None,
	):
		self.company = company
		self.company_currency = frappe.get_cached_value("Company", company, "default_currency")
		self.posting_date = posting_date
		self.reference_doc = reference_doc
		self.title = title
		self.cheque_no = cheque_no
		self.cheque_date = cheque_date
		self.base_precision = currency_precision(self.company_currency)
		self.rows: list[dict] = []
		# (cheque, account) pairs this journal must leave at exactly zero
		self.clearing_exits: set[tuple[str, str]] = set()

	# ------------------------------------------------------------------
	def add(
		self,
		account: str,
		cheque: str,
		debit: float = 0,
		credit: float = 0,
		exchange_rate: float = 1,
		party_type: str | None = None,
		party: str | None = None,
		reference_type: str | None = None,
		reference_name: str | None = None,
		is_advance: str | None = None,
		cost_center: str | None = None,
		remark: str | None = None,
		base_amount: float | None = None,
		clears: bool = False,
	):
		"""``debit`` / ``credit`` are in the currency of ``account``.

		``base_amount``: book the row at exactly this company currency value (the
		rate is derived). ``clears``: the cheque leaves ``account`` completely; the
		journal is rejected if anything, even a rounding residue, stays behind.
		"""
		currency = get_account_currency(account)
		precision = currency_precision(currency)
		debit, credit = flt(debit, precision), flt(credit, precision)
		if debit < 0 or credit < 0:
			frappe.throw(_("Cheque journal amounts cannot be negative."))
		if not debit and not credit:
			return
		if currency == self.company_currency:
			exchange_rate = 1
		elif base_amount is not None:
			exchange_rate = solve_exchange_rate(debit or credit, base_amount, self.base_precision)
		if clears:
			self.clearing_exits.add((cheque, account))
		if not flt(exchange_rate):
			frappe.throw(_("Exchange rate is required for account {0}.").format(account))
		self.rows.append(
			{
				"account": account,
				"account_currency": currency,
				"debit_in_account_currency": debit,
				"credit_in_account_currency": credit,
				"exchange_rate": flt(exchange_rate),
				"party_type": party_type,
				"party": party,
				"reference_type": reference_type,
				"reference_name": reference_name,
				"is_advance": is_advance or "No",
				"cost_center": cost_center,
				"user_remark": remark,
				CHEQUE_DIMENSION_FIELD: cheque,
			}
		)

	def base(self, row: dict) -> float:
		"""Company currency amount exactly as Journal Entry computes it (debit positive)."""
		p = self.base_precision
		debit = flt(flt(row["debit_in_account_currency"]) * flt(row["exchange_rate"]), p)
		credit = flt(flt(row["credit_in_account_currency"]) * flt(row["exchange_rate"]), p)
		return flt(debit - credit, p)

	def add_exchange_difference(self, cheque: str, members: set[str] | None = None):
		"""Balance in company currency the rows of ``members`` (default: ``cheque``)
		with one gain / loss row carrying the dimension ``cheque``."""
		members = members or {cheque}
		difference = flt(
			sum(self.base(r) for r in self.rows if r[CHEQUE_DIMENSION_FIELD] in members), self.base_precision
		)
		if not difference:
			return
		account = get_exchange_gain_loss_account(self.company)
		self.add(
			account,
			cheque,
			debit=-difference if difference < 0 else 0,
			credit=difference if difference > 0 else 0,
			cost_center=get_cost_center(self.company),
			remark=_("Exchange difference"),
		)

	# ------------------------------------------------------------------
	def post(self):
		"""Insert and submit the Journal Entry. Returns the submitted document."""
		if not self.rows:
			return None
		cost_center = get_cost_center(self.company)
		for row in self.rows:
			if not row["cost_center"] and frappe.get_cached_value(
				"Account", row["account"], "report_type"
			) == ("Profit and Loss"):
				row["cost_center"] = cost_center

		total = flt(sum(self.base(r) for r in self.rows), self.base_precision)
		if total:
			frappe.throw(
				_("Cheque journal {0} is not balanced in company currency (difference {1}).").format(
					self.title, total
				)
			)

		je = frappe.new_doc("Journal Entry")
		je.update(
			{
				"voucher_type": "Journal Entry",
				"company": self.company,
				"posting_date": self.posting_date,
				"multi_currency": int(any(r["account_currency"] != self.company_currency for r in self.rows)),
				"cheque_no": self.cheque_no,
				"cheque_date": self.cheque_date if self.cheque_no else None,
				"user_remark": self.title,
				JE_REFERENCE_TYPE_FIELD: self.reference_doc.doctype,
				JE_REFERENCE_NAME_FIELD: self.reference_doc.name,
			}
		)
		for row in self.rows:
			je.append("accounts", row)

		# A returned cheque increases what the customer owes in the ledger, but it is a
		# fact reported by the bank, not a sale: the credit limit must never block it.
		je.check_credit_limit = lambda: None

		je.flags.ignore_permissions = True
		with engine_write(je):
			je.insert()
			je.submit()
		self.validate_clearing_exits()
		return je

	def validate_clearing_exits(self):
		"""A cheque that left a clearing account must leave nothing behind there,
		neither in the account currency nor in the company currency."""
		from erpnext.cheques.engine.ledger import get_gl_balance

		for cheque, account in sorted(self.clearing_exits):
			balance = get_gl_balance(cheque, account)
			if balance.amount or balance.base_amount:
				frappe.throw(
					_("Cheque {0} would leave a residue of {1} / {2} (company currency) in {3}.").format(
						cheque, balance.amount, balance.base_amount, account
					),
					ChequeLedgerResidue,
				)


def cancel_journal_entry(name: str | None):
	if not name:
		return
	je = frappe.get_doc("Journal Entry", name)
	if je.docstatus != 1:
		return
	from erpnext.cheques.engine.revaluation import validate_no_revaluation_after

	validate_no_revaluation_after(je)
	je.flags.ignore_permissions = True
	with engine_write(je):
		je.cancel()
