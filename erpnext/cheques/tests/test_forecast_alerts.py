# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 5: cash forecast and alerts.

- forecast: incoming cheques by due date, installments not covered by a cheque,
  cheques endorsed with recourse as contingent only, past-due row, cumulative net
- alerts: due cheques, overdue installments and returns reach the right roles,
  once per user (running the job again sends nothing new)
"""

import frappe
from frappe.utils import add_days, today

from erpnext.cheques.constants import ROLE_ACCOUNTS_MANAGER, ROLE_CHEQUE_MANAGER, ROLE_CHEQUE_USER
from erpnext.cheques.engine.notifications import send_company_alerts
from erpnext.cheques.report.cheque_cash_forecast import cheque_cash_forecast
from erpnext.cheques.tests.test_installments import InstallmentTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY


class TestForecastAndAlerts(InstallmentTestCase):
	def forecast(self, **filters):
		_columns, data, _message, _chart = cheque_cash_forecast.execute(
			{
				"company": TEST_COMPANY,
				"currency": "INR",
				"from_date": today(),
				"to_date": add_days(today(), 27),
				"periodicity": "Weekly",
				**filters,
			}
		)
		return data

	def test_cash_forecast(self):
		self.receive(amounts=(100,), posting_date=add_days(today(), -10), due_date=add_days(today(), -2))
		self.receive(amounts=(300,), due_date=add_days(today(), 3))
		(endorsed,) = self.cheques_of(self.receive(amounts=(500,), due_date=add_days(today(), 9)))
		self.operate("Endorse With Recourse", [endorsed], endorsee="_Test Supplier")
		(x1,) = self.returned_cheques(600)
		plan = self.make_plan([x1], [200, 200, 200])  # due today, +30, +60
		self.plan_cheque(plan, 150)  # covers 150 of the first installment (cheque due today)

		data = self.forecast()
		past, week1 = data[0], data[1]
		self.assertEqual((past.period, past.incoming), ("Past Due", 100))
		# week 1: the 300 cheque + the 150 installment cheque, and 50 of installment 1 not covered
		self.assertEqual((week1.incoming, week1.installments, week1.outgoing), (450, 50, 0))
		self.assertEqual(data[2].contingent, 500)  # endorsed with recourse: not in the net
		self.assertEqual(data[2].net, 0)
		self.assertEqual(data[-1].cumulative, 600)  # 100 + 450 + 50; later installments are beyond the range
		self.assertEqual(len(data), 5)  # past due + 4 weeks

	def test_alerts_once_per_user(self):
		operations = self.make_user("ops.cheques@example.com", ROLE_CHEQUE_USER)
		finance = self.make_user("fin.cheques@example.com", ROLE_CHEQUE_MANAGER, ROLE_ACCOUNTS_MANAGER)
		(due,) = self.cheques_of(self.receive(amounts=(250,), due_date=add_days(today(), 2)))
		self.receive(amounts=(999,), due_date=add_days(today(), 60))  # beyond the reminder days

		settings = frappe._dict(company=TEST_COMPANY, reminder_days=3, endorsement_confirmation_days=0)
		self.assertGreater(send_company_alerts(settings), 0)
		alerts = frappe.get_all(
			"Notification Log",
			filters={"for_user": operations, "document_type": "Cheque"},
			pluck="document_name",
		)
		self.assertEqual(alerts, [due])
		self.assertEqual(send_company_alerts(settings), 0)  # nothing twice

		# a return reaches finance at once
		self.operate("Return", [due], return_reason=self.reason())
		subjects = frappe.get_all(
			"Notification Log",
			filters={"for_user": finance, "document_type": "Cheque", "document_name": due},
			pluck="subject",
		)
		self.assertTrue(any("returned" in s for s in subjects), subjects)

	def test_overdue_installment_alert(self):
		finance = self.make_user("fin2.cheques@example.com", ROLE_CHEQUE_MANAGER)
		start = add_days(today(), -40)
		(x1,) = self.cheques_of(self.receive(amounts=(400,), posting_date=start))
		self.operate("Return", [x1], return_reason=self.reason(), posting_date=start)
		plan = frappe.get_doc(
			{
				"doctype": "Cheque Installment Plan",
				"company": TEST_COMPANY,
				"customer": self.cheque(x1).party,
				"posting_date": start,
				"cheques": [{"cheque": x1}],
				"installments": [
					{"due_date": add_days(today(), -5), "amount": 100},
					{"due_date": add_days(today(), 30), "amount": 300},
				],
			}
		).insert()
		plan.submit()
		send_company_alerts(frappe._dict(company=TEST_COMPANY, reminder_days=0))
		(subject,) = frappe.get_all(
			"Notification Log",
			filters={
				"for_user": finance,
				"document_type": "Cheque Installment Plan",
				"document_name": plan.name,
			},
			pluck="subject",
		)
		self.assertIn("overdue", subject)
		self.assertIn("1 installment", subject)

	def test_workspace(self):
		"""The workspace, its number cards and the sidebar point only at things that exist."""
		workspace = frappe.get_doc("Workspace", "Cheques")
		for link in workspace.links:
			if link.type == "Link":
				doctype = "Report" if link.link_type == "Report" else "DocType"
				self.assertTrue(frappe.db.exists(doctype, link.link_to), link.link_to)
		for card in workspace.number_cards:
			doc = frappe.get_doc("Number Card", card.number_card_name)
			frappe.get_all(doc.document_type, filters=frappe.parse_json(doc.filters_json), limit=1)
		sidebar = frappe.get_doc("Workspace Sidebar", "Cheques")
		for item in sidebar.items:
			if item.type == "Link":
				self.assertTrue(frappe.db.exists(item.link_type, item.link_to), item.link_to)
		self.assertTrue(frappe.db.exists("Desktop Icon", "Cheques"))
