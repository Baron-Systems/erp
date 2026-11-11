# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cheque alerts (Phase 5): due dates, overdue installments, returns.

System notifications (Notification Log, the bell icon; e-mailed according to
each user's notification settings). Information only: an alert never changes a
cheque or a balance, and the same alert is never sent twice to the same user.

Daily, per company with Cheque Settings:
- incoming cheques in safe due within ``reminder_days`` (or past due): deposit
- issued cheques due within ``reminder_days``: make sure the bank has the funds
- cheques endorsed with recourse not confirmed after ``endorsement_confirmation_days``
- installment plans with overdue installments (derived live from the ledger)
At once:
- a returned incoming cheque (IN-04 / INS-04)
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, fmt_money, getdate, today

from erpnext.cheques.constants import (
	ENDORSED_WR,
	IN_SAFE,
	INCOMING,
	ISSUED,
	OUTGOING,
	ROLE_ACCOUNTS_MANAGER,
	ROLE_CHEQUE_MANAGER,
	ROLE_CHEQUE_USER,
)

OPERATIONS_ROLES = (ROLE_CHEQUE_MANAGER, ROLE_CHEQUE_USER)
FINANCE_ROLES = (ROLE_CHEQUE_MANAGER, ROLE_ACCOUNTS_MANAGER)


def get_users(roles) -> list[str]:
	has_role = frappe.qb.DocType("Has Role")
	user = frappe.qb.DocType("User")
	return [
		r[0]
		for r in (
			frappe.qb.from_(has_role)
			.join(user)
			.on(user.name == has_role.parent)
			.select(user.name)
			.distinct()
			.where(
				(has_role.parenttype == "User")
				& has_role.role.isin(list(roles))
				& (user.enabled == 1)
				& (user.user_type == "System User")
				& user.name.notin(["Administrator", "Guest"])
			)
		).run()
	]


def notify(users, document_type, document_name, subject, message=None) -> int:
	"""Create one alert per user, unless that user already has the same alert."""
	from frappe.desk.doctype.notification_log.notification_log import make_notification_logs

	pending = [
		u
		for u in users
		if not frappe.db.exists(
			"Notification Log",
			{
				"for_user": u,
				"document_type": document_type,
				"document_name": document_name,
				"subject": subject,
			},
		)
	]
	if pending:
		make_notification_logs(
			{
				"type": "Alert",
				"document_type": document_type,
				"document_name": document_name,
				"subject": subject,
				"email_content": message or subject,
				"from_user": "Administrator",
			},
			pending,
		)
	return len(pending)


def _money(row):
	return fmt_money(row.amount, currency=row.currency)


# ---------------------------------------------------------------------------
# daily
# ---------------------------------------------------------------------------
def send_daily_alerts():
	for settings in frappe.get_all(
		"Cheque Settings", fields=["company", "reminder_days", "endorsement_confirmation_days"]
	):
		try:
			send_company_alerts(settings)
		except Exception:
			frappe.log_error(title=f"Cheque alerts failed for {settings.company}")


def send_company_alerts(settings) -> int:
	sent = 0
	days = cint(settings.reminder_days)
	horizon = add_days(today(), days)
	fields = ["name", "cheque_no", "party", "amount", "currency", "due_date", "endorsee", "endorsement_date"]

	operations, finance = get_users(OPERATIONS_ROLES), get_users(FINANCE_ROLES)
	if days >= 0:
		for row in frappe.get_all(
			"Cheque",
			filters={
				"company": settings.company,
				"direction": INCOMING,
				"status": IN_SAFE,
				"due_date": ("<=", horizon),
			},
			fields=fields,
		):
			late = getdate(row.due_date) < getdate(today())
			subject = (
				_("Cheque {0} of {1} ({2}) was due on {3} and is still in the safe")
				if late
				else _("Cheque {0} of {1} ({2}) is due on {3}: deposit it")
			).format(row.cheque_no, row.party, _money(row), frappe.format(row.due_date, "Date"))
			sent += notify(operations, "Cheque", row.name, subject)

		for row in frappe.get_all(
			"Cheque",
			filters={
				"company": settings.company,
				"direction": OUTGOING,
				"status": ISSUED,
				"due_date": ("<=", horizon),
			},
			fields=fields,
		):
			subject = _(
				"Issued cheque {0} to {1} ({2}) is due on {3}: make sure the funds are available"
			).format(row.cheque_no, row.party, _money(row), frappe.format(row.due_date, "Date"))
			sent += notify(finance, "Cheque", row.name, subject)

	confirmation_days = cint(settings.endorsement_confirmation_days)
	if confirmation_days > 0:
		for row in frappe.get_all(
			"Cheque",
			filters={
				"company": settings.company,
				"status": ENDORSED_WR,
				"due_date": ("<=", add_days(today(), -confirmation_days)),
			},
			fields=fields,
		):
			subject = _(
				"Cheque {0} ({1}) endorsed with recourse to {2} is not confirmed {3} days after its due date"
			).format(row.cheque_no, _money(row), row.endorsee, confirmation_days)
			sent += notify(finance, "Cheque", row.name, subject)

	sent += send_overdue_installment_alerts(settings.company, finance)
	return sent


def send_overdue_installment_alerts(company, users) -> int:
	from erpnext.cheques.engine.installments import (
		OPEN_PLAN_STATUSES,
		PLAN,
		get_plan_position,
		get_schedule,
	)

	sent = 0
	for name in frappe.get_all(
		PLAN, filters={"company": company, "docstatus": 1, "status": ("in", OPEN_PLAN_STATUSES)}, pluck="name"
	):
		plan = frappe.get_doc(PLAN, name)
		overdue = [r for r in get_schedule(plan, get_plan_position(plan)) if r.status == "Overdue"]
		if not overdue:
			continue
		amount = sum(r.outstanding_amount for r in overdue)
		subject = _("Installment plan {0} of {1}: {2} overdue in {3} installment(s) as of {4}").format(
			plan.name,
			plan.customer_name or plan.customer,
			fmt_money(amount, currency=plan.currency),
			len(overdue),
			frappe.format(today(), "Date"),
		)
		sent += notify(users, PLAN, plan.name, subject)
	return sent


# ---------------------------------------------------------------------------
# at once
# ---------------------------------------------------------------------------
def notify_returned(operation):
	"""Alert when incoming cheques are returned (called on submit of a Return)."""
	users = get_users(FINANCE_ROLES)
	if not users:
		return
	for item in operation.items:
		cheque = frappe.db.get_value(
			"Cheque",
			item.cheque,
			["name", "cheque_no", "party", "amount", "currency", "direction", "returned_count"],
			as_dict=True,
		)
		if cheque.direction != INCOMING:
			continue
		subject = _("Cheque {0} of {1} ({2}) was returned: {3} (return no. {4})").format(
			cheque.cheque_no,
			cheque.party,
			_money(cheque),
			operation.return_reason or "",
			cheque.returned_count,
		)
		notify(users, "Cheque", cheque.name, subject)
