# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Cash forecast from cheques and installments, per period, in one currency.

Inflows:  incoming cheques In Safe / Deposited (by due date) and the part of
          installments not covered by any cheque (by installment due date).
Outflows: issued cheques not yet cleared (by due date).
Contingent (not in the net): cheques endorsed with recourse, which come back to
          the company if the drawer does not pay.

Amounts stay in the chosen currency (no conversion). Items due before the start
date are shown in a first "Past Due" row. Everything is read at run time.
"""

import frappe
from frappe import _
from frappe.utils import add_days, add_months, flt, get_first_day, getdate, today

from erpnext.cheques.constants import DEPOSITED, ENDORSED_WR, IN_SAFE, INCOMING, ISSUED, OUTGOING
from erpnext.cheques.engine.installments import OPEN_PLAN_STATUSES, PLAN, get_plan_position, get_schedule
from erpnext.cheques.engine.precision import round_amount

PAST_DUE = "Past Due"


def execute(filters=None):
	filters = frappe._dict(filters or {})
	filters.from_date = getdate(filters.get("from_date") or today())
	filters.to_date = getdate(filters.get("to_date") or add_days(filters.from_date, 90))
	filters.currency = filters.get("currency") or frappe.get_cached_value(
		"Company", filters.company, "default_currency"
	)
	data = get_data(filters)
	return get_columns(), data, None, get_chart(data)


def get_columns():
	def money(label, fieldname):
		return {
			"label": label,
			"fieldname": fieldname,
			"fieldtype": "Currency",
			"options": "currency",
			"width": 140,
		}

	return [
		{"label": _("Period"), "fieldname": "period", "fieldtype": "Data", "width": 170},
		{"label": _("From"), "fieldname": "from_date", "fieldtype": "Date", "width": 95},
		{"label": _("To"), "fieldname": "to_date", "fieldtype": "Date", "width": 95},
		{
			"label": _("Currency"),
			"fieldname": "currency",
			"fieldtype": "Link",
			"options": "Currency",
			"hidden": 1,
		},
		money(_("Incoming Cheques"), "incoming"),
		money(_("Installments (No Cheque Yet)"), "installments"),
		money(_("Issued Cheques"), "outgoing"),
		money(_("Net"), "net"),
		money(_("Cumulative Net"), "cumulative"),
		money(_("Endorsed with Recourse (Contingent)"), "contingent"),
		{"label": _("Documents"), "fieldname": "count", "fieldtype": "Int", "width": 90},
	]


def get_periods(filters) -> list[frappe._dict]:
	periods = [frappe._dict(period=_(PAST_DUE), from_date=None, to_date=add_days(filters.from_date, -1))]
	start = filters.from_date
	while start <= filters.to_date:
		if filters.get("periodicity") == "Daily":
			end = start
		elif filters.get("periodicity") == "Monthly":
			end = add_days(add_months(get_first_day(start), 1), -1)
		else:
			end = add_days(start, 6)
		end = min(getdate(end), filters.to_date)
		periods.append(
			frappe._dict(
				period=f"{frappe.format(start, 'Date')} - {frappe.format(end, 'Date')}",
				from_date=start,
				to_date=end,
			)
		)
		start = add_days(end, 1)
	return periods


def get_items(filters) -> list[tuple]:
	"""(date, column, amount) for every expected movement in the currency."""
	items = []
	base = {"company": filters.company, "currency": filters.currency, "due_date": ("<=", filters.to_date)}
	for row in frappe.get_list(
		"Cheque",
		filters={**base, "direction": INCOMING, "status": ("in", (IN_SAFE, DEPOSITED))},
		fields=["due_date", "amount"],
	):
		items.append((getdate(row.due_date), "incoming", flt(row.amount)))
	for row in frappe.get_list(
		"Cheque", filters={**base, "direction": OUTGOING, "status": ISSUED}, fields=["due_date", "amount"]
	):
		items.append((getdate(row.due_date), "outgoing", flt(row.amount)))
	for row in frappe.get_list(
		"Cheque",
		filters={**base, "direction": INCOMING, "status": ENDORSED_WR},
		fields=["due_date", "amount"],
	):
		items.append((getdate(row.due_date), "contingent", flt(row.amount)))

	for name in frappe.get_list(
		PLAN,
		filters={
			"company": filters.company,
			"currency": filters.currency,
			"docstatus": 1,
			"status": ("in", OPEN_PLAN_STATUSES),
		},
		pluck="name",
	):
		plan = frappe.get_doc(PLAN, name)
		schedule = {r.name: r for r in get_schedule(plan, get_plan_position(plan))}
		for row in plan.installments:
			outstanding = schedule[row.name].outstanding_amount
			if outstanding > 0 and getdate(row.due_date) <= filters.to_date:
				items.append((getdate(row.due_date), "installments", outstanding))
	return items


def get_data(filters):
	periods = get_periods(filters)
	for p in periods:
		p.update(currency=filters.currency, incoming=0, installments=0, outgoing=0, contingent=0, count=0)
	for date, column, amount in get_items(filters):
		period = (
			periods[0]
			if date < filters.from_date
			else next(p for p in periods[1:] if p.from_date <= date <= p.to_date)
		)
		period[column] += amount
		period.count += 1

	cumulative = 0
	for p in periods:
		for column in ("incoming", "installments", "outgoing", "contingent"):
			p[column] = round_amount(p[column], filters.currency)
		p.net = round_amount(p.incoming + p.installments - p.outgoing, filters.currency)
		cumulative = round_amount(cumulative + p.net, filters.currency)
		p.cumulative = cumulative
	return [p for p in periods if p.count or p.from_date]


def get_chart(data):
	rows = [r for r in data if r.from_date]
	return {
		"data": {
			"labels": [r.period for r in rows],
			"datasets": [
				{"name": _("Incoming Cheques"), "values": [r.incoming for r in rows]},
				{"name": _("Installments (No Cheque Yet)"), "values": [r.installments for r in rows]},
				{"name": _("Issued Cheques"), "values": [-r.outgoing for r in rows]},
			],
		},
		"type": "bar",
		"barOptions": {"stacked": 1},
	}
