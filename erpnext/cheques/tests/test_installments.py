# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 4 acceptance tests: installment plans (INS-01 .. INS-08).

The three scenarios reviewed with the design (allocation, A6 with several
returned cheques, the installment cheque cycle) run here on real ERPNext
documents. After every step ``assert_plan`` checks the plan invariants against
an independent recomputation from the Payment Ledger:

I1  A6 of the plan (PLE) = outstanding of the installments (+ closed amount)
I2  plan amount = paid + pending + outstanding + closed
I3  paid = money received + realised installment cheques
I4  no installment over-paid
I5  every open debt per (journal, cheque) is >= 0 and adds up to I1
I6  a closed plan has no A6 balance and no pending cheque
"""

import frappe
from frappe.utils import add_days, flt, today

from erpnext.cheques.constants import (
	ENDORSED_WR,
	IN_SAFE,
	PARTIALLY_SETTLED,
	RETURNED,
	SETTLED,
	UNDER_INSTALLMENT,
	WRITTEN_OFF,
)
from erpnext.cheques.engine.installments import (
	InstallmentPlanError,
	get_derecognition_operation,
	reconcile_plan,
	refresh_plan,
)
from erpnext.cheques.engine.ledger import get_gl_balance, get_return_debt
from erpnext.cheques.engine.lifecycle import ChequeOperationNotLatest
from erpnext.cheques.engine.outstanding import sync_pending_cheques
from erpnext.cheques.engine.state_machine import ChequeOperationNotPermitted
from erpnext.cheques.tests.test_incoming import CASH, CUSTOMER, CUSTOMER_USD, IncomingChequeTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY, USD, make_account

DEBTORS = "Debtors - _TC"


class InstallmentTestCase(IncomingChequeTestCase):
	# ------------------------------------------------------------------
	# helpers
	# ------------------------------------------------------------------
	def returned_cheques(self, *amounts, party=CUSTOMER, currency="INR", rate=1, party_account=None):
		names = self.cheques_of(
			self.receive(
				amounts=amounts, party=party, currency=currency, rate=rate, party_account=party_account
			)
		)
		self.operate("Return", names, return_reason=self.reason(), exchange_rate=rate)
		return names

	def make_plan(self, cheques, installments, customer=CUSTOMER, submit=True):
		plan = frappe.get_doc(
			{
				"doctype": "Cheque Installment Plan",
				"company": TEST_COMPANY,
				"customer": customer,
				"posting_date": today(),
				"cheques": [{"cheque": c} for c in cheques],
				"installments": [
					{"due_date": add_days(today(), 30 * i), "amount": amount}
					for i, amount in enumerate(installments)
				],
			}
		).insert()
		if submit:
			plan.submit()
		return plan

	def pay(self, plan, amount, submit=True, **kwargs):
		doc = frappe.get_doc(
			{
				"doctype": "Cheque Installment Payment",
				"installment_plan": plan.name,
				"posting_date": today(),
				"paid_to": kwargs.pop("paid_to", CASH),
				"amount": amount,
				**kwargs,
			}
		).insert()
		if submit:
			doc.submit()
		return doc

	def plan_cheque(self, plan, amount, customer=CUSTOMER, currency="INR", rate=1, items=None):
		entry = frappe.get_doc(
			{
				"doctype": "Cheque Entry",
				"entry_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Customer",
				"party": customer,
				"installment_plan": plan.name,
				"currency": currency,
				"exchange_rate": rate,
				"items": items
				or [
					{
						"cheque_no": frappe.generate_hash(length=10),
						"bank": "_Test Cheque Bank",
						"drawer_account_no": "D-9",
						"due_date": today(),
						"amount": amount,
					}
				],
			}
		).insert()
		entry.submit()
		return entry

	def close(self, plan, closure_type="Terminate", submit=True):
		doc = frappe.get_doc(
			{
				"doctype": "Cheque Installment Closure",
				"installment_plan": plan.name,
				"closure_type": closure_type,
				"posting_date": today(),
				"reason": "Customer stopped paying",
			}
		).insert()
		if submit:
			doc.submit()
		return doc

	def assert_plan(self, plan, paid, pending, open_, status, schedule=None, closed=0):
		plan.reload()
		r = reconcile_plan(plan.name)
		self.assertEqual((r.paid, r.pending, r.open, r.closed), (paid, pending, open_, closed), plan.name)
		self.assertEqual(plan.status, status)
		# I1 / I5
		self.assertEqual(flt(sum(d.amount for d in r.debts), 2), open_)
		self.assertTrue(all(d.amount >= 0 for d in r.debts))
		self.assertEqual(
			flt(sum(flt(i.outstanding_amount) for i in plan.installments), 2), flt(open_ + closed, 2)
		)
		# I2
		self.assertEqual(flt(paid + pending + open_ + closed, 2), plan.total_amount)
		# I3: paid is money received + realised cheques, nothing else
		self.assertEqual(r.paid, flt(r.money + r.realised, 2), r)
		# I4
		for row in plan.installments:
			self.assertEqual(
				flt(row.paid_amount + row.pending_amount + row.outstanding_amount, 2), flt(row.amount, 2)
			)
		self.assertEqual(
			(plan.paid_amount, plan.pending_amount, plan.outstanding_amount), (paid, pending, open_)
		)
		# I6
		if status in ("Completed", "Terminated", "Written Off"):
			self.assertEqual((r.open, r.pending), (0, 0))
		if schedule is not None:
			self.assertEqual(
				[(row.paid_amount, row.pending_amount, row.outstanding_amount) for row in plan.installments],
				schedule,
			)
		return r

	def make_user(self, email, *roles):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Test", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", email).add_roles(*roles, "Accounts User")
		return email

	def a6_by_cheque(self, plan):
		return {
			c: get_gl_balance(c, plan.installments_account).amount
			for c in {d.cheque for d in reconcile_plan(plan.name).debts}
		}


class TestInstallmentPlans(InstallmentTestCase):
	# ------------------------------------------------------------------
	# Scenario 1: allocation of payments
	# ------------------------------------------------------------------
	def test_allocation_of_payments(self):
		x1, x2 = self.returned_cheques(1000, 500)
		plan = self.make_plan([x1, x2], [500, 500, 500])

		je = plan.journal_entry
		self.assert_engine_journal(je, plan)
		self.assertEqual(self.gl(je, plan.installments_account).debit, 1500)
		self.assertEqual(self.gl(je, DEBTORS).credit, 1500)
		for name in (x1, x2):
			cheque = self.cheque(name)
			self.assertEqual((cheque.status, cheque.installment_plan), (UNDER_INSTALLMENT, plan.name))
			self.assertEqual(
				get_return_outstanding(cheque), 0, "the returned debt moved to A6, not duplicated"
			)
		self.assert_plan(plan, 0, 0, 1500, "Active", [(0, 0, 500), (0, 0, 500), (0, 0, 500)])

		self.pay(plan, 300)
		self.assert_plan(plan, 300, 0, 1200, "Active", [(300, 0, 200), (0, 0, 500), (0, 0, 500)])
		self.assertEqual(self.a6_by_cheque(plan), {x1: 700, x2: 500})  # FIFO on the original cheques

		second = self.pay(plan, 700)
		self.assert_plan(plan, 1000, 0, 500, "Active", [(500, 0, 0), (500, 0, 0), (0, 0, 500)])

		self.assertFailsWith(frappe.ValidationError, "outstanding", self.pay, plan, 600)

		last = self.pay(plan, 500)
		self.assert_plan(plan, 1500, 0, 0, "Completed", [(500, 0, 0)] * 3)
		self.assertEqual({self.cheque(x1).status, self.cheque(x2).status}, {SETTLED})

		# INS-08: LIFO; the completed plan opens again and so do its cheques
		self.assertFailsWith(InstallmentPlanError, "after it", second.cancel)
		last.cancel()
		self.assert_plan(plan, 1000, 0, 500, "Active", [(500, 0, 0), (500, 0, 0), (0, 0, 500)])
		self.assertEqual({self.cheque(x1).status, self.cheque(x2).status}, {UNDER_INSTALLMENT})

	# ------------------------------------------------------------------
	# Scenario 2: A6 with several returned cheques and a bounced installment cheque
	# ------------------------------------------------------------------
	def test_bounced_installment_cheque(self):
		x1, x2 = self.returned_cheques(1000, 500)
		plan = self.make_plan([x1, x2], [500, 500, 500])
		self.pay(plan, 300)

		entry = self.plan_cheque(plan, 700)
		(c1,) = self.cheques_of(entry)
		cheque = self.assert_invariant(c1, self.inr.cheques_in_safe_account)
		self.assertEqual((cheque.party_account, cheque.is_installment_cheque), (plan.installments_account, 1))
		self.assert_plan(plan, 300, 700, 500, "Active", [(300, 200, 0), (0, 500, 0), (0, 0, 500)])

		# INS-04 is the ordinary return: the debt goes back to A6, the charges to the receivable (R2)
		self.operate("Deposit", [c1], bank_account=self.inr.bank_account)
		ret = self.operate(
			"Return",
			[],
			items=[{"cheque": c1, "charges": 10}],
			return_reason=self.reason(),
			recover_charges=1,
		)
		rje = ret.items[0].journal_entry
		self.assertEqual(self.gl(rje, plan.installments_account).debit, 700)
		self.assertEqual(self.gl(rje, DEBTORS).debit, 10)
		cheque = self.assert_invariant(c1)
		self.assertEqual((cheque.status, cheque.return_amount), (RETURNED, 700))
		self.assert_plan(plan, 300, 0, 1200, "Active", [(300, 0, 200), (0, 0, 500), (0, 0, 500)])
		self.assertEqual(self.a6_by_cheque(plan), {x1: 0, x2: 500, c1: 700})

		# R3: the bounced cheque's debt is paid first
		self.pay(plan, 400)
		self.assert_plan(plan, 700, 0, 800, "Active", [(500, 0, 0), (200, 0, 300), (0, 0, 500)])
		self.assertEqual(self.a6_by_cheque(plan), {x1: 0, x2: 500, c1: 300})
		self.assertEqual(self.assert_invariant(c1).status, PARTIALLY_SETTLED)
		# partly paid: it cannot be presented again (IN-11)
		self.assertFailsWith(
			frappe.ValidationError,
			"already paid|not possible",
			self.operate,
			"Redeposit",
			[c1],
			bank_account=self.inr.bank_account,
		)

		self.pay(plan, 800)
		self.assert_plan(plan, 1500, 0, 0, "Completed", [(500, 0, 0)] * 3)
		self.assertEqual(self.cheque(c1).status, SETTLED)
		self.assertEqual({self.cheque(x1).status, self.cheque(x2).status}, {SETTLED})
		# the recovered charges are still owed, outside the plan
		self.assertEqual(get_gl_balance(c1, DEBTORS).amount, 10)

	# ------------------------------------------------------------------
	# Scenario 3: installment cheque cycle, termination
	# ------------------------------------------------------------------
	def test_installment_cheque_cycle_and_termination(self):
		(x1,) = self.returned_cheques(900)
		plan = self.make_plan([x1], [300, 300, 300])

		(c1,) = self.cheques_of(self.plan_cheque(plan, 300))
		self.assert_plan(plan, 0, 300, 600, "Active", [(0, 300, 0), (0, 0, 300), (0, 0, 300)])
		self.operate("Deposit", [c1], bank_account=self.inr.bank_account)
		self.assert_plan(plan, 0, 300, 600, "Active")  # deposited is still pending
		self.operate("Collect", [c1])
		self.assert_plan(plan, 300, 0, 600, "Active", [(300, 0, 0), (0, 0, 300), (0, 0, 300)])

		(c2,) = self.cheques_of(self.plan_cheque(plan, 300))
		self.operate("Return", [c2], return_reason=self.reason())
		self.assert_plan(plan, 300, 0, 600, "Active", [(300, 0, 0), (0, 0, 300), (0, 0, 300)])
		self.operate("Redeposit", [c2], bank_account=self.inr.bank_account)
		self.assert_plan(plan, 300, 300, 300, "Active", [(300, 0, 0), (0, 300, 0), (0, 0, 300)])
		self.operate("Return", [c2], return_reason=self.reason())
		self.assert_plan(plan, 300, 0, 600, "Active")
		self.assertEqual(self.cheque(c2).returned_count, 2)

		(c3,) = self.cheques_of(self.plan_cheque(plan, 300))
		self.assert_plan(plan, 300, 300, 300, "Active")
		self.assertEqual(self.cheque(c2).status, SETTLED)  # its debt was paid by c3 (R3)
		# R6: nothing can close the plan while a cheque is pending
		self.assertFailsWith(frappe.ValidationError, "pending", self.close, plan, "Write Off")
		self.operate("Cash Collect", [c3], paid_to=CASH)
		self.assert_plan(plan, 600, 0, 300, "Active")

		closure = self.close(plan, "Terminate")
		r = self.assert_plan(plan, 600, 0, 0, "Terminated", closed=300)
		cheque = self.assert_invariant(x1)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (RETURNED, 300))
		self.assertEqual(cheque.return_journal_entry, closure.items[0].journal_entry)
		self.assertEqual(get_return_outstanding(cheque), 300)  # back on the customer receivable
		self.assertEqual([i.status for i in plan.installments], ["Paid", "Paid", "Transferred"])
		self.assertFalse(r.debts and any(d.amount for d in r.debts))

		# a closed plan cannot be changed underneath: cancel the closure first
		collect = frappe.get_doc("Cheque Operation", self.cheque(c3).history[-1].reference_name)
		self.assertFailsWith(InstallmentPlanError, "Cancel the closure", collect.cancel)
		closure.cancel()
		self.assert_plan(plan, 600, 0, 300, "Active")
		self.assertEqual(self.cheque(x1).status, UNDER_INSTALLMENT)

	def test_write_off_closure(self):
		x1, x2 = self.returned_cheques(400, 600)
		plan = self.make_plan([x1, x2], [500, 500])
		self.pay(plan, 450)  # x1 fully paid, x2 50
		manager = self.make_user("cheque.manager@example.com", "Cheque Manager")
		frappe.set_user(manager)
		try:
			doc = self.close(plan, "Write Off", submit=False)
			self.assertFails(ChequeOperationNotPermitted, doc.submit)
		finally:
			frappe.set_user("Administrator")

		closure = self.close(plan, "Write Off")
		self.assert_plan(plan, 450, 0, 0, "Written Off", closed=550)
		self.assertEqual(self.cheque(x1).status, SETTLED)  # its share was fully paid
		self.assertEqual(self.cheque(x2).status, WRITTEN_OFF)
		self.assertEqual(self.gl(closure.items[0].journal_entry, self.fx.pl.write_off_account).debit, 550)
		closure.cancel()
		self.assert_plan(plan, 450, 0, 550, "Active")
		self.assertEqual({self.cheque(x1).status, self.cheque(x2).status}, {UNDER_INSTALLMENT})

	# ------------------------------------------------------------------
	# endorsement of installment cheques (I3)
	# ------------------------------------------------------------------
	def test_endorsed_installment_cheques(self):
		(x1,) = self.returned_cheques(600)
		plan = self.make_plan([x1], [300, 300])
		c1, c2 = (self.cheques_of(self.plan_cheque(plan, 300))[0] for _i in range(2))
		self.operate("Endorse With Recourse", [c1], endorsee="_Test Supplier")
		self.assertEqual(self.cheque(c1).status, ENDORSED_WR)
		self.assert_plan(plan, 0, 600, 0, "Active")  # still pending until it clears
		self.operate("Confirm Endorsement", [c1])
		self.assert_plan(plan, 300, 300, 0, "Active")

		wor = self.operate(
			"Endorse Without Recourse",
			[c2],
			endorsee="_Test Supplier",
			endorsement_proof="/files/x.pdf",
			no_recourse_agreement=1,
			no_continuing_involvement=1,
			derecognition_assessment="No guarantee",
		)
		self.assertEqual(get_derecognition_operation(c2), wor.name)
		self.assert_plan(plan, 600, 0, 0, "Completed")  # derecognised = realised

		# the link is the assessment, not the choice of "Without Recourse": a
		# derecognition that is not supported (data from outside the form) is pending
		wor.db_set("derecognition_assessment", "")
		self.assertIsNone(get_derecognition_operation(c2))
		refresh_plan(plan.name)
		self.assert_plan(plan, 300, 300, 0, "Active")
		self.assertFailsWith(frappe.ValidationError, "pending", self.close, plan)
		wor.db_set("derecognition_assessment", "No guarantee")
		refresh_plan(plan.name)
		self.assert_plan(plan, 600, 0, 0, "Completed")

	# ------------------------------------------------------------------
	# payments from outside the module, cancellation, validation
	# ------------------------------------------------------------------
	def test_external_payment_counts(self):
		(x1,) = self.returned_cheques(800)
		plan = self.make_plan([x1], [400, 400])
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Customer",
				"party": CUSTOMER,
				"paid_from": plan.installments_account,
				"paid_to": CASH,
				"paid_amount": 250,
				"received_amount": 250,
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "EXT",
				"reference_date": today(),
				"references": [
					{
						"reference_doctype": "Journal Entry",
						"reference_name": plan.journal_entry,
						"allocated_amount": 250,
					}
				],
			}
		).insert()
		payment.submit()
		sync_pending_cheques()  # what the commit hook does
		self.assert_plan(plan, 250, 0, 550, "Active", [(250, 0, 150), (0, 0, 400)])
		# the module's own payments come after it in R3 order
		self.pay(plan, 550)
		self.assert_plan(plan, 800, 0, 0, "Completed")

	def test_plan_cancellation(self):
		(x1,) = self.returned_cheques(500)
		plan = self.make_plan([x1], [500])
		plan.cancel()
		cheque = self.assert_invariant(x1)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (RETURNED, 500))
		self.assertFalse(cheque.installment_plan)

		plan = self.make_plan([x1], [250, 250])
		self.pay(plan, 100)
		self.assertFailsWith(frappe.ValidationError, "cannot be cancelled", plan.cancel)

	def test_plan_validation(self):
		(x1,) = self.returned_cheques(500)
		# no interest, no fees: the installments must equal the outstanding
		self.assertFailsWith(frappe.ValidationError, "must be equal", self.make_plan, [x1], [300, 250])
		# one receivable account, so one currency, per plan
		other = make_account(TEST_COMPANY, "_Test Cheque Receivable 2", "Accounts Receivable", "Receivable")
		(x2,) = self.returned_cheques(100, party_account=other)
		self.assertFailsWith(frappe.ValidationError, "one currency per plan", self.make_plan, [x1, x2], [600])
		plan = self.make_plan([x1], [500])
		self.assertFailsWith(
			frappe.ValidationError, "One currency per plan", self.plan_cheque, plan, 5, currency=USD, rate=80
		)
		self.assertFailsWith(
			frappe.ValidationError, "One currency per plan", self.pay, plan, 5, paid_to=self.usd.cash
		)
		# a cheque already under installment cannot enter another plan
		self.assertFailsWith(frappe.ValidationError, "Only returned cheques", self.make_plan, [x1], [500])

	def test_plan_cheque_entry_lifo(self):
		(x1,) = self.returned_cheques(600)
		plan = self.make_plan([x1], [300, 300])
		entry = self.plan_cheque(plan, 300)
		self.pay(plan, 100)
		self.assertFailsWith(InstallmentPlanError, "after it", entry.cancel)


class TestReplacementAssetWriteOff(InstallmentTestCase):
	# ------------------------------------------------------------------
	# IN-07a / IN-07b
	# ------------------------------------------------------------------
	def replace(self, old, amounts, **kwargs):
		entry = frappe.get_doc(
			{
				"doctype": "Cheque Entry",
				"entry_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Customer",
				"party": kwargs.pop("party", CUSTOMER),
				"currency": "INR",
				"items": [
					{
						"cheque_no": frappe.generate_hash(length=10),
						"bank": "_Test Cheque Bank",
						"due_date": add_days(today(), 20),
						"amount": amount,
						"replaces": old,
					}
					for amount in amounts
				],
				**kwargs,
			}
		).insert()
		entry.submit()
		return entry

	def test_replace_cheque_in_safe(self):
		(old,) = self.cheques_of(self.receive(amounts=(1000,)))
		entry = self.replace(old, (600, 300))
		je = entry.journal_entry
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).credit, 1000)
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).debit, 900)
		self.assertEqual(self.gl(je, DEBTORS).debit, 100)  # the customer owes the difference again
		self.assertEqual(self.assert_invariant(old).status, "Replaced")
		for name in self.cheques_of(entry):
			self.assertEqual(self.assert_invariant(name, self.inr.cheques_in_safe_account).replaces, old)
		entry.cancel()
		self.assert_invariant(old, self.inr.cheques_in_safe_account)

	def test_replace_returned_cheque_fully_and_partly(self):
		(old,) = self.returned_cheques(1000)
		partial = self.replace(old, (400,))
		cheque = self.assert_invariant(old)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (PARTIALLY_SETTLED, 600))
		self.replace(old, (600,))
		cheque = self.assert_invariant(old)
		self.assertEqual((cheque.status, cheque.outstanding_amount), ("Replaced", 0))
		self.assertFailsWith(ChequeOperationNotLatest, "later operation", partial.cancel)

	def test_replace_installment_cheque_keeps_the_plan(self):
		(x1,) = self.returned_cheques(500)
		plan = self.make_plan([x1], [500])
		(c1,) = self.cheques_of(self.plan_cheque(plan, 500))
		self.assertFailsWith(
			frappe.ValidationError, "exactly", self.replace, c1, (400,), installment_plan=plan.name
		)
		entry = self.replace(c1, (500,), installment_plan=plan.name)
		(new,) = self.cheques_of(entry)
		cheque = self.cheque(new)
		self.assertEqual(
			(cheque.installment_plan, cheque.is_installment_cheque, cheque.status), (plan.name, 1, IN_SAFE)
		)
		self.assert_plan(plan, 0, 500, 0, "Active")
		self.operate("Cash Collect", [new], paid_to=CASH)
		self.assert_plan(plan, 500, 0, 0, "Completed")

	# ------------------------------------------------------------------
	# IN-08 / IN-09
	# ------------------------------------------------------------------
	def test_settle_by_asset(self):
		(name,) = self.returned_cheques(1000)
		op = self.operate(
			"Settle by Asset",
			[],
			items=[{"cheque": name, "asset_value": 800}],
			asset_description="Used car",
			valuation_document="/files/valuation.pdf",
		)
		je = op.items[0].journal_entry
		self.assertEqual(self.gl(je, self.inr.settlement_assets_account).debit, 800)
		self.assertEqual(self.gl(je, DEBTORS).credit, 1000)
		self.assertEqual(self.gl(je, self.fx.pl.write_off_account).debit, 200)  # settlement loss
		self.assertEqual(self.assert_invariant(name).status, "Settled by Asset")
		op.cancel()
		self.assertEqual(self.assert_invariant(name).status, RETURNED)

		op = self.operate(
			"Settle by Asset",
			[],
			items=[{"cheque": name, "asset_value": 1100}],
			asset_description="Land",
			valuation_document="/files/valuation.pdf",
		)
		self.assertEqual(self.gl(op.items[0].journal_entry, self.fx.pl.settlement_gain_account).credit, 100)

	def test_write_off(self):
		(name,) = self.returned_cheques(300)
		op = self.operate("Write Off", [name], write_off_reason="Customer bankrupt")
		je = op.items[0].journal_entry
		self.assertEqual(self.gl(je, self.fx.pl.write_off_account).debit, 300)
		self.assertEqual(self.gl(je, DEBTORS).credit, 300)
		self.assertEqual(self.assert_invariant(name).status, WRITTEN_OFF)

		# a bounced installment cheque is written off with its plan only
		(x1,) = self.returned_cheques(200)
		plan = self.make_plan([x1], [200])
		(c1,) = self.cheques_of(self.plan_cheque(plan, 200))
		self.operate("Return", [c1], return_reason=self.reason())
		self.assertFailsWith(
			frappe.ValidationError, "plan closure", self.operate, "Write Off", [c1], write_off_reason="x"
		)

		# Accounts Manager only
		(other,) = self.returned_cheques(50)
		manager = self.make_user("cheque.manager@example.com", "Cheque Manager")
		frappe.set_user(manager)
		try:
			doc = self.operate("Write Off", [other], submit=False, write_off_reason="x")
			self.assertFails(ChequeOperationNotPermitted, doc.submit)
		finally:
			frappe.set_user("Administrator")

	def test_usd_plan(self):
		"""One USD plan: the debt moves at its book value, money in USD at the day's rate."""
		(x1,) = self.returned_cheques(1000, party=CUSTOMER_USD, currency=USD, rate=80)
		plan = self.make_plan([x1], [500, 500], customer=CUSTOMER_USD)
		self.assertEqual(plan.currency, USD)
		self.assertEqual(self.gl(plan.journal_entry, plan.installments_account).debit, 80000)
		pay = self.pay(plan, 500, paid_to=self.usd.cash, exchange_rate=82)
		self.assertEqual(self.gl(pay.journal_entry, plan.installments_account).credit, 40000)
		self.assertEqual(self.gl(pay.journal_entry, "Exchange Gain/Loss - _TC").credit, 1000)
		self.assert_plan(plan, 500, 0, 500, "Active")
		self.assertEqual(get_gl_balance(x1, plan.installments_account).base_amount, 40000)


def get_return_outstanding(cheque):
	return get_return_debt(
		cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
	).outstanding
