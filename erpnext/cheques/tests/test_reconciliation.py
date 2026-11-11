# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 5: GL reconciliation, installment collection and return charges.

- clearing accounts: each cheque sits on the accounts its status implies; a
  status that does not match the ledger is reported, never corrected
- A6: plan balance from the Payment Ledger against GL on the cheque dimensions;
  a payment matched from outside the module (no dimension) is listed and
  explains the difference exactly; A6 balances outside any plan are reported
- installment collection: collected / pending cheques / outstanding / overdue,
  derived at run time (stale stored schedule does not matter)
- return charges: every return keeps its own charges; an installment cheque's
  charges are a separate debt on the customer receivable
"""

import frappe
from frappe.utils import add_days, today

from erpnext.cheques.constants import DEPOSITED, IN_SAFE
from erpnext.cheques.engine.ledger import get_return_charges
from erpnext.cheques.engine.reconciliation import (
	get_clearing_differences,
	get_plan_gl_reconciliation,
	get_unlinked_a6_balances,
)
from erpnext.cheques.report.cheque_clearing_reconciliation import cheque_clearing_reconciliation
from erpnext.cheques.report.installment_collection import installment_collection
from erpnext.cheques.report.installment_gl_reconciliation import installment_gl_reconciliation
from erpnext.cheques.report.returned_cheques import returned_cheques
from erpnext.cheques.tests.test_incoming import CASH, CUSTOMER
from erpnext.cheques.tests.test_installments import DEBTORS, InstallmentTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY

OTHER_CUSTOMER = "_Test Customer 1"


class TestReconciliation(InstallmentTestCase):
	def external_payment(self, account, amount, journal=None, party=CUSTOMER):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Customer",
				"party": party,
				"paid_from": account,
				"paid_to": CASH,
				"paid_amount": amount,
				"received_amount": amount,
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": frappe.generate_hash(length=8),
				"reference_date": today(),
				"references": [
					{
						"reference_doctype": "Journal Entry",
						"reference_name": journal,
						"allocated_amount": amount,
					}
				]
				if journal
				else [],
			}
		).insert()
		payment.submit()
		return payment

	# ------------------------------------------------------------------
	# clearing accounts
	# ------------------------------------------------------------------
	def test_clearing_accounts_match_status(self):
		a, b, c = self.cheques_of(self.receive(amounts=(100, 200, 300)))
		self.operate("Deposit", [b], bank_account=self.inr.bank_account)
		self.operate("Endorse With Recourse", [c], endorsee="_Test Supplier")

		for name in (a, b, c):
			self.assertEqual(get_clearing_differences(TEST_COMPANY, cheque=name), [])
		rows = get_clearing_differences(TEST_COMPANY, cheque=c, only_differences=False)
		self.assertEqual(sorted(r.expected for r in rows), [-300, 300])  # A7 debit, L2 credit
		self.assertTrue(all(r.difference == 0 for r in rows))

		# a status that does not match the ledger is reported on both accounts
		frappe.db.set_value("Cheque", b, "status", IN_SAFE)
		rows = {r.account: r for r in get_clearing_differences(TEST_COMPANY, cheque=b)}
		self.assertEqual(
			{a: (r.expected, r.gl_balance, r.difference) for a, r in rows.items()},
			{
				self.inr.cheques_in_safe_account: (200, 0, -200),
				self.inr.under_collection_account: (0, 200, 200),
			},
		)
		frappe.db.set_value("Cheque", b, "status", DEPOSITED)

		_columns, data = cheque_clearing_reconciliation.execute(
			{"company": TEST_COMPANY, "only_differences": 1}
		)
		self.assertFalse([r for r in data if r.cheque in (a, b, c)])

	# ------------------------------------------------------------------
	# A6
	# ------------------------------------------------------------------
	def test_a6_external_payment_explains_the_difference(self):
		x1, x2 = self.returned_cheques(500, 300)
		plan = self.make_plan([x1, x2], [400, 400])
		r = get_plan_gl_reconciliation(plan)
		self.assertEqual(
			(r.ple_open, r.gl_balance, r.external, r.difference, r.unexplained), (800, 800, 0, 0, 0)
		)

		# a Payment Entry matched on the plan journal: no cheque dimension
		payment = self.external_payment(plan.installments_account, 250, plan.journal_entry)
		r = get_plan_gl_reconciliation(plan)
		self.assertEqual(
			(r.ple_open, r.gl_balance, r.external, r.difference, r.unexplained), (550, 800, -250, 250, 0)
		)
		self.assertEqual([(e.voucher_no, e.amount) for e in r.external_rows], [(payment.name, -250)])
		# R3 allocates it to the first original cheque: that is where GL differs
		self.assertEqual(
			{c.cheque: (c.ple_open, c.gl_balance, c.difference) for c in r.cheques},
			{x1: (250, 500, 250), x2: (300, 300, 0)},
		)

		# the module's own payments carry the dimension: the explained gap stays the same
		self.pay(plan, 550)
		r = get_plan_gl_reconciliation(plan)
		self.assertEqual((r.ple_open, r.gl_balance, r.external, r.unexplained), (0, 250, -250, 0))

		_columns, data = installment_gl_reconciliation.execute(
			{"company": TEST_COMPANY, "installment_plan": plan.name}
		)
		self.assertEqual(
			[(d["row_type"].split(" ")[0], d.get("cheque") or d.get("voucher_no")) for d in data],
			[("Plan", None), ("Cheque", x1), ("External", payment.name)],
		)
		self.assertEqual(data[0]["unexplained"], 0)

	def test_a6_balance_outside_any_plan(self):
		(x1,) = self.returned_cheques(400)
		plan = self.make_plan([x1], [400])
		self.assertEqual(get_unlinked_a6_balances(TEST_COMPANY), [])
		# ERPNext matches an unallocated receipt to the plan's open journal by itself:
		# that is an external credit of the plan, not an unexplained balance
		self.external_payment(plan.installments_account, 60)
		self.assertEqual(get_plan_gl_reconciliation(plan).external, -60)
		self.assertEqual(get_unlinked_a6_balances(TEST_COMPANY), [])

		# a customer without any plan: nothing explains the balance on A6
		self.external_payment(plan.installments_account, 25, party=OTHER_CUSTOMER)
		rows = get_unlinked_a6_balances(TEST_COMPANY)
		self.assertEqual(
			[(u.account, u.customer, u.amount) for u in rows],
			[(plan.installments_account, OTHER_CUSTOMER, -25)],
		)
		_columns, data = installment_gl_reconciliation.execute({"company": TEST_COMPANY})
		self.assertEqual((data[-1]["customer"], data[-1]["unexplained"]), (OTHER_CUSTOMER, -25))

	# ------------------------------------------------------------------
	# installment collection
	# ------------------------------------------------------------------
	def test_installment_collection_report(self):
		start = add_days(today(), -60)
		(x1,) = self.cheques_of(self.receive(amounts=(900,), posting_date=start))
		self.operate("Return", [x1], return_reason=self.reason(), posting_date=start)
		plan = frappe.get_doc(
			{
				"doctype": "Cheque Installment Plan",
				"company": TEST_COMPANY,
				"customer": CUSTOMER,
				"posting_date": start,
				"cheques": [{"cheque": x1}],
				"installments": [
					{"due_date": add_days(today(), -30), "amount": 300},
					{"due_date": add_days(today(), -10), "amount": 300},
					{"due_date": add_days(today(), 20), "amount": 300},
				],
			}
		).insert()
		plan.submit()
		self.pay(plan, 200)
		self.plan_cheque(plan, 250)

		# a stale stored schedule must not change the report
		frappe.db.set_value("Cheque Installment", {"parent": plan.name}, "paid_amount", 0)
		_columns, data, _m, _c, summary = installment_collection.execute(
			{"company": TEST_COMPANY, "installment_plan": plan.name}
		)
		head, rows = data[0], data[1:]
		self.assertEqual(
			[
				(r["paid_amount"], r["pending_amount"], r["outstanding_amount"], r["overdue_amount"])
				for r in rows
			],
			[(200, 100, 0, 0), (0, 150, 150, 150), (0, 0, 300, 0)],
		)
		self.assertEqual([r["days_overdue"] for r in rows], [0, 10, 0])
		self.assertEqual(
			(head["paid_amount"], head["pending_amount"], head["outstanding_amount"], head["overdue_amount"]),
			(200, 250, 450, 150),
		)
		self.assertIn("(In Safe)", head["cheques"])
		self.assertEqual([s["value"] for s in summary], [200, 250, 450, 150])

		_columns, data, *_rest = installment_collection.execute(
			{"company": TEST_COMPANY, "installment_plan": plan.name, "status": "Overdue"}
		)
		self.assertEqual([r.get("installment") for r in data], [None, 2])

	# ------------------------------------------------------------------
	# return charges
	# ------------------------------------------------------------------
	def return_with_charges(self, name, charges):
		return self.operate(
			"Return",
			[],
			items=[{"cheque": name, "charges": charges}],
			return_reason=self.reason(),
			recover_charges=1,
		)

	def test_previous_return_charges(self):
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		self.operate("Deposit", [name], bank_account=self.inr.bank_account)
		first = self.return_with_charges(name, 15).items[0].journal_entry
		self.operate("Redeposit", [name], bank_account=self.inr.bank_account)
		second = self.return_with_charges(name, 20).items[0].journal_entry

		charges = get_return_charges(self.cheque(name))
		self.assertEqual(
			[(c.journal_entry, c.amount, c.is_current, c.separate_debt) for c in charges],
			[(first, 15, False, False), (second, 20, True, False)],
		)
		_columns, data = returned_cheques.execute({"company": TEST_COMPANY, "direction": "Incoming"})
		row = next(r for r in data if r.name == name)
		self.assertEqual((row.current_charges, row.previous_charges, row.charges_outstanding), (20, 15, 0))

	def test_installment_cheque_charges_on_customer_account(self):
		(x1,) = self.returned_cheques(500)
		plan = self.make_plan([x1], [500])
		(c1,) = self.cheques_of(self.plan_cheque(plan, 500))
		self.operate("Deposit", [c1], bank_account=self.inr.bank_account)
		self.return_with_charges(c1, 12)

		(charge,) = get_return_charges(self.cheque(c1))
		self.assertEqual((charge.account, charge.amount, charge.separate_debt), (DEBTORS, 12, True))
		self.assertEqual(charge.outstanding, 12)
		_columns, data = returned_cheques.execute({"company": TEST_COMPANY, "direction": "Incoming"})
		row = next(r for r in data if r.name == c1)
		self.assertEqual((row.current_charges, row.charges_outstanding), (12, 12))
		# the plan does not carry the charges (R2)
		self.assertEqual(get_plan_gl_reconciliation(plan).ple_open, 500)
