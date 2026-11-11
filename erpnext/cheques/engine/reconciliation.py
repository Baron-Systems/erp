# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Reconciliation of the cheque module with the General Ledger (Phase 5).

Read only: nothing here posts or corrects an entry. A difference is shown with
its cause so that the accountant decides how to treat it (decision 2026-11-11:
no automatic correcting entries before an approved accounting treatment).

1. Clearing accounts (A1, A2, A7, L2, L1): every cheque must sit, at its face
   value, exactly on the accounts its status implies, and nowhere else.
2. Installments receivable (A6): per plan and per cheque, the open debt from the
   Payment Ledger against the GL balance on the cheque dimension. A payment
   matched from outside the module (Payment Entry, Payment Reconciliation) has
   no cheque dimension: the plan is right (Payment Ledger), but the GL balance of
   the cheques stays on their dimension. Those credits are listed one by one.
"""

import frappe
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import flt

from erpnext.cheques.constants import (
	ACC_ENDORSED_WR_ASSET,
	ACC_ENDORSED_WR_LIABILITY,
	ACC_IN_SAFE,
	ACC_INSTALLMENTS_RECEIVABLE,
	ACC_NOTES_PAYABLE,
	ACC_SETTLEMENT_ASSETS,
	ACC_UNDER_COLLECTION,
	CHEQUE_DIMENSION_DOCTYPE,
	CHEQUE_DIMENSION_FIELD,
	CLEARING_ACCOUNT_ROLES,
	DEPOSITED,
	ENDORSED_RETURNED,
	ENDORSED_WR,
	IN_SAFE,
	ISSUED,
)
from erpnext.cheques.engine.precision import currency_precision, round_amount

# A6 is a receivable (checked per plan below); A5 holds the fair value of an asset
# taken in settlement: neither carries a cheque at its face value.
NOT_FACE_VALUE_ROLES = (ACC_INSTALLMENTS_RECEIVABLE, ACC_SETTLEMENT_ASSETS)


# ---------------------------------------------------------------------------
# 1. clearing accounts
# ---------------------------------------------------------------------------
def get_clearing_accounts(company: str) -> set[str]:
	if not frappe.db.exists("Cheque Settings", company):
		return set()
	settings = frappe.get_doc("Cheque Settings", company)
	return {
		row.get(role)
		for table in ("currency_accounts", "bank_accounts")
		for row in settings.get(table)
		for role in CLEARING_ACCOUNT_ROLES
		if row.get(role) and role not in NOT_FACE_VALUE_ROLES
	}


def expected_holdings(cheque) -> dict[str, int]:
	"""Clearing accounts that must carry the cheque in its status, with the sign:
	an asset a debit (+1), a liability a credit (-1). Every other clearing account
	must be zero for the cheque."""
	from erpnext.cheques.engine.accounts import get_account

	def acc(role, **kw):
		return get_account(cheque.company, role, **kw)

	currency, bank = cheque.currency, cheque.company_bank_account
	if cheque.status == IN_SAFE:
		return {acc(ACC_IN_SAFE, currency=currency): 1}
	if cheque.status == DEPOSITED:
		return {acc(ACC_UNDER_COLLECTION, bank_account=bank): 1} if bank else {}
	if cheque.status == ISSUED:
		return {acc(ACC_NOTES_PAYABLE, bank_account=bank): -1} if bank else {}
	if cheque.status == ENDORSED_WR:
		return {
			acc(ACC_ENDORSED_WR_ASSET, currency=currency): 1,
			acc(ACC_ENDORSED_WR_LIABILITY, currency=currency): -1,
		}
	if cheque.status == ENDORSED_RETURNED:
		return {acc(ACC_ENDORSED_WR_ASSET, currency=currency): 1}
	return {}


HOLDING_STATUSES = (IN_SAFE, DEPOSITED, ISSUED, ENDORSED_WR, ENDORSED_RETURNED)


def get_clearing_differences(company: str, cheque: str | None = None, only_differences: bool = True):
	"""Rows (cheque, account, expected, GL balance, difference) for the clearing
	accounts of ``company``, plus GL on those accounts without a cheque dimension."""
	accounts = get_clearing_accounts(company)
	if not accounts:
		return []
	gle = frappe.qb.DocType("GL Entry")
	query = (
		frappe.qb.from_(gle)
		.select(
			gle[CHEQUE_DIMENSION_FIELD].as_("cheque"),
			gle.account,
			Sum(gle.debit_in_account_currency - gle.credit_in_account_currency).as_("amount"),
			Sum(gle.debit - gle.credit).as_("base_amount"),
		)
		.where((gle.company == company) & (gle.account.isin(list(accounts))) & (gle.is_cancelled == 0))
		.groupby(gle[CHEQUE_DIMENSION_FIELD], gle.account)
	)
	if cheque:
		query = query.where(gle[CHEQUE_DIMENSION_FIELD] == cheque)
	base_precision = currency_precision(frappe.get_cached_value("Company", company, "default_currency"))
	balances = {}
	for r in query.run(as_dict=True):
		balances[(r.cheque or "", r.account)] = r

	filters = {"company": company, "status": ("in", HOLDING_STATUSES)}
	if cheque:
		filters = {"name": cheque}
	names = {r.cheque for r in balances.values() if r.cheque} | set(
		frappe.get_all(CHEQUE_DIMENSION_DOCTYPE, filters=filters, pluck="name")
	)

	rows = []
	for name in sorted(names):
		doc = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, name)
		expected = {a: s * flt(doc.amount) for a, s in expected_holdings(doc).items()}
		for account in sorted(set(expected) | {a for (c, a) in balances if c == name}):
			gl = balances.get((name, account)) or frappe._dict(amount=0, base_amount=0)
			currency = frappe.get_cached_value("Account", account, "account_currency")
			row = frappe._dict(
				cheque=name,
				cheque_no=doc.cheque_no,
				direction=doc.direction,
				status=doc.status,
				party_type=doc.party_type,
				party=doc.party,
				account=account,
				currency=currency,
				expected=round_amount(expected.get(account, 0), currency),
				gl_balance=round_amount(gl.amount, currency),
				gl_base_balance=flt(gl.base_amount, base_precision),
			)
			if not (row.expected or row.gl_balance or row.gl_base_balance):
				continue  # an account the cheque passed through and left
			row.difference = round_amount(row.gl_balance - row.expected, currency)
			row.cause = _clearing_cause(row, doc)
			if row.difference or not only_differences:
				rows.append(row)

	if not cheque:
		for (name, account), gl in sorted(balances.items()):
			if name:
				continue
			currency = frappe.get_cached_value("Account", account, "account_currency")
			amount = round_amount(gl.amount, currency)
			base = flt(gl.base_amount, base_precision)
			if amount or base or not only_differences:
				rows.append(
					frappe._dict(
						cheque=None,
						account=account,
						currency=currency,
						expected=0,
						gl_balance=amount,
						gl_base_balance=base,
						difference=amount,
						cause="Entries without a cheque dimension",
					)
				)
	return rows


def _clearing_cause(row, doc) -> str:
	if not row.difference:
		return ""
	if not row.expected:
		return f"Balance left on an account the cheque should have left ({doc.status})"
	if not row.gl_balance:
		return f"The cheque is {doc.status} but the account carries nothing for it"
	return "Balance differs from the cheque amount"


# ---------------------------------------------------------------------------
# 2. installments receivable (A6)
# ---------------------------------------------------------------------------
def get_plan_gl_reconciliation(plan) -> frappe._dict:
	"""A6 of one plan: Payment Ledger (what the plan says is owed) against GL.

	- ``cheques``: per cheque dimension: open debt from the Payment Ledger
	  (external credits allocated in R3 order), GL balance on the dimension,
	  and the part of the external credits that GL does not show on it
	- ``external``: credits against the plan's debt journals without a cheque
	  dimension (one row per voucher)
	- the plan reconciles when GL on the dimensions + external credits = open debt
	"""
	from erpnext.cheques.engine.installments import (
		get_debt_journals,
		get_installment_cheques,
		get_open_debts,
	)

	currency = plan.currency
	journals = get_debt_journals(plan)
	debts = get_open_debts(plan)
	cheque_names = [r.cheque for r in plan.cheques] + [
		c.name for c in get_installment_cheques(plan.name) if c.name not in {r.cheque for r in plan.cheques}
	]
	gle = frappe.qb.DocType("GL Entry")
	base = (
		(gle.account == plan.installments_account)
		& (gle.party_type == "Customer")
		& (gle.party == plan.customer)
		& (gle.is_cancelled == 0)
	)
	gl = dict(
		(
			frappe.qb.from_(gle)
			.select(
				gle[CHEQUE_DIMENSION_FIELD],
				Sum(gle.debit_in_account_currency - gle.credit_in_account_currency),
			)
			.where(base & gle[CHEQUE_DIMENSION_FIELD].isin(cheque_names or [""]))
			.groupby(gle[CHEQUE_DIMENSION_FIELD])
		).run()
	)
	external = (
		frappe.qb.from_(gle)
		.select(
			gle.voucher_type,
			gle.voucher_no,
			gle.posting_date,
			gle.against_voucher.as_("debt_journal_entry"),
			Sum(gle.debit_in_account_currency - gle.credit_in_account_currency).as_("amount"),
		)
		.where(
			base
			& (IfNull(gle[CHEQUE_DIMENSION_FIELD], "") == "")
			& (gle.against_voucher_type == "Journal Entry")
			& gle.against_voucher.isin(journals or [""])
		)
		.groupby(gle.voucher_type, gle.voucher_no, gle.posting_date, gle.against_voucher)
		.orderby(gle.posting_date)
	).run(as_dict=True)
	for row in external:
		row.amount = round_amount(row.amount, currency)
	external = [r for r in external if r.amount]

	open_by_cheque = {}
	for debt in debts:
		open_by_cheque[debt.cheque] = flt(open_by_cheque.get(debt.cheque)) + flt(debt.amount)
	original = {r.cheque for r in plan.cheques}
	cheques = []
	for name in cheque_names:
		ple_open = round_amount(open_by_cheque.get(name, 0), currency)
		gl_balance = round_amount(gl.get(name, 0), currency)
		row = frappe._dict(
			cheque=name,
			role="Original" if name in original else "Installment",
			ple_open=ple_open,
			gl_balance=gl_balance,
			difference=round_amount(gl_balance - ple_open, currency),
		)
		if row.ple_open or row.gl_balance or row.difference:
			cheques.append(row)

	ple_open = round_amount(sum(flt(d.amount) for d in debts), currency)
	gl_dimension = round_amount(sum(flt(v) for v in gl.values()), currency)
	external_total = round_amount(sum(r.amount for r in external), currency)
	return frappe._dict(
		plan=plan.name,
		customer=plan.customer,
		currency=currency,
		account=plan.installments_account,
		status=plan.status,
		ple_open=ple_open,
		gl_balance=gl_dimension,
		external=external_total,
		external_rows=external,
		cheques=cheques,
		difference=round_amount(gl_dimension - ple_open, currency),
		# what is left unexplained once the external credits are accounted for
		unexplained=round_amount(gl_dimension + external_total - ple_open, currency),
	)


def get_unlinked_a6_balances(company: str, customer: str | None = None) -> list[frappe._dict]:
	"""A6 balances per (account, customer) that no submitted plan explains."""
	from erpnext.cheques.engine.installments import PLAN

	settings = frappe.db.exists("Cheque Settings", company) and frappe.get_doc("Cheque Settings", company)
	accounts = {r.get(ACC_INSTALLMENTS_RECEIVABLE) for r in (settings.currency_accounts if settings else [])}
	accounts.discard(None)
	if not accounts:
		return []
	gle = frappe.qb.DocType("GL Entry")
	query = (
		frappe.qb.from_(gle)
		.select(gle.account, gle.party, Sum(gle.debit_in_account_currency - gle.credit_in_account_currency))
		.where((gle.account.isin(list(accounts))) & (gle.is_cancelled == 0) & (gle.party_type == "Customer"))
		.groupby(gle.account, gle.party)
	)
	if customer:
		query = query.where(gle.party == customer)
	explained = {}
	plan_filters = {"company": company, "docstatus": 1}
	if customer:
		plan_filters["customer"] = customer
	for name in frappe.get_all(PLAN, filters=plan_filters, pluck="name"):
		r = get_plan_gl_reconciliation(frappe.get_doc(PLAN, name))
		key = (r.account, r.customer)
		explained[key] = flt(explained.get(key)) + r.gl_balance + r.external
	rows = []
	for account, party, amount in query.run():
		currency = frappe.get_cached_value("Account", account, "account_currency")
		left = round_amount(flt(amount) - flt(explained.get((account, party))), currency)
		if left:
			rows.append(frappe._dict(account=account, customer=party, currency=currency, amount=left))
	return rows
