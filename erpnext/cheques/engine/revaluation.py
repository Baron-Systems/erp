# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Exchange Rate Revaluation on the cheque clearing accounts (Phase 5).

ERPNext revalues a foreign currency account as a whole (per account and party),
without accounting dimensions. On a cheque clearing account (A1, A2, A7, L2, L1)
that would leave the revaluation beside the cheques: a cheque then leaves the
account at its original book value, the realised exchange difference covers the
whole movement since receipt, and the unrealised difference already booked is
counted a second time until a later revaluation clears the residue.

So the revaluation journal is split per cheque before it is validated: for every
cheque on the account at the revaluation date, one row takes it out at its book
value and one puts it back at the new rate, on the cheque dimension. The cheque
then carries its revalued book value; when it leaves the account the engine moves
exactly that value, and the realised difference covers only the movement after
the revaluation. The unrealised gain or loss row is recomputed to balance.

Order is kept (LIFO): a revaluation cannot be dated before a later movement of a
cheque on the account, cannot be cancelled once a cheque moved after it, and a
cheque journal posted before it cannot be cancelled while it stands.
"""

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import flt, getdate

from erpnext.cheques.constants import CHEQUE_DIMENSION_FIELD
from erpnext.cheques.engine.precision import currency_precision, solve_exchange_rate
from erpnext.cheques.engine.reconciliation import get_clearing_accounts

REVALUATION = "Exchange Rate Revaluation"
COPIED_FIELDS = ("account", "account_currency", "cost_center", "project", "reference_type", "reference_name")


class ChequeRevaluationOrder(frappe.ValidationError):
	pass


def _revaluation_rows(doc, clearing):
	return [
		row
		for row in doc.get("accounts") or []
		if row.account in clearing
		and row.reference_type == REVALUATION
		and not row.party_type
		and (flt(row.debit_in_account_currency) or flt(row.credit_in_account_currency))
	]


def is_cheque_revaluation(doc) -> bool:
	"""A revaluation journal whose cheque rows are only revaluation rows on the
	clearing accounts (what ``split_revaluation`` produces)."""
	if doc.get("voucher_type") != REVALUATION:
		return False
	clearing = get_clearing_accounts(doc.company)
	rows = [r for r in doc.get("accounts") or [] if r.get(CHEQUE_DIMENSION_FIELD)]
	return all(r.account in clearing and r.reference_type == REVALUATION for r in rows)


# ---------------------------------------------------------------------------
# Journal Entry before_validate
# ---------------------------------------------------------------------------
def split_revaluation(doc, method=None):
	if doc.get("voucher_type") != REVALUATION or doc.docstatus != 0:
		return
	clearing = get_clearing_accounts(doc.company)
	rows = _revaluation_rows(doc, clearing)
	if not rows or any(r.get(CHEQUE_DIMENSION_FIELD) for r in rows):
		return  # nothing on cheque accounts, or already split

	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	bp = currency_precision(company_currency)
	by_account = {}
	for row in rows:
		by_account.setdefault(row.account, []).append(row)

	replacement = {}
	for account, pair in by_account.items():
		new_rows = _split_account(doc, account, pair, bp)
		if new_rows:
			replacement[account] = (pair, new_rows)
	if not replacement:
		return

	accounts = []
	for row in doc.accounts:
		hit = next((v for v in replacement.values() if row in v[0]), None)
		if not hit:
			accounts.append(row)
		elif row is hit[0][0]:
			accounts.extend(hit[1])
	doc.set("accounts", [])
	for row in accounts:
		doc.append("accounts", row if isinstance(row, dict) else row.as_dict(no_default_fields=True))
	_rebalance(doc, bp)


def _split_account(doc, account, pair, bp):
	if len(pair) != 2:
		return None
	balances = _balances(account, doc.posting_date)
	total = sum(b.amount for b in balances.values())
	if not total:
		return None
	debit_side = total > 0
	new_side = "debit_in_account_currency" if debit_side else "credit_in_account_currency"
	out_side = "credit_in_account_currency" if debit_side else "debit_in_account_currency"
	new_row = next((r for r in pair if flt(r.get(new_side))), None)
	out_row = next((r for r in pair if flt(r.get(out_side))), None)
	precision = currency_precision(pair[0].account_currency)
	if not (new_row and out_row) or flt(new_row.get(new_side), precision) != flt(abs(total), precision):
		return None  # not the shape ERPNext builds: leave it alone
	new_rate = flt(new_row.exchange_rate)

	_validate_no_later_movement(account, doc.posting_date, [c for c in balances if c])
	common = {f: new_row.get(f) for f in COPIED_FIELDS}
	result = []
	for cheque, b in balances.items():
		amount = flt(abs(b.amount), precision)
		if not amount:
			continue
		if (b.amount > 0) != debit_side:
			return None  # a cheque against the balance: leave the account to ERPNext
		out_rate = solve_exchange_rate(amount, abs(b.base_amount), bp) if b.base_amount else new_rate
		result.append(
			{**common, CHEQUE_DIMENSION_FIELD: cheque or None, out_side: amount, "exchange_rate": out_rate}
		)
		result.append(
			{**common, CHEQUE_DIMENSION_FIELD: cheque or None, new_side: amount, "exchange_rate": new_rate}
		)
	return result


def _balances(account, posting_date) -> dict:
	"""Balance of every cheque dimension (and of the rows without one, key "") on
	``account`` up to ``posting_date``."""
	gle = frappe.qb.DocType("GL Entry")
	rows = (
		frappe.qb.from_(gle)
		.select(
			gle[CHEQUE_DIMENSION_FIELD].as_("cheque"),
			Sum(gle.debit_in_account_currency - gle.credit_in_account_currency).as_("amount"),
			Sum(gle.debit - gle.credit).as_("base_amount"),
		)
		.where((gle.account == account) & (gle.is_cancelled == 0) & (gle.posting_date <= posting_date))
		.groupby(gle[CHEQUE_DIMENSION_FIELD])
	).run(as_dict=True)
	result = {}
	for r in rows:
		key = r.cheque or ""
		prev = result.get(key) or frappe._dict(amount=0, base_amount=0)
		result[key] = frappe._dict(
			amount=flt(prev.amount) + flt(r.amount), base_amount=flt(prev.base_amount) + flt(r.base_amount)
		)
	return {k: v for k, v in result.items() if flt(v.amount, 6) or flt(v.base_amount, 6)}


def _validate_no_later_movement(account, posting_date, cheques):
	if not cheques:
		return
	later = frappe.get_all(
		"GL Entry",
		filters={
			"account": account,
			"is_cancelled": 0,
			"posting_date": (">", posting_date),
			CHEQUE_DIMENSION_FIELD: ("in", cheques),
		},
		pluck="voucher_no",
		limit=1,
	)
	if later:
		frappe.throw(
			_(
				"Account {0} has cheque movements after {1} (e.g. {2}). Revalue it on the date of its "
				"latest movement or later, so that each cheque leaves the account at its revalued value."
			).format(account, frappe.format(getdate(posting_date)), later[0]),
			ChequeRevaluationOrder,
		)


def _rebalance(doc, bp):
	"""Recompute the unrealised gain / loss row so the journal balances."""
	gain_account = frappe.get_cached_value("Company", doc.company, "unrealized_exchange_gain_loss_account")
	gain = next(
		(r for r in doc.accounts if r.account == gain_account and r.reference_type == REVALUATION), None
	)
	if not gain:
		return
	net = 0.0
	for r in doc.accounts:
		if r is gain:
			continue
		rate = flt(r.exchange_rate) or 1
		net += flt(flt(r.debit_in_account_currency) * rate, bp) - flt(
			flt(r.credit_in_account_currency) * rate, bp
		)
	net = flt(net, bp)
	gain.exchange_rate = 1
	gain.debit_in_account_currency = -net if net < 0 else 0
	gain.credit_in_account_currency = net if net > 0 else 0
	gain.debit, gain.credit = gain.debit_in_account_currency, gain.credit_in_account_currency


# ---------------------------------------------------------------------------
# order checks
# ---------------------------------------------------------------------------
def _dimensions(journal) -> set[str]:
	return {
		r.get(CHEQUE_DIMENSION_FIELD) for r in journal.get("accounts") or [] if r.get(CHEQUE_DIMENSION_FIELD)
	}


def _later_journals(journal, cheques, revaluation_only: bool) -> list[str]:
	if not cheques:
		return []
	je = frappe.qb.DocType("Journal Entry")
	jea = frappe.qb.DocType("Journal Entry Account")
	query = (
		frappe.qb.from_(jea)
		.join(je)
		.on(je.name == jea.parent)
		.select(je.name)
		.distinct()
		.where(
			(je.docstatus == 1)
			& (je.name != journal.name)
			& (je.creation > journal.creation)
			& jea[CHEQUE_DIMENSION_FIELD].isin(list(cheques))
		)
	)
	if revaluation_only:
		query = query.where(je.voucher_type == REVALUATION)
	return [r[0] for r in query.run()]


def validate_revaluation_cancel(journal):
	"""A revaluation journal can be cancelled only while no cheque it revalued moved after it."""
	later = _later_journals(journal, _dimensions(journal), revaluation_only=False)
	if later:
		frappe.throw(
			_("Cheques revalued by {0} moved afterwards ({1}). Cancel those operations first.").format(
				journal.name, ", ".join(later)
			),
			ChequeRevaluationOrder,
		)


def validate_no_revaluation_after(journal):
	"""A cheque journal cannot be cancelled while a revaluation of its cheques stands after it."""
	later = _later_journals(journal, _dimensions(journal), revaluation_only=True)
	if later:
		frappe.throw(
			_(
				"Exchange Rate Revaluation journal {0} revalued these cheques after {1}. Cancel it first."
			).format(", ".join(later), journal.name),
			ChequeRevaluationOrder,
		)
