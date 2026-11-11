# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Single source of truth for cheque status transitions.

The server validates every operation against ``TRANSITIONS`` and the client asks
``get_allowed_operations`` which buttons to show, so both can never disagree.

A transition is keyed by ``(direction, from_status, operation)`` and yields the
status the cheque moves to. ``from_status`` is ``None`` for the operations that
create a cheque (Cheque Entry).
"""

import frappe
from frappe import _

from erpnext.cheques.constants import (
	CANCELLED,
	CLEARED,
	COLLECTED,
	DEPOSITED,
	ENDORSED_DISHONOURED,
	ENDORSED_RETURNED,
	ENDORSED_WOR,
	ENDORSED_WR,
	ENDORSEMENT_CLEARED,
	FINAL_STATUSES,
	IN_SAFE,
	INCOMING,
	ISSUED,
	OUTGOING,
	PARTIALLY_SETTLED,
	REPLACED,
	RETURNED,
	ROLE_ACCOUNTS_MANAGER,
	ROLE_CHEQUE_MANAGER,
	ROLE_CHEQUE_USER,
	SETTLED,
	SETTLED_BY_ASSET,
	UNDER_INSTALLMENT,
	WRITTEN_OFF,
)


class InvalidChequeTransition(frappe.ValidationError):
	pass


class ChequeOperationNotPermitted(frappe.PermissionError):
	pass


# ---------------------------------------------------------------------------
# Operations (codes from the approved plan in brackets)
# ---------------------------------------------------------------------------
# creation (Cheque Entry)
OP_RECEIVE = "Receive"  # IN-01, INS-03
OP_ISSUE = "Issue"  # OUT-01
# incoming
OP_DEPOSIT = "Deposit"  # IN-02
OP_COLLECT = "Collect"  # IN-03
OP_CASH_COLLECT = "Cash Collect"  # IN-04
OP_RETURN = "Return"  # IN-05 / IN-05b / INS-04 / OUT-03
OP_SETTLE = "Settle"  # IN-06 / OUT-05
OP_REDEPOSIT = "Redeposit"  # IN-11
OP_REPLACE = "Replace"  # IN-07a / IN-07b / OUT-04
OP_INSTALLMENT_PLAN = "Installment Plan"  # INS-01
OP_INSTALLMENT_TERMINATE = "Installment Terminate"  # INS-05
OP_INSTALLMENT_WRITE_OFF = "Installment Write Off"  # INS-06
OP_SETTLE_BY_ASSET = "Settle by Asset"  # IN-08
OP_WRITE_OFF = "Write Off"  # IN-09
OP_ENDORSE_WR = "Endorse With Recourse"  # EN-01
OP_ENDORSE_WOR = "Endorse Without Recourse"  # EN-11
OP_CONFIRM_ENDORSEMENT = "Confirm Endorsement"  # EN-02 / EN-12
OP_ENDORSEMENT_RETURN = "Endorsement Return"  # EN-03
OP_TRANSFER_TO_CUSTOMER = "Transfer to Customer"  # EN-04
# EN-13: the endorsement is undone (breach of a warranty that survives "without
# recourse", or a written rescission agreement); never a plain payment guarantee
OP_RESCIND_ENDORSEMENT = "Endorsement Rescission"  # EN-13
OP_RECORD_DISHONOUR = "Dishonoured at Endorsee"  # information only, no journal
OP_SETTLE_ENDORSEE = "Endorsee Settlement"  # pay the supplier after EN-03
OP_CLEAR = "Clear"  # OUT-02
OP_CANCEL = "Cancel"  # IN-10 / OUT-06
# system transitions, never offered to users
OP_MARK_SETTLED = "Mark Settled"  # outstanding reached zero (computed from Payment Ledger)
# a completed installment plan has an outstanding again (e.g. a collection was cancelled)
OP_PLAN_REOPEN = "Plan Reopened"
# Re-derive Returned / Partially Settled / Settled from the Payment Ledger outstanding
# of the return Journal Entry (payments matched from outside the module included).
OP_SYNC_OUTSTANDING = "Outstanding Sync"

SYSTEM_OPERATIONS = frozenset({OP_RECEIVE, OP_ISSUE, OP_MARK_SETTLED, OP_SYNC_OUTSTANDING, OP_PLAN_REOPEN})

# Statuses of a returned cheque whose value follows the Payment Ledger. The status
# is derived from the outstanding amount, so it may also move back (a matched
# payment was cancelled), even out of the final status Settled.
OUTSTANDING_STATUSES = (RETURNED, PARTIALLY_SETTLED, SETTLED)

_OPEN_RECEIVABLE = (RETURNED, PARTIALLY_SETTLED)


def _build_transitions() -> dict[tuple[str, str | None, str], str]:
	t: dict[tuple[str, str | None, str], str] = {}

	def add(direction, from_statuses, operation, to_status):
		if not isinstance(from_statuses, tuple | list):
			from_statuses = (from_statuses,)
		for from_status in from_statuses:
			key = (direction, from_status, operation)
			if key in t:
				raise RuntimeError(f"Duplicate cheque transition {key}")
			t[key] = to_status

	# ---- Incoming ---------------------------------------------------------
	add(INCOMING, None, OP_RECEIVE, IN_SAFE)
	add(INCOMING, IN_SAFE, OP_DEPOSIT, DEPOSITED)
	add(INCOMING, DEPOSITED, OP_COLLECT, COLLECTED)
	add(INCOMING, IN_SAFE, OP_CASH_COLLECT, COLLECTED)
	add(INCOMING, (IN_SAFE, DEPOSITED), OP_RETURN, RETURNED)
	# only a fully unpaid returned cheque can be presented again: once part of the
	# debt is paid, the paper no longer represents what the customer owes
	add(INCOMING, RETURNED, OP_REDEPOSIT, DEPOSITED)
	add(INCOMING, _OPEN_RECEIVABLE, OP_SETTLE, PARTIALLY_SETTLED)
	add(INCOMING, (*_OPEN_RECEIVABLE, UNDER_INSTALLMENT), OP_MARK_SETTLED, SETTLED)
	add(INCOMING, (IN_SAFE, *_OPEN_RECEIVABLE), OP_REPLACE, REPLACED)
	add(INCOMING, _OPEN_RECEIVABLE, OP_INSTALLMENT_PLAN, UNDER_INSTALLMENT)
	add(INCOMING, UNDER_INSTALLMENT, OP_INSTALLMENT_TERMINATE, RETURNED)
	add(INCOMING, UNDER_INSTALLMENT, OP_INSTALLMENT_WRITE_OFF, WRITTEN_OFF)
	add(INCOMING, SETTLED, OP_PLAN_REOPEN, UNDER_INSTALLMENT)
	# a bounced installment cheque whose debt is still on A6 when the plan closes:
	# terminated -> an ordinary returned cheque on the customer receivable
	add(INCOMING, _OPEN_RECEIVABLE, OP_INSTALLMENT_TERMINATE, RETURNED)
	add(INCOMING, _OPEN_RECEIVABLE, OP_INSTALLMENT_WRITE_OFF, WRITTEN_OFF)
	add(INCOMING, _OPEN_RECEIVABLE, OP_SETTLE_BY_ASSET, SETTLED_BY_ASSET)
	add(INCOMING, _OPEN_RECEIVABLE, OP_WRITE_OFF, WRITTEN_OFF)
	add(INCOMING, IN_SAFE, OP_ENDORSE_WR, ENDORSED_WR)
	add(INCOMING, IN_SAFE, OP_ENDORSE_WOR, ENDORSED_WOR)
	add(INCOMING, (ENDORSED_WR, ENDORSED_WOR), OP_CONFIRM_ENDORSEMENT, ENDORSEMENT_CLEARED)
	add(INCOMING, ENDORSED_WR, OP_ENDORSEMENT_RETURN, ENDORSED_RETURNED)
	# the supplier is paid again (cash / bank) for a cheque it returned to us
	add(INCOMING, ENDORSED_RETURNED, OP_SETTLE_ENDORSEE, ENDORSED_RETURNED)
	add(INCOMING, ENDORSED_RETURNED, OP_TRANSFER_TO_CUSTOMER, RETURNED)
	add(INCOMING, ENDORSED_WOR, OP_RECORD_DISHONOUR, ENDORSED_DISHONOURED)
	# a rescinded cheque that was never dishonoured is a valid cheque again (A1);
	# one that was dishonoured is only a claim on the customer (receivable)
	add(INCOMING, ENDORSED_WOR, OP_RESCIND_ENDORSEMENT, IN_SAFE)
	add(INCOMING, ENDORSED_DISHONOURED, OP_RESCIND_ENDORSEMENT, RETURNED)
	add(INCOMING, IN_SAFE, OP_CANCEL, CANCELLED)

	# ---- Outgoing ---------------------------------------------------------
	add(OUTGOING, None, OP_ISSUE, ISSUED)
	add(OUTGOING, ISSUED, OP_CLEAR, CLEARED)
	add(OUTGOING, ISSUED, OP_RETURN, RETURNED)
	add(OUTGOING, _OPEN_RECEIVABLE, OP_SETTLE, PARTIALLY_SETTLED)
	add(OUTGOING, _OPEN_RECEIVABLE, OP_MARK_SETTLED, SETTLED)
	add(OUTGOING, (ISSUED, *_OPEN_RECEIVABLE), OP_REPLACE, REPLACED)
	add(OUTGOING, ISSUED, OP_CANCEL, CANCELLED)

	return t


TRANSITIONS = _build_transitions()

# Minimum role per operation. Cheque Manager inherits Cheque User rights and
# Accounts Manager inherits both (see ``_ROLE_HIERARCHY``).
OPERATION_ROLES: dict[str, str] = {
	OP_RECEIVE: ROLE_CHEQUE_USER,
	OP_ISSUE: ROLE_CHEQUE_USER,
	OP_DEPOSIT: ROLE_CHEQUE_USER,
	OP_COLLECT: ROLE_CHEQUE_USER,
	OP_CASH_COLLECT: ROLE_CHEQUE_USER,
	OP_SETTLE: ROLE_CHEQUE_USER,
	OP_CLEAR: ROLE_CHEQUE_USER,
	OP_CONFIRM_ENDORSEMENT: ROLE_CHEQUE_USER,
	OP_RETURN: ROLE_CHEQUE_MANAGER,
	OP_REPLACE: ROLE_CHEQUE_MANAGER,
	OP_REDEPOSIT: ROLE_CHEQUE_MANAGER,
	OP_INSTALLMENT_PLAN: ROLE_CHEQUE_MANAGER,
	OP_INSTALLMENT_TERMINATE: ROLE_CHEQUE_MANAGER,
	OP_ENDORSE_WR: ROLE_CHEQUE_MANAGER,
	# derecognition is an accounting judgement (IFRS 9 3.2.6)
	OP_ENDORSE_WOR: ROLE_ACCOUNTS_MANAGER,
	OP_ENDORSEMENT_RETURN: ROLE_CHEQUE_MANAGER,
	OP_TRANSFER_TO_CUSTOMER: ROLE_CHEQUE_MANAGER,
	OP_SETTLE_ENDORSEE: ROLE_CHEQUE_MANAGER,
	OP_CANCEL: ROLE_CHEQUE_MANAGER,
	OP_INSTALLMENT_WRITE_OFF: ROLE_ACCOUNTS_MANAGER,
	OP_SETTLE_BY_ASSET: ROLE_ACCOUNTS_MANAGER,
	OP_WRITE_OFF: ROLE_ACCOUNTS_MANAGER,
	OP_RESCIND_ENDORSEMENT: ROLE_ACCOUNTS_MANAGER,
	OP_RECORD_DISHONOUR: ROLE_CHEQUE_MANAGER,
	OP_MARK_SETTLED: ROLE_CHEQUE_USER,
	OP_SYNC_OUTSTANDING: ROLE_CHEQUE_USER,
	OP_PLAN_REOPEN: ROLE_CHEQUE_USER,
}

# role -> roles that also satisfy it
_ROLE_HIERARCHY: dict[str, tuple[str, ...]] = {
	ROLE_CHEQUE_USER: (ROLE_CHEQUE_USER, ROLE_CHEQUE_MANAGER, ROLE_ACCOUNTS_MANAGER),
	ROLE_CHEQUE_MANAGER: (ROLE_CHEQUE_MANAGER, ROLE_ACCOUNTS_MANAGER),
	ROLE_ACCOUNTS_MANAGER: (ROLE_ACCOUNTS_MANAGER,),
}


def get_next_status(direction: str, from_status: str | None, operation: str) -> str | None:
	"""Status after ``operation`` or ``None`` when the transition is not allowed."""
	return TRANSITIONS.get((direction, from_status, operation))


def validate_transition(direction: str, from_status: str | None, operation: str) -> str:
	"""Return the next status or raise ``InvalidChequeTransition``."""
	to_status = get_next_status(direction, from_status, operation)
	if to_status is None:
		frappe.throw(
			_("Operation {0} is not allowed on an {1} cheque with status {2}.").format(
				frappe.bold(_(operation)), _(direction), frappe.bold(_(from_status or "New"))
			),
			InvalidChequeTransition,
			title=_("Invalid Cheque Operation"),
		)
	return to_status


def has_operation_role(operation: str, user_roles: list[str] | set[str] | tuple[str, ...]) -> bool:
	required = OPERATION_ROLES.get(operation)
	if not required:
		return False
	return bool(set(_ROLE_HIERARCHY[required]) & set(user_roles))


def validate_operation_role(operation: str, user: str | None = None) -> None:
	user = user or frappe.session.user
	if user == "Administrator":
		return
	if not has_operation_role(operation, frappe.get_roles(user)):
		frappe.throw(
			_("You need the {0} role to perform the cheque operation {1}.").format(
				frappe.bold(_(OPERATION_ROLES.get(operation, ROLE_ACCOUNTS_MANAGER))),
				frappe.bold(_(operation)),
			),
			ChequeOperationNotPermitted,
		)


def get_allowed_operations(
	direction: str, status: str | None, user_roles: list[str] | set[str] | tuple[str, ...] | None = None
) -> list[str]:
	"""Operations a user may start on a cheque, in definition order.

	System operations are excluded. When ``user_roles`` is given, operations the
	user lacks the role for are excluded as well.
	"""
	operations = [
		op for (d, s, op) in TRANSITIONS if d == direction and s == status and op not in SYSTEM_OPERATIONS
	]
	if user_roles is not None:
		operations = [op for op in operations if has_operation_role(op, user_roles)]
	return operations


def derive_outstanding_status(outstanding: float, debt: float) -> str:
	"""Status of a returned cheque from its outstanding and its original debt
	(both in the party account currency, already rounded)."""
	if outstanding <= 0:
		return SETTLED
	if outstanding >= debt:
		return RETURNED
	return PARTIALLY_SETTLED


def is_final(status: str) -> bool:
	return status in FINAL_STATUSES
