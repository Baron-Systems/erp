# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Journal Entry hooks that protect the cheque ledger.

Only the cheque engine may create, change or cancel a Journal Entry that is
linked to a cheque (via the reference fields or the "cheque" accounting
dimension). The engine marks its documents with ``flags.from_cheque_engine``.
"""

import frappe
from frappe import _

from erpnext.cheques.constants import (
	CHEQUE_DIMENSION_FIELD,
	ENGINE_FLAG,
	JE_REFERENCE_NAME_FIELD,
	JE_REFERENCE_TYPE_FIELD,
)
from erpnext.cheques.engine.revaluation import (
	is_cheque_revaluation,
	validate_revaluation_cancel,
)


class ChequeJournalEntryProtected(frappe.ValidationError):
	pass


def is_cheque_journal_entry(doc) -> bool:
	if doc.get(JE_REFERENCE_NAME_FIELD) or doc.get(JE_REFERENCE_TYPE_FIELD):
		return True
	return any(row.get(CHEQUE_DIMENSION_FIELD) for row in doc.get("accounts") or [])


def _throw(message):
	frappe.throw(message, ChequeJournalEntryProtected, title=_("Cheque Journal Entry"))


def validate(doc, method=None):
	"""Block manual journals that reference a cheque (also catches amendments,
	because the cheque dimension is copied to the amended document)."""
	if doc.flags.get(ENGINE_FLAG):
		return
	if is_cheque_journal_entry(doc) and not is_cheque_revaluation(doc):
		_throw(
			_(
				"Journal Entries linked to cheques can only be created by the Cheques module. "
				"Remove the Cheque dimension from the rows or use Cheque Entry / Cheque Operation."
			)
		)


def before_update_after_submit(doc, method=None):
	"""The cheque dimension may be editable after submit when Journal Entry is a
	repostable doctype; never allow it to change outside the engine."""
	if doc.flags.get(ENGINE_FLAG):
		return
	before = doc.get_doc_before_save()
	if not before:
		return
	old = {row.name: row.get(CHEQUE_DIMENSION_FIELD) for row in before.get("accounts") or []}
	old_values = set(old.values())
	for row in doc.get("accounts") or []:
		# Payment Reconciliation splits a row into two on a submitted JE; the new
		# row inherits the dimension of the row it was split from, which is fine.
		if row.name not in old:
			changed = row.get(CHEQUE_DIMENSION_FIELD) not in old_values
		else:
			changed = old[row.name] != row.get(CHEQUE_DIMENSION_FIELD)
		if changed:
			_throw(_("Row #{0}: The Cheque dimension cannot be changed after submission.").format(row.idx))
	for fieldname in (JE_REFERENCE_TYPE_FIELD, JE_REFERENCE_NAME_FIELD):
		if before.get(fieldname) != doc.get(fieldname):
			_throw(_("The cheque reference of a submitted Journal Entry cannot be changed."))


def before_cancel(doc, method=None):
	if doc.flags.get(ENGINE_FLAG) or not is_cheque_journal_entry(doc):
		return
	if is_cheque_revaluation(doc):
		validate_revaluation_cancel(doc)
		return
	reference = doc.get(JE_REFERENCE_NAME_FIELD)
	if reference:
		_throw(
			_("This Journal Entry was created by {0}. Cancel that document instead.").format(
				frappe.get_desk_link(doc.get(JE_REFERENCE_TYPE_FIELD), reference)
			)
		)
	_throw(_("This Journal Entry belongs to a cheque and can only be cancelled by the Cheques module."))


def on_trash(doc, method=None):
	if doc.flags.get(ENGINE_FLAG) or not is_cheque_journal_entry(doc) or is_cheque_revaluation(doc):
		return
	_throw(_("Journal Entries linked to cheques cannot be deleted; they are part of the cheque history."))
