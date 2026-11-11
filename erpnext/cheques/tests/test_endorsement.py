# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 3 acceptance tests: endorsement EN-01 .. EN-13.

With recourse the cheque stays recognised (A7) next to an associated liability
(L2) until it clears; without recourse it is derecognised. After every step the
control invariant is checked: A7 / L2 carry the cheque exactly as its status
says, in both currencies, and nothing else holds it.
"""

import frappe
from frappe.utils import flt, today

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.cheques.constants import (
	ENDORSED_DISHONOURED,
	ENDORSED_RETURNED,
	ENDORSED_WOR,
	ENDORSED_WR,
	ENDORSEMENT_CLEARED,
	IN_SAFE,
	RETURNED,
	SETTLED,
	WITH_RECOURSE,
	WITHOUT_RECOURSE,
)
from erpnext.cheques.engine.ledger import get_gl_balance, get_gl_balances, get_return_debt
from erpnext.cheques.engine.lifecycle import ChequeOperationNotLatest
from erpnext.cheques.engine.state_machine import ChequeOperationNotPermitted
from erpnext.cheques.report.endorsed_cheques_company_liability.endorsed_cheques_company_liability import (
	execute as liability_report,
)
from erpnext.cheques.report.endorsement_register.endorsement_register import execute as endorsement_register
from erpnext.cheques.tests.test_incoming import CASH, CUSTOMER_USD, FX_ACCOUNT, IncomingChequeTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY, USD

SUPPLIER = "_Test Supplier"
SUPPLIER_USD = "_Test Supplier USD"
CREDITORS = "Creditors - _TC"
CREDITORS_USD = "_Test Payable USD - _TC"
DEBTORS_USD = "_Test Receivable USD - _TC"
PROOF = "/files/endorsed-without-recourse.pdf"
ASSESSMENT = "No guarantee or repurchase terms; the supplier bears the drawer's credit risk."


class TestEndorsement(IncomingChequeTestCase):
	# ------------------------------------------------------------------
	# helpers
	# ------------------------------------------------------------------
	def endorse(self, names, recourse=True, endorsee=SUPPLIER, items=None, **kwargs):
		operation = "Endorse With Recourse" if recourse else "Endorse Without Recourse"
		if not recourse:
			kwargs.setdefault("endorsement_proof", PROOF)
			kwargs.setdefault("no_recourse_agreement", 1)
			kwargs.setdefault("no_continuing_involvement", 1)
			kwargs.setdefault("derecognition_assessment", ASSESSMENT)
		return self.operate(operation, names, items=items, endorsee=endorsee, **kwargs)

	def rescind(self, name, basis="Rescission Agreement", items=None, **kwargs):
		values = {
			"rescission_basis": basis,
			"rescission_document": "/files/rescission.pdf",
			"cheque_recovered": 1,
			**kwargs,
		}
		return self.operate("Endorsement Rescission", [name], items=items, **values)

	def make_user(self, email, *roles):
		if not frappe.db.exists("User", email):
			frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Test", "send_welcome_email": 0}
			).insert()
		frappe.get_doc("User", email).add_roles(*roles, "Accounts User")
		return email

	def a7(self, currency="INR"):
		return self.fx[currency].endorsed_with_recourse_account

	def l2(self, currency="INR"):
		return self.fx[currency].endorsed_liability_account

	def write_off(self):
		return self.fx.pl.write_off_account

	def owed_to_endorsee(self, name):
		cheque = self.cheque(name)
		return get_return_debt(
			cheque.endorsee_debt_journal_entry, "Supplier", cheque.endorsee, cheque.endorsee_account
		).outstanding

	# ------------------------------------------------------------------
	# EN-01 / EN-02
	# ------------------------------------------------------------------
	def test_with_recourse_endorse_and_confirm(self):
		invoice = make_purchase_invoice(supplier=SUPPLIER, rate=600, qty=1)
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		op = self.endorse(
			[name],
			references=[
				{
					"reference_doctype": "Purchase Invoice",
					"reference_name": invoice.name,
					"allocated_amount": 600,
				}
			],
		)
		je = op.journal_entry
		self.assert_engine_journal(je, op)
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).credit, 1000)
		self.assertEqual(self.gl(je, self.a7()).debit, 1000)  # still recognised
		self.assertEqual(self.gl(je, self.l2()).credit, 1000)  # associated liability
		self.assertEqual(self.gl(je, CREDITORS).debit, 1000)  # 600 invoice + 400 advance
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount"), 0)
		self.assertEqual(self.gl(je, FX_ACCOUNT).debit + self.gl(je, FX_ACCOUNT).credit, 0)

		cheque = self.assert_invariant(name, self.a7())
		self.assertEqual(
			(cheque.status, cheque.endorsement_type, cheque.endorsee, cheque.location),
			(ENDORSED_WR, WITH_RECOURSE, SUPPLIER, "Endorsee"),
		)
		self.assertEqual(cheque.endorsement_journal_entry, je)

		confirm = self.operate("Confirm Endorsement", [name])
		cje = confirm.items[0].journal_entry
		self.assertEqual((self.gl(cje, self.l2()).debit, self.gl(cje, self.a7()).credit), (1000, 1000))
		cheque = self.assert_invariant(name)
		self.assertEqual(
			(cheque.status, cheque.endorsement_confirmation_date),
			(ENDORSEMENT_CLEARED, frappe.utils.getdate(today())),
		)
		self.assertEqual(
			[h.operation for h in cheque.history], ["Receive", "Endorse With Recourse", "Confirm Endorsement"]
		)

	# ------------------------------------------------------------------
	# EN-01 -> EN-03 -> settlement -> EN-04 in USD, then LIFO back to the safe
	# ------------------------------------------------------------------
	def test_with_recourse_return_cycle_usd(self):
		(name,) = self.cheques_of(self.receive(amounts=(1000,), party=CUSTOMER_USD, currency=USD, rate=80))

		endorse = self.endorse([name], endorsee=SUPPLIER_USD, exchange_rate=81)
		cheque = self.assert_invariant(name, self.a7(USD))
		a7, l2 = get_gl_balance(name, self.a7(USD)), get_gl_balance(name, self.l2(USD))
		self.assertEqual((a7.amount, a7.base_amount), (1000, 80000))  # book value moved from A1
		self.assertEqual((l2.amount, l2.base_amount), (-1000, -81000))  # what the supplier was paid
		ap = self.gl(endorse.journal_entry, CREDITORS_USD)
		self.assertEqual((ap.debit_in_account_currency, ap.debit), (1000, 81000))

		# EN-03: the supplier brings the cheque back; it is owed 1000 USD again
		ret = self.operate("Endorsement Return", [name], return_reason=self.reason(), exchange_rate=82)
		je = ret.items[0].journal_entry
		self.assertEqual(self.gl(je, self.l2(USD)).debit, 81000)
		self.assertEqual(self.gl(je, CREDITORS_USD).credit, 82000)
		self.assertEqual(self.gl(je, FX_ACCOUNT).debit, 1000)
		cheque = self.assert_invariant(name, self.a7(USD))
		self.assertEqual((cheque.status, cheque.location), (ENDORSED_RETURNED, "Safe"))
		self.assertEqual(self.owed_to_endorsee(name), 1000)

		# EN-04 needs the supplier paid first
		self.assertFailsWith(
			frappe.ValidationError,
			"must be paid first",
			self.operate,
			"Transfer to Customer",
			[name],
			return_reason=self.reason(),
		)
		pay = self.operate(
			"Endorsee Settlement",
			[],
			items=[{"cheque": name, "allocated_amount": 1000}],
			paid_to=self.usd.cash,
			exchange_rate=83,
		)
		pje = pay.items[0].journal_entry
		self.assertEqual(self.gl(pje, CREDITORS_USD).debit, 82000)
		self.assertEqual(self.gl(pje, self.usd.cash).credit, 83000)
		self.assertEqual(self.owed_to_endorsee(name), 0)
		self.assertEqual(self.cheque(name).status, ENDORSED_RETURNED)

		# EN-04: the original customer owes the cheque; A7 leaves at its book value
		transfer = self.operate("Transfer to Customer", [name], return_reason=self.reason(), exchange_rate=84)
		tje = transfer.items[0].journal_entry
		ar = self.gl(tje, DEBTORS_USD)
		self.assertEqual((ar.debit_in_account_currency, ar.debit), (1000, 84000))
		self.assertEqual(self.gl(tje, self.a7(USD)).credit, 80000)
		self.assertEqual(self.gl(tje, FX_ACCOUNT).credit, 4000)
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.return_amount, cheque.party), (RETURNED, 1000, CUSTOMER_USD))
		self.assertEqual(cheque.return_journal_entry, tje)

		# it is now an ordinary returned cheque
		settle = self.operate(
			"Settle",
			[],
			items=[{"cheque": name, "allocated_amount": 1000}],
			paid_to=self.usd.cash,
			exchange_rate=84,
		)
		self.assertEqual(self.assert_invariant(name).status, SETTLED)

		# LIFO all the way back to the safe
		self.assertFails(ChequeOperationNotLatest, endorse.cancel)
		for doc in (settle, transfer, pay, ret, endorse):
			doc.reload()
			doc.cancel()
		cheque = self.assert_invariant(name, self.usd.cheques_in_safe_account)
		self.assertEqual(cheque.status, IN_SAFE)
		self.assertFalse(cheque.endorsee or cheque.endorsement_type or cheque.endorsee_debt_journal_entry)
		a1 = get_gl_balance(name, self.usd.cheques_in_safe_account)
		self.assertEqual((a1.amount, a1.base_amount), (1000, 80000))
		self.assertEqual(
			{k for k in get_gl_balances(name) if k in self.clearing_accounts},
			{self.usd.cheques_in_safe_account},
		)

	def test_endorsee_paid_by_issued_cheque_or_payment(self):
		first, second = self.cheques_of(self.receive(amounts=(300, 200)))
		self.endorse([first, second])
		self.operate("Endorsement Return", [first], return_reason=self.reason())
		second_return = self.operate("Endorsement Return", [second], return_reason=self.reason())

		# an issued cheque allocated to the endorsement-return debt
		debt_je = self.cheque(first).endorsee_debt_journal_entry
		issue = frappe.get_doc(
			{
				"doctype": "Cheque Entry",
				"entry_type": "Issue",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Supplier",
				"party": SUPPLIER,
				"company_bank_account": self.inr.bank_account,
				"items": [{"cheque_no": frappe.generate_hash(length=8), "due_date": today(), "amount": 300}],
				"references": [
					{"reference_doctype": "Journal Entry", "reference_name": debt_je, "allocated_amount": 300}
				],
			}
		).insert()
		issue.submit()
		self.assertEqual(self.owed_to_endorsee(first), 0)
		self.operate("Transfer to Customer", [first], return_reason=self.reason())
		self.assertEqual(self.assert_invariant(first).status, RETURNED)

		# a plain Payment Entry works as well; it also blocks undoing EN-03
		second_debt = self.cheque(second).endorsee_debt_journal_entry
		payment = self.pay_supplier(second_debt, 200)
		self.assertEqual(self.owed_to_endorsee(second), 0)
		# EN-03 is the latest operation of the cheque, so only the matched payment blocks it
		self.assertFailsWith(frappe.ValidationError, "payments are matched", second_return.cancel)
		payment.cancel()
		self.assertEqual(self.owed_to_endorsee(second), 200)
		second_return.reload()
		second_return.cancel()
		self.assertEqual(self.assert_invariant(second, self.a7()).status, ENDORSED_WR)

	# ------------------------------------------------------------------
	# EN-11 / EN-12 / EN-13
	# ------------------------------------------------------------------
	def test_without_recourse_with_discount(self):
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		# proof of "without recourse" is mandatory
		self.assertFailsWith(
			frappe.ValidationError,
			"copy of the cheque",
			self.endorse,
			[name],
			recourse=False,
			endorsement_proof=None,
		)

		op = self.endorse([name], recourse=False, items=[{"cheque": name, "accepted_amount": 950}])
		je = op.journal_entry
		self.assertEqual(self.gl(je, CREDITORS).debit, 950)
		self.assertEqual(self.gl(je, self.write_off()).debit, 50)
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).credit, 1000)
		self.assertEqual(self.gl(je, self.a7()).debit + self.gl(je, self.l2()).credit, 0)  # derecognised
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.endorsement_type), (ENDORSED_WOR, WITHOUT_RECOURSE))
		self.assertEqual(cheque.endorsement_accepted_amount, 950)

		confirm = self.operate("Confirm Endorsement", [name])
		self.assertFalse(confirm.items[0].journal_entry)  # EN-12: information only
		self.assertEqual(self.assert_invariant(name).status, ENDORSEMENT_CLEARED)

	def test_dishonoured_then_rescinded_for_breach(self):
		"""Dishonoured with the endorsee: no liability, no entry. A documented rescission
		then gives the company a claim on the customer, never a cheque asset again."""
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		self.endorse([name], recourse=False, items=[{"cheque": name, "accepted_amount": 950}])

		dishonour = self.operate("Dishonoured at Endorsee", [name], return_reason=self.reason())
		self.assertFalse(dishonour.items[0].journal_entry)
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, ENDORSED_DISHONOURED)
		self.assertEqual(get_gl_balance(name, CREDITORS).amount, 950)  # nothing owed to the supplier again
		self.assertFailsWith(
			frappe.ValidationError, "not possible", self.operate, "Confirm Endorsement", [name]
		)

		rescission = self.rescind(name, basis="Warranty Breach")
		je = rescission.items[0].journal_entry
		self.assertEqual(self.gl(je, "Debtors - _TC").debit, 1000)
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).debit, 0)  # not an asset again
		self.assertEqual(self.gl(je, CREDITORS).credit, 950)
		self.assertEqual(self.gl(je, self.write_off()).credit, 50)
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.return_amount), (RETURNED, 1000))
		self.assertEqual(self.owed_to_endorsee(name), 950)
		self.assertEqual(get_gl_balance(name, self.write_off()).base_amount, 0)

		rescission.cancel()
		self.assertEqual(self.assert_invariant(name).status, ENDORSED_DISHONOURED)
		self.assertEqual(get_gl_balance(name, self.write_off()).base_amount, 50)

	def test_rescission_agreement_before_dishonour(self):
		"""Rescinded by agreement while still good: a valid cheque back in the safe.
		The endorsee refunds less than it accepted, the difference is a gain."""
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		self.endorse([name], recourse=False, items=[{"cheque": name, "accepted_amount": 950}])
		rescission = self.rescind(name, items=[{"cheque": name, "refund_amount": 900}])
		je = rescission.items[0].journal_entry
		self.assertEqual(self.gl(je, self.inr.cheques_in_safe_account).debit, 1000)
		self.assertEqual(self.gl(je, CREDITORS).credit, 900)
		self.assertEqual(self.gl(je, self.write_off()).credit, 50)
		self.assertEqual(self.gl(je, self.fx.pl.settlement_gain_account).credit, 50)
		cheque = self.assert_invariant(name, self.inr.cheques_in_safe_account)
		self.assertEqual((cheque.status, cheque.location), (IN_SAFE, "Safe"))
		self.assertEqual(self.owed_to_endorsee(name), 900)
		# it is an ordinary cheque in the safe again
		self.operate("Deposit", [name], bank_account=self.inr.bank_account)
		self.assert_invariant(name, self.inr.under_collection_account)

	def test_rescission_requirements(self):
		(name,) = self.cheques_of(self.receive(amounts=(100,)))
		self.endorse([name], recourse=False)
		for missing, pattern in (
			({"rescission_basis": None}, "basis"),
			({"rescission_document": None}, "Attach"),
			({"cheque_recovered": 0}, "back with the company"),
		):
			self.assertFailsWith(frappe.ValidationError, pattern, self.rescind, name, **missing)
		# Accounts Manager only
		user = self.make_user("cheque.manager@example.com", "Cheque Manager")
		frappe.set_user(user)
		try:
			doc = self.rescind(name, submit=False)
			self.assertFails(ChequeOperationNotPermitted, doc.submit)
		finally:
			frappe.set_user("Administrator")

	def test_without_recourse_needs_a_derecognition_assessment(self):
		(name,) = self.cheques_of(self.receive(amounts=(100,)))
		for missing, pattern in (
			({"no_recourse_agreement": 0}, "no guarantee"),
			({"no_continuing_involvement": 0}, "continuing involvement"),
			({"derecognition_assessment": " "}, "assessment"),
			({"endorsement_proof": None}, "copy of the cheque"),
		):
			self.assertFailsWith(
				frappe.ValidationError, pattern, self.endorse, [name], recourse=False, **missing
			)
		op = self.endorse([name], recourse=False)
		history = self.cheque(name).history[-1]
		self.assertIn("Derecognition assessment", history.remarks)
		self.assertEqual(history.user, "Administrator")
		self.assertEqual(op.derecognition_assessment, ASSESSMENT)

	def test_roles_and_rejections(self):
		first, second = self.cheques_of(self.receive(amounts=(100, 100)))
		self.operate("Deposit", [second], bank_account=self.inr.bank_account)
		# only cheques in the safe can be endorsed
		self.assertFailsWith(frappe.ValidationError, "not possible", self.endorse, [second])

		# derecognition is an Accounts Manager decision: a Cheque Manager may only
		# endorse with recourse
		manager = self.make_user("cheque.manager@example.com", "Cheque Manager")
		frappe.set_user(manager)
		try:
			doc = self.endorse([first], recourse=False, submit=False)
			self.assertFails(ChequeOperationNotPermitted, doc.submit)
			self.endorse([first])
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(self.cheque(first).status, ENDORSED_WR)

	def test_reports(self):
		first, second = self.cheques_of(
			self.receive(amounts=(400, 250), due_date=frappe.utils.add_days(today(), -30))
		)
		self.endorse([first, second])
		self.operate("Confirm Endorsement", [second])

		_columns, rows = liability_report({"company": TEST_COMPANY})
		names = {r.name: r for r in rows}
		self.assertIn(first, names)
		self.assertNotIn(second, names)  # confirmed: no longer a liability
		self.assertEqual(names[first].liability, 400)
		self.assertTrue(names[first].overdue)  # 30 days past due > 7 days confirmation period
		total = sum(flt(r.base_liability) for r in rows)
		l2 = frappe.db.sql(
			"select sum(credit - debit) from `tabGL Entry` where account=%s and is_cancelled=0 and cheque is not null",
			self.l2(),
		)[0][0]
		self.assertEqual(flt(total, 2), flt(l2, 2))

		_columns, rows = endorsement_register({"company": TEST_COMPANY, "endorsee": SUPPLIER})
		register = {r.name: r for r in rows}
		self.assertEqual(register[first].status, ENDORSED_WR)
		self.assertEqual(register[second].status, ENDORSEMENT_CLEARED)

	# ------------------------------------------------------------------
	def pay_supplier(self, journal_entry, amount):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Pay",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Supplier",
				"party": SUPPLIER,
				"paid_from": CASH,
				"paid_to": CREDITORS,
				"paid_amount": amount,
				"received_amount": amount,
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "PE-EN",
				"reference_date": today(),
				"references": [
					{
						"reference_doctype": "Journal Entry",
						"reference_name": journal_entry,
						"allocated_amount": amount,
					}
				],
			}
		)
		payment.insert()
		payment.submit()
		return payment
