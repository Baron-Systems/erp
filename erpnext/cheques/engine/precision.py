# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Currency precision used by the cheque engine.

Amounts are rounded exactly the way Journal Entry rounds them (same DocField,
same currency), so the engine never predicts a value the ledger then books
differently: JOD with 3 decimals, ILS / USD with 2, or whatever the system
currency precision says.
"""

import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.utils import flt


def currency_precision(currency: str | None) -> int:
	field = frappe.get_meta("Journal Entry Account").get_field("debit_in_account_currency")
	return get_field_precision(field, currency=currency)


def round_amount(value, currency: str | None) -> float:
	return flt(value, currency_precision(currency))


def solve_exchange_rate(amount: float, base_amount: float, base_precision: int) -> float:
	"""Rate that makes ``flt(amount * rate, base_precision)`` equal ``base_amount``.

	Used when a cheque leaves a clearing account at its book value: the company
	currency value must leave exactly, or a residue would stay behind with no
	foreign amount left to settle it.
	"""
	amount, base_amount = abs(flt(amount)), abs(flt(base_amount, base_precision))
	if not amount:
		frappe.throw(_("Cannot derive an exchange rate for a zero amount."))
	rate = base_amount / amount
	if flt(amount * rate, base_precision) == base_amount:
		return rate
	# float noise only: nudge by the smallest steps that change the product
	step = 10 ** -(base_precision + 2) / amount
	for k in range(1, 50):
		for candidate in (rate + k * step, rate - k * step):
			if flt(amount * candidate, base_precision) == base_amount:
				return candidate
	frappe.throw(_("Cannot book {0} at a company currency value of exactly {1}.").format(amount, base_amount))
