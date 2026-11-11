# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Installment collection: collected, pending cheques, outstanding and overdue.

Everything is derived at run time from the ledger and the installment cheques
(get_plan_position / get_schedule), never from the stored schedule, so the
report is right even if the hourly refresh has not run.
"""

import frappe
from frappe import _
from frappe.utils import date_diff, flt, getdate, today

from erpnext.cheques.engine.installments import (
	PLAN,
	counts_as,
	get_installment_cheques,
	get_plan_position,
	get_schedule,
	plan_status,
)
from erpnext.cheques.engine.precision import round_amount


def execute(filters=None):
	filters = frappe._dict(filters or {})
	data = get_data(filters)
	return get_columns(), data, None, None, get_summary(data)


def get_columns():
	def money(label, fieldname):
		return {
			"label": label,
			"fieldname": fieldname,
			"fieldtype": "Currency",
			"options": "currency",
			"width": 120,
		}

	return [
		{"label": _("Plan"), "fieldname": "plan", "fieldtype": "Link", "options": PLAN, "width": 170},
		{
			"label": _("Customer"),
			"fieldname": "customer",
			"fieldtype": "Link",
			"options": "Customer",
			"width": 150,
		},
		{"label": _("Installment"), "fieldname": "installment", "fieldtype": "Int", "width": 80},
		{"label": _("Due Date"), "fieldname": "due_date", "fieldtype": "Date", "width": 100},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		money(_("Amount"), "amount"),
		money(_("Collected"), "paid_amount"),
		money(_("Pending Cheques"), "pending_amount"),
		money(_("Outstanding"), "outstanding_amount"),
		money(_("Overdue"), "overdue_amount"),
		{"label": _("Days Overdue"), "fieldname": "days_overdue", "fieldtype": "Int", "width": 90},
		{"label": _("Status"), "fieldname": "status", "fieldtype": "Data", "width": 120},
		{"label": _("Pending Cheques (Details)"), "fieldname": "cheques", "fieldtype": "Data", "width": 220},
	]


def get_data(filters):
	conditions = {"company": filters.company, "docstatus": 1}
	if filters.get("customer"):
		conditions["customer"] = filters.customer
	if filters.get("installment_plan"):
		conditions["name"] = filters.installment_plan
	if not filters.get("include_closed"):
		conditions["status"] = ("not in", ("Completed", "Terminated", "Written Off", "Cancelled"))

	from_date = getdate(filters.from_date) if filters.get("from_date") else None
	to_date = getdate(filters.to_date) if filters.get("to_date") else None
	data = []
	for name in frappe.get_list(
		PLAN, filters=conditions, pluck="name", order_by="posting_date asc, name asc"
	):
		plan = frappe.get_doc(PLAN, name)
		position = get_plan_position(plan)
		schedule = {r.name: r for r in get_schedule(plan, position)}
		status = plan_status(plan, position, list(schedule.values()))
		pending_cheques = [
			f"{c.name} ({c.status})" for c in get_installment_cheques(plan.name) if counts_as(c) == "pending"
		]
		rows = []
		for row in sorted(plan.installments, key=lambda r: (getdate(r.due_date), r.idx)):
			live = schedule[row.name]
			due = getdate(row.due_date)
			if (from_date and due < from_date) or (to_date and due > to_date):
				continue
			if filters.get("status") and live.status != filters.status:
				continue
			overdue = live.outstanding_amount if live.status == "Overdue" else 0
			rows.append(
				{
					"indent": 1,
					"plan": plan.name,
					"customer": plan.customer,
					"installment": row.idx,
					"due_date": row.due_date,
					"currency": plan.currency,
					"amount": flt(row.amount),
					"paid_amount": live.paid_amount,
					"pending_amount": live.pending_amount,
					"outstanding_amount": live.outstanding_amount,
					"overdue_amount": overdue,
					"days_overdue": date_diff(today(), due) if overdue else 0,
					"status": _(live.status),
				}
			)
		if not rows:
			continue

		def total(field, rows=rows):
			return round_amount(sum(flt(r[field]) for r in rows), plan.currency)

		data.append(
			{
				"indent": 0,
				"plan": plan.name,
				"customer": plan.customer,
				"currency": plan.currency,
				"amount": total("amount"),
				"paid_amount": total("paid_amount"),
				"pending_amount": total("pending_amount"),
				"outstanding_amount": total("outstanding_amount"),
				"overdue_amount": total("overdue_amount"),
				"days_overdue": max(r["days_overdue"] for r in rows),
				"status": _(status),
				"cheques": ", ".join(pending_cheques),
			}
		)
		data.extend(rows)
	return data


def get_summary(data):
	plans = [r for r in data if r["indent"] == 0]
	currencies = {r["currency"] for r in plans}
	if len(currencies) != 1:
		return [{"value": len(plans), "label": _("Plans"), "datatype": "Int"}]
	currency = currencies.pop()

	def card(label, field, indicator):
		return {
			"value": round_amount(sum(flt(r[field]) for r in plans), currency),
			"label": label,
			"datatype": "Currency",
			"currency": currency,
			"indicator": indicator,
		}

	return [
		card(_("Collected"), "paid_amount", "Green"),
		card(_("Pending Cheques"), "pending_amount", "Blue"),
		card(_("Outstanding"), "outstanding_amount", "Orange"),
		card(_("Overdue"), "overdue_amount", "Red"),
	]
