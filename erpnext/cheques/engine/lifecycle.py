# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Apply, record and reverse status transitions on Cheque documents.

Every change of a cheque goes through this module:

- the cheque row is locked (``SELECT ... FOR UPDATE``) so two operations can
  never act on the same cheque at the same time;
- the transition is validated against the state machine;
- a Cheque History row records it, with the journal entry and source document;
- reversals are strictly LIFO: only the latest operation of a cheque can be
  cancelled, and it restores the exact values the cheque had before it.
"""

import json

import frappe
from frappe import _
from frappe.utils import now_datetime

from erpnext.cheques.constants import CHEQUE_DIMENSION_DOCTYPE
from erpnext.cheques.doctype.cheque.cheque import engine_write
from erpnext.cheques.engine.state_machine import (
	OP_SYNC_OUTSTANDING,
	OUTSTANDING_STATUSES,
	derive_outstanding_status,
	validate_transition,
)

# Cheque fields an operation may change; reversals restore them from a snapshot.
TRACKED_FIELDS = (
	"status",
	"location",
	"company_bank_account",
	"deposit_date",
	"deposit_count",
	"collection_date",
	"return_date",
	"return_reason",
	"return_journal_entry",
	"return_amount",
	"returned_count",
	"outstanding_amount",
	"replaced_by",
	"endorsement_type",
	"endorsee",
	"endorsee_account",
	"endorsement_date",
	"endorsement_accepted_amount",
	"endorsement_confirmation_date",
	"endorsement_journal_entry",
	"endorsee_debt_journal_entry",
	"installment_plan",
	"party_account",
	"party_account_currency",
)

OP_REVERSAL = "Reversal"

# History rows written by the system; they never block a LIFO reversal.
SYSTEM_HISTORY_OPERATIONS = (OP_SYNC_OUTSTANDING, OP_REVERSAL)


class ChequeOperationNotLatest(frappe.ValidationError):
	pass


def lock_cheque(name: str):
	"""Lock the cheque row for the rest of the transaction and return a fresh copy."""
	if not frappe.db.get_value(CHEQUE_DIMENSION_DOCTYPE, name, "name", for_update=True):
		frappe.throw(_("Cheque {0} does not exist.").format(name))
	return frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, name)


def snapshot(cheque) -> str:
	return json.dumps({field: cheque.get(field) for field in TRACKED_FIELDS}, default=str)


def history_row(
	cheque,
	operation: str,
	from_status: str | None,
	to_status: str,
	reference_doc,
	posting_date,
	amount=None,
	journal_entry: str | None = None,
	remarks: str | None = None,
	currency: str | None = None,
) -> dict:
	return {
		"posting_date": posting_date,
		"operation": operation,
		"from_status": from_status,
		"to_status": to_status,
		"amount": cheque.amount if amount is None else amount,
		"currency": currency or cheque.currency,
		"reference_doctype": reference_doc.doctype if reference_doc else None,
		"reference_name": reference_doc.name if reference_doc else None,
		"journal_entry": journal_entry,
		"user": frappe.session.user,
		"timestamp": now_datetime(),
		"remarks": remarks,
	}


def apply_operation(
	cheque,
	operation: str,
	reference_doc,
	posting_date,
	values: dict | None = None,
	journal_entry: str | None = None,
	amount=None,
	remarks: str | None = None,
	to_status: str | None = None,
):
	"""Move ``cheque`` (already locked) through ``operation`` and record it.

	``to_status`` overrides the state machine target only for the statuses that
	are derived from the Payment Ledger (Returned / Partially Settled / Settled).
	"""
	from_status = cheque.status
	expected = validate_transition(cheque.direction, from_status, operation)
	if to_status and to_status != expected:
		if not (expected in OUTSTANDING_STATUSES and to_status in OUTSTANDING_STATUSES):
			frappe.throw(_("Invalid target status {0} for {1}.").format(to_status, operation))
	to_status = to_status or expected

	cheque.update(values or {})
	cheque.status = to_status
	cheque.append(
		"history",
		history_row(
			cheque,
			operation,
			from_status,
			to_status,
			reference_doc,
			posting_date,
			amount,
			journal_entry,
			remarks,
		),
	)
	save_cheque(cheque)
	return cheque


def save_cheque(cheque):
	with engine_write(cheque):
		cheque.save(ignore_permissions=True)


def get_latest_operation(cheque):
	"""Latest history row a user operation can be reversed from."""
	for row in reversed(cheque.history):
		if row.is_reverted or row.operation in SYSTEM_HISTORY_OPERATIONS:
			continue
		return row
	return None


def validate_is_latest(cheque, reference_doc):
	latest = get_latest_operation(cheque)
	if (
		not latest
		or latest.reference_doctype != reference_doc.doctype
		or latest.reference_name != (reference_doc.name)
	):
		frappe.throw(
			_(
				"{0} cannot be cancelled because a later operation exists on cheque {1} ({2}). "
				"Cancel the later operations first."
			).format(
				frappe.get_desk_link(reference_doc.doctype, reference_doc.name),
				frappe.bold(cheque.name),
				frappe.get_desk_link(latest.reference_doctype, latest.reference_name)
				if latest and latest.reference_name
				else _("none"),
			),
			ChequeOperationNotLatest,
		)


def reverse_operation(cheque, reference_doc, previous_values: str | dict, posting_date, remarks=None):
	"""Undo the latest operation of ``cheque`` (already locked) done by ``reference_doc``."""
	validate_is_latest(cheque, reference_doc)
	previous = json.loads(previous_values) if isinstance(previous_values, str) else previous_values
	from_status = cheque.status

	for row in cheque.history:
		if row.reference_doctype == reference_doc.doctype and row.reference_name == reference_doc.name:
			row.is_reverted = 1

	cheque.update({field: previous.get(field) for field in TRACKED_FIELDS if field in previous})
	cheque.append(
		"history",
		history_row(
			cheque,
			OP_REVERSAL,
			from_status,
			cheque.status,
			reference_doc,
			posting_date,
			remarks=remarks or _("{0} cancelled").format(reference_doc.name),
		),
	)
	save_cheque(cheque)
	return cheque


# ---------------------------------------------------------------------------
# Outstanding of returned cheques (Payment Ledger)
# ---------------------------------------------------------------------------
def sync_outstanding(cheque, posting_date=None, reference_doc=None) -> bool:
	"""Refresh ``outstanding_amount`` and the derived status from the Payment Ledger.

	The cheque must be locked by the caller. Returns True when something changed.
	"""
	from erpnext.cheques.engine.ledger import get_return_debt

	if cheque.status not in OUTSTANDING_STATUSES or not cheque.return_journal_entry:
		return False

	ledger = get_return_debt(
		cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
	)
	target = derive_outstanding_status(ledger.outstanding, cheque.return_amount)
	if ledger.outstanding == cheque.outstanding_amount and target == cheque.status:
		return False

	from_status = cheque.status
	cheque.outstanding_amount = ledger.outstanding
	if target != from_status:
		cheque.status = target
		cheque.append(
			"history",
			history_row(
				cheque,
				OP_SYNC_OUTSTANDING,
				from_status,
				target,
				reference_doc,
				posting_date or frappe.utils.today(),
				amount=ledger.outstanding,
				currency=cheque.party_account_currency,
				remarks=_("Outstanding {0} from the Payment Ledger").format(ledger.outstanding),
			),
		)
	save_cheque(cheque)
	return True
