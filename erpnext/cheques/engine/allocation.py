# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Allocate cheque money to the party's open documents.

Used wherever a cheque pays a party: receiving (Sales Invoices), issuing and
endorsing (Purchase Invoices). A supplier debt that an endorsement return made
payable again (EN-03) can be allocated as well, as a "Journal Entry" reference.
Whatever is not allocated becomes an advance.
"""

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.cheques.engine.precision import round_amount

INVOICES = {
	"Customer": frappe._dict(doctype="Sales Invoice", party="customer", account="debit_to"),
	"Supplier": frappe._dict(doctype="Purchase Invoice", party="supplier", account="credit_to"),
}
JOURNAL_ENTRY = "Journal Entry"


def get_endorsee_debt_cheque(journal_entry: str, party: str) -> str | None:
	"""Cheque whose endorsement return (EN-03) created ``journal_entry`` for ``party``."""
	return frappe.db.get_value(
		"Cheque", {"endorsee_debt_journal_entry": journal_entry, "endorsee": party}, "name"
	)


def validate_references(doc, references, party_type: str, party: str, party_account: str):
	"""Check each reference belongs to the party and fits its outstanding.

	Sets ``due_date``, ``account_currency`` and ``outstanding_amount`` on the rows.
	"""
	from erpnext.cheques.engine.ledger import get_return_debt

	invoice = INVOICES[party_type]
	currency = frappe.get_cached_value("Account", party_account, "account_currency")
	allowed = (invoice.doctype, JOURNAL_ENTRY) if party_type == "Supplier" else (invoice.doctype,)
	seen = set()
	for ref in references:
		ref.reference_doctype = ref.reference_doctype or invoice.doctype
		if ref.reference_doctype not in allowed:
			frappe.throw(
				_("Row #{0}: Only {1} can be allocated.").format(ref.idx, " / ".join(_(d) for d in allowed))
			)
		if (ref.reference_doctype, ref.reference_name) in seen:
			frappe.throw(_("Row #{0}: {1} is allocated twice.").format(ref.idx, ref.reference_name))
		seen.add((ref.reference_doctype, ref.reference_name))

		if ref.reference_doctype == JOURNAL_ENTRY:
			if not get_endorsee_debt_cheque(ref.reference_name, party):
				frappe.throw(
					_("Row #{0}: {1} is not an endorsed cheque returned by {2}.").format(
						ref.idx, ref.reference_name, party
					)
				)
			outstanding = get_return_debt(ref.reference_name, party_type, party, party_account).outstanding
			due_date = frappe.db.get_value(JOURNAL_ENTRY, ref.reference_name, "posting_date")
		else:
			row = frappe.db.get_value(
				ref.reference_doctype,
				ref.reference_name,
				[
					"docstatus",
					"company",
					f"{invoice.party} as party",
					f"{invoice.account} as account",
					"outstanding_amount",
					"due_date",
				],
				as_dict=True,
			)
			if (
				not row
				or row.docstatus != 1
				or row.company != doc.company
				or row.party != party
				or row.account != party_account
			):
				frappe.throw(
					_(
						"Row #{0}: {1} must be a submitted invoice of {2} on account {3} in company {4}."
					).format(ref.idx, ref.reference_name, party, party_account, doc.company)
				)
			outstanding, due_date = row.outstanding_amount, row.due_date

		ref.due_date = due_date
		ref.account_currency = currency
		ref.outstanding_amount = outstanding
		if flt(ref.allocated_amount) <= 0:
			frappe.throw(_("Row #{0}: Allocated amount must be greater than zero.").format(ref.idx))
		if round_amount(ref.allocated_amount, currency) > round_amount(outstanding, currency):
			frappe.throw(
				_("Row #{0}: Allocated amount {1} exceeds the outstanding {2} of {3}.").format(
					ref.idx, ref.allocated_amount, outstanding, ref.reference_name
				)
			)


def reference_rate(
	reference, party: str, party_account: str, company_currency: str, default_rate: float
) -> float:
	"""Rate Journal Entry books a party row at (invoice rate for a foreign invoice)."""
	from erpnext.cheques.engine.ledger import get_ledger_exchange_rate

	if frappe.get_cached_value("Account", party_account, "account_currency") == company_currency:
		return 1
	if not reference:
		return default_rate
	if reference.reference_doctype == JOURNAL_ENTRY:
		cheque = get_endorsee_debt_cheque(reference.reference_name, party)
		return get_ledger_exchange_rate(reference.reference_name, party_account, cheque)
	return flt(frappe.db.get_value(reference.reference_doctype, reference.reference_name, "conversion_rate"))


def allocate(available: dict, references, currency: str) -> dict:
	"""Split each key's ``available`` amount over ``references`` in row order.

	Returns ``{key: [(reference or None, amount), ...]}``; ``None`` is the advance.
	"""
	remaining = [[ref, round_amount(ref.allocated_amount, currency)] for ref in references]
	result = {}
	for key, amount in available.items():
		left = round_amount(amount, currency)
		parts = []
		for slot in remaining:
			if left <= 0:
				break
			if slot[1] <= 0:
				continue
			take = min(left, slot[1])
			parts.append((slot[0], take))
			slot[1] = round_amount(slot[1] - take, currency)
			left = round_amount(left - take, currency)
		if left > 0:
			parts.append((None, left))
		result[key] = parts
	return result
