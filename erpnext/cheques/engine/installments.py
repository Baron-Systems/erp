# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Installment plans (Phase 4): debts on A6, allocation and the derived schedule.

The schedule is never stored as a source of truth. It is derived at any time
from the ledger and the state of the installment cheques (design approved
2026-11-12, rules R1 .. R9):

- open      = what the customer still owes on A6 for the plan (Payment Ledger)
- pending   = installment cheques not realised yet (In Safe, Deposited,
              Endorsed With Recourse, Endorsed Returned, and an endorsement
              without recourse whose EN-11 assessment is incomplete)
- closed    = moved out of A6 by a termination or write-off
- paid      = plan amount - open - pending - closed
              (= money received + realised cheques; I3, checked by
              ``reconcile_plan``)

The installments are then filled in due-date order: paid money first, then
pending cheques; the rest is outstanding (overdue once past its due date).

Debt documents on A6 for a plan: the approval journal (one row per original
returned cheque, with that cheque as dimension) and the return journal of every
installment cheque that bounced (dimension = that cheque). Any credit to A6 is
allocated over them: bounced installment cheques first (oldest return first),
then the approval journal, original cheques in plan order (R3).
"""

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import flt, get_datetime, getdate, today

from erpnext.cheques.constants import (
	CHEQUE_DIMENSION_DOCTYPE,
	CHEQUE_DIMENSION_FIELD,
	COLLECTED,
	DEPOSITED,
	ENDORSED_DISHONOURED,
	ENDORSED_RETURNED,
	ENDORSED_WOR,
	ENDORSED_WR,
	ENDORSEMENT_CLEARED,
	IN_SAFE,
	SETTLED,
	UNDER_INSTALLMENT,
)
from erpnext.cheques.engine.precision import round_amount
from erpnext.cheques.engine.state_machine import OP_ENDORSE_WOR

PLAN = "Cheque Installment Plan"
PAYMENT = "Cheque Installment Payment"
CLOSURE = "Cheque Installment Closure"

# installment cheques: what they count as for the plan (I3)
PENDING_STATUSES = (IN_SAFE, DEPOSITED, ENDORSED_WR, ENDORSED_RETURNED)
REALISED_STATUSES = (COLLECTED, ENDORSEMENT_CLEARED, ENDORSED_WOR, ENDORSED_DISHONOURED)
# realised only through a supported derecognition (EN-11 assessment complete)
DERECOGNISED_STATUSES = (ENDORSED_WOR, ENDORSED_DISHONOURED)

OPEN_PLAN_STATUSES = ("Active", "Overdue")
CLOSED_PLAN_STATUSES = ("Terminated", "Written Off")


class InstallmentPlanError(frappe.ValidationError):
	pass


# ---------------------------------------------------------------------------
# debts
# ---------------------------------------------------------------------------
def get_installment_cheques(plan_name: str) -> list[frappe._dict]:
	return frappe.get_all(
		CHEQUE_DIMENSION_DOCTYPE,
		filters={"installment_plan": plan_name, "is_installment_cheque": 1},
		fields=["name", "status", "amount", "currency", "party_account", "return_journal_entry", "creation"],
		order_by="creation asc",
	)


def get_derecognition_operation(cheque_name: str) -> str | None:
	"""The submitted EN-11 operation that derecognised the cheque, if its assessment
	is complete: proof of the clause, both declarations and the written assessment.

	Choosing "Without Recourse" is not enough for the plan to count the cheque as
	collected; the accounting assessment that supports the derecognition is."""
	from frappe.query_builder import Order

	op = frappe.qb.DocType("Cheque Operation")
	item = frappe.qb.DocType("Cheque Operation Item")
	rows = (
		frappe.qb.from_(op)
		.join(item)
		.on(item.parent == op.name)
		.select(
			op.name,
			op.endorsement_proof,
			op.no_recourse_agreement,
			op.no_continuing_involvement,
			op.derecognition_assessment,
		)
		.where((item.cheque == cheque_name) & (op.operation_type == OP_ENDORSE_WOR) & (op.docstatus == 1))
		.orderby(op.posting_date, order=Order.desc)
		.orderby(op.creation, order=Order.desc)
		.limit(1)
	).run(as_dict=True)
	if not rows:
		return None
	row = rows[0]
	supported = (
		row.endorsement_proof
		and row.no_recourse_agreement
		and row.no_continuing_involvement
		and (row.derecognition_assessment or "").strip()
	)
	return row.name if supported else None


def counts_as(cheque) -> str | None:
	"""What an installment cheque counts as for the plan: "pending", "realised" or
	None (a returned cheque: its debt is on A6). A cheque endorsed without recourse
	whose derecognition is not supported by a complete assessment stays pending."""
	if cheque.status in PENDING_STATUSES:
		return "pending"
	if cheque.status in DERECOGNISED_STATUSES:
		return "realised" if get_derecognition_operation(cheque.name) else "pending"
	if cheque.status in REALISED_STATUSES:
		return "realised"
	return None


def get_debt_journals(plan) -> list[str]:
	"""Approval journal + every return journal of the plan's installment cheques
	(only those booked on the plan's A6)."""
	from erpnext.cheques.engine.ledger import get_return_journals

	journals = [plan.journal_entry] if plan.journal_entry else []
	for row in get_installment_cheques(plan.name):
		cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, row.name)
		for debt in get_return_journals(cheque):
			if debt.journal_entry not in journals and _books_on(
				debt.journal_entry, plan.installments_account
			):
				journals.append(debt.journal_entry)
	return journals


def _books_on(journal_entry: str, account: str) -> bool:
	return bool(frappe.db.exists("Journal Entry Account", {"parent": journal_entry, "account": account}))


def get_open_debts(plan) -> list[frappe._dict]:
	"""Open debts of the plan on A6, per (journal, cheque dimension), in allocation order.

	Credits without a cheque dimension (a Payment Entry matched from outside the
	module) reduce the debts of their journal in the same order, so the split
	always adds up to the Payment Ledger balance of each journal.
	"""
	from erpnext.cheques.engine.ledger import get_ledger_exchange_rate

	journals = get_debt_journals(plan)
	if not journals:
		return []
	ple = frappe.qb.DocType("Payment Ledger Entry")
	rows = (
		frappe.qb.from_(ple)
		.select(ple.against_voucher_no, ple[CHEQUE_DIMENSION_FIELD], Sum(ple.amount_in_account_currency))
		.where(
			(ple.against_voucher_type == "Journal Entry")
			& (ple.against_voucher_no.isin(journals))
			& (ple.account == plan.installments_account)
			& (ple.party_type == "Customer")
			& (ple.party == plan.customer)
			& (ple.delinked == 0)
		)
		.groupby(ple.against_voucher_no, ple[CHEQUE_DIMENSION_FIELD])
	).run()

	per_journal: dict[str, dict] = {}
	unattributed: dict[str, float] = {}
	for journal, dim, amount in rows:
		if dim:
			per_journal.setdefault(journal, {})[dim] = flt(amount)
		else:
			unattributed[journal] = flt(unattributed.get(journal)) + flt(amount)

	plan_order = [row.cheque for row in plan.cheques]
	debts = []
	for journal in journals:
		dims = per_journal.get(journal, {})
		order = plan_order if journal == plan.journal_entry else sorted(dims)
		extra = -flt(unattributed.get(journal))  # outside credits, applied FIFO
		posting_date = frappe.db.get_value("Journal Entry", journal, "posting_date")
		for dim in order:
			amount = round_amount(dims.get(dim, 0), plan.currency)
			take = min(max(extra, 0), amount)
			extra = round_amount(extra - take, plan.currency)
			amount = round_amount(amount - take, plan.currency)
			debts.append(
				frappe._dict(
					journal_entry=journal,
					cheque=dim,
					amount=amount,
					exchange_rate=get_ledger_exchange_rate(journal, plan.installments_account, dim),
					is_plan=journal == plan.journal_entry,
					posting_date=posting_date,
				)
			)
	# bounced installment cheques first (oldest return first), then the plan in order
	bounced = sorted(
		(d for d in debts if not d.is_plan), key=lambda d: (getdate(d.posting_date), d.journal_entry)
	)
	return bounced + [d for d in debts if d.is_plan]


def allocate_credit(plan, amount: float, debts=None) -> list[frappe._dict]:
	"""Split a credit to A6 over the open debts (R3). ``debts`` is consumed, so
	several credits in one document can be allocated one after the other."""
	debts = get_open_debts(plan) if debts is None else debts
	left = round_amount(amount, plan.currency)
	total = round_amount(sum(d.amount for d in debts), plan.currency)
	if left > total:
		frappe.throw(
			_("{0} exceeds what is outstanding on installment plan {1} ({2}).").format(
				left, plan.name, total
			),
			InstallmentPlanError,
			title=_("Overpayment"),
		)
	rows = []
	for debt in debts:
		if left <= 0:
			break
		take = round_amount(min(debt.amount, left), plan.currency)
		if take <= 0:
			continue
		debt.amount = round_amount(debt.amount - take, plan.currency)
		left = round_amount(left - take, plan.currency)
		rows.append(frappe._dict(debt, amount=take))
	return rows


# ---------------------------------------------------------------------------
# position and schedule
# ---------------------------------------------------------------------------
def get_closed_amount(plan_name: str) -> float:
	"""What terminations / write-offs moved out of A6."""
	return sum(
		flt(v)
		for v in frappe.get_all(
			CLOSURE, filters={"installment_plan": plan_name, "docstatus": 1}, pluck="total_amount"
		)
	)


def get_plan_position(plan) -> frappe._dict:
	currency = plan.currency
	open_ = round_amount(sum(d.amount for d in get_open_debts(plan)), currency)
	pending = round_amount(
		sum(flt(c.amount) for c in get_installment_cheques(plan.name) if counts_as(c) == "pending"),
		currency,
	)
	closed = round_amount(get_closed_amount(plan.name), currency)
	paid = round_amount(flt(plan.total_amount) - open_ - pending - closed, currency)
	return frappe._dict(open=open_, pending=pending, closed=closed, paid=paid)


def get_schedule(plan, position=None) -> list[frappe._dict]:
	"""Dynamic distribution (R4): paid money first, then pending cheques, by due date."""
	position = position or get_plan_position(plan)
	paid, pending = position.paid, position.pending
	closed_status = {"Terminated": "Transferred", "Written Off": "Written Off"}.get(plan.status)
	rows = []
	for row in sorted(plan.installments, key=lambda r: (getdate(r.due_date), r.idx)):
		amount = flt(row.amount)
		p = round_amount(min(amount, max(paid, 0)), plan.currency)
		paid = round_amount(paid - p, plan.currency)
		q = round_amount(min(amount - p, max(pending, 0)), plan.currency)
		pending = round_amount(pending - q, plan.currency)
		outstanding = round_amount(amount - p - q, plan.currency)
		if outstanding <= 0 and not q:
			status = "Paid"
		elif outstanding <= 0:
			status = "Pending Cheque"
		elif closed_status:
			status = closed_status
		elif getdate(row.due_date) < getdate(today()):
			status = "Overdue"
		elif p:
			status = "Partially Paid"
		else:
			status = "Pending"
		rows.append(
			frappe._dict(
				name=row.name, paid_amount=p, pending_amount=q, outstanding_amount=outstanding, status=status
			)
		)
	return rows


def plan_status(plan, position, schedule) -> str:
	if plan.docstatus == 2:
		return "Cancelled"
	if plan.docstatus == 0:
		return "Draft"
	closure = frappe.db.get_value(
		CLOSURE, {"installment_plan": plan.name, "docstatus": 1}, "closure_type", order_by="creation desc"
	)
	if closure:
		return "Terminated" if closure == "Terminate" else "Written Off"
	if not position.open and not position.pending:
		return "Completed"
	if any(r.status == "Overdue" for r in schedule):
		return "Overdue"
	return "Active"


def refresh_plan(plan_name: str, reference_doc=None):
	"""Recompute the schedule, totals and status of a plan and move its original
	cheques between Under Installment and Settled when it completes / reopens."""
	if not plan_name or not frappe.db.exists(PLAN, plan_name):
		return
	frappe.db.get_value(PLAN, plan_name, "name", for_update=True)
	plan = frappe.get_doc(PLAN, plan_name)
	if plan.docstatus != 1:
		return

	position = get_plan_position(plan)
	plan.status = plan_status(plan, position, [])
	schedule = get_schedule(plan, position)
	plan.status = plan_status(plan, position, schedule)
	for row in schedule:
		frappe.db.set_value(
			"Cheque Installment",
			row.name,
			{
				"paid_amount": row.paid_amount,
				"pending_amount": row.pending_amount,
				"outstanding_amount": row.outstanding_amount,
				"status": row.status,
			},
			update_modified=False,
		)
	plan.db_set(
		{
			"paid_amount": position.paid,
			"pending_amount": position.pending,
			"outstanding_amount": position.open,
			"closed_amount": position.closed,
			"status": plan.status,
		},
		update_modified=False,
	)
	sync_original_cheques(plan, reference_doc)
	return position


def sync_original_cheques(plan, reference_doc=None):
	"""Completed plan: the original cheques are settled. A completed plan that
	opens again (e.g. a collection is cancelled) puts them back under installment."""
	from erpnext.cheques.engine.lifecycle import apply_operation, lock_cheque
	from erpnext.cheques.engine.state_machine import OP_MARK_SETTLED, OP_PLAN_REOPEN

	if plan.status in CLOSED_PLAN_STATUSES:
		return  # the closure document decided for every cheque
	for row in plan.cheques:
		status = frappe.db.get_value(CHEQUE_DIMENSION_DOCTYPE, row.cheque, "status")
		if plan.status == "Completed" and status == UNDER_INSTALLMENT:
			apply_operation(
				lock_cheque(row.cheque),
				OP_MARK_SETTLED,
				reference_doc or plan,
				today(),
				remarks=_("Installment plan {0} completed").format(plan.name),
			)
		elif plan.status in OPEN_PLAN_STATUSES and status == SETTLED:
			apply_operation(
				lock_cheque(row.cheque),
				OP_PLAN_REOPEN,
				reference_doc or plan,
				today(),
				remarks=_("Installment plan {0} has an outstanding again").format(plan.name),
			)


def refresh_plans_of_cheques(cheque_names, reference_doc=None):
	plans = {
		p
		for p in frappe.get_all(
			CHEQUE_DIMENSION_DOCTYPE,
			filters={"name": ("in", list(cheque_names)), "installment_plan": ("is", "set")},
			pluck="installment_plan",
		)
	}
	for plan in sorted(plans):
		refresh_plan(plan, reference_doc)


# ---------------------------------------------------------------------------
# documents of a plan: LIFO
# ---------------------------------------------------------------------------
def get_plan_documents(plan_name: str) -> list[frappe._dict]:
	"""Submitted documents that act on the plan, oldest first."""
	docs = []
	for doctype in (PAYMENT, CLOSURE, "Cheque Entry"):
		for row in frappe.get_all(
			doctype,
			filters={"installment_plan": plan_name, "docstatus": 1},
			fields=["name", "creation"],
		):
			docs.append(frappe._dict(doctype=doctype, name=row.name, creation=row.creation))
	return sorted(docs, key=lambda d: d.creation)


def validate_latest_plan_document(plan_name: str, doc):
	created = get_datetime(doc.creation)
	later = [
		d for d in get_plan_documents(plan_name) if get_datetime(d.creation) > created and d.name != doc.name
	]
	if later:
		frappe.throw(
			_(
				"{0} cannot be cancelled: {1} was posted on installment plan {2} after it. Cancel it first."
			).format(doc.name, frappe.get_desk_link(later[-1].doctype, later[-1].name), plan_name),
			InstallmentPlanError,
		)


def validate_plan_open(plan, action: str):
	if plan.docstatus != 1 or plan.status not in OPEN_PLAN_STATUSES:
		frappe.throw(
			_("Installment plan {0} is {1}: {2} is not possible.").format(plan.name, _(plan.status), action),
			InstallmentPlanError,
		)


def validate_plan_not_closed(plan_name: str):
	"""Undoing a document of a plan is fine while the plan is open or completed,
	not once a termination / write-off closed it (cancel the closure first)."""
	status, docstatus = frappe.db.get_value(PLAN, plan_name, ["status", "docstatus"])
	if docstatus != 1 or status in CLOSED_PLAN_STATUSES:
		frappe.throw(
			_("Installment plan {0} is {1}. Cancel its closure first.").format(plan_name, _(status)),
			InstallmentPlanError,
		)


def validate_cheque_change_allowed(cheque):
	"""Undoing an operation on a cheque of a terminated / written-off plan would
	change a plan that is already closed: the closure must be cancelled first."""
	if not cheque.installment_plan:
		return
	status = frappe.db.get_value(PLAN, cheque.installment_plan, "status")
	if status in CLOSED_PLAN_STATUSES:
		closure = frappe.db.get_value(
			CLOSURE, {"installment_plan": cheque.installment_plan, "docstatus": 1}, "name"
		)
		frappe.throw(
			_("Cheque {0} belongs to installment plan {1}, closed by {2}. Cancel the closure first.").format(
				cheque.name, cheque.installment_plan, frappe.get_desk_link(CLOSURE, closure)
			),
			InstallmentPlanError,
		)


# ---------------------------------------------------------------------------
# reconciliation (I1 .. I6), used by the tests and the GL reconciliation report
# ---------------------------------------------------------------------------
def reconcile_plan(plan_name: str) -> frappe._dict:
	"""Independent recomputation of what the plan received.

	money     = credits to the plan's A6 debts that brought money in: installment
	            payments, Settle operations on bounced installment cheques and any
	            voucher from outside the module (Payment Entry, reconciliation)
	realised  = installment cheques collected or derecognised (I3)
	I3 holds when position.paid == money + realised.
	"""
	plan = frappe.get_doc(PLAN, plan_name)
	position = get_plan_position(plan)
	journals = get_debt_journals(plan)
	ple = frappe.qb.DocType("Payment Ledger Entry")
	credits = (
		frappe.qb.from_(ple)
		.select(ple.voucher_type, ple.voucher_no, Sum(ple.amount_in_account_currency))
		.where(
			(ple.against_voucher_type == "Journal Entry")
			& (ple.against_voucher_no.isin(journals or [""]))
			& (ple.account == plan.installments_account)
			& (ple.party == plan.customer)
			& (ple.delinked == 0)
			& (ple.amount_in_account_currency < 0)
		)
		.groupby(ple.voucher_type, ple.voucher_no)
	).run()
	money = 0.0
	for voucher_type, voucher_no, amount in credits:
		if is_money_voucher(voucher_type, voucher_no):
			money -= flt(amount)
	realised = sum(flt(c.amount) for c in get_installment_cheques(plan.name) if counts_as(c) == "realised")
	return frappe._dict(
		position,
		money=round_amount(money, plan.currency),
		realised=round_amount(realised, plan.currency),
		debts=get_open_debts(plan),
	)


def is_money_voucher(voucher_type: str, voucher_no: str) -> bool:
	"""A credit that brought money in (not a cheque receipt, redeposit or closure)."""
	from erpnext.cheques.constants import JE_REFERENCE_NAME_FIELD, JE_REFERENCE_TYPE_FIELD

	if voucher_type != "Journal Entry":
		return True
	source = frappe.db.get_value(
		"Journal Entry", voucher_no, [JE_REFERENCE_TYPE_FIELD, JE_REFERENCE_NAME_FIELD], as_dict=True
	)
	reference_type = source.get(JE_REFERENCE_TYPE_FIELD)
	if not reference_type:
		return True  # a journal from outside the module
	if reference_type == PAYMENT:
		return True
	if reference_type == "Cheque Operation":
		operation = frappe.db.get_value(
			"Cheque Operation", source.get(JE_REFERENCE_NAME_FIELD), "operation_type"
		)
		return operation in ("Settle", "Settle by Asset")
	return False
