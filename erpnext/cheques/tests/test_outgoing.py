# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 2 acceptance tests: outgoing cheques (OUT-01 .. OUT-06) and cheque printing.

Like Phase 1, every step checks the control invariant: an issued cheque carries
exactly its face amount as a credit on Issued Cheques (L1) of its bank, and any
other status leaves nothing on the clearing accounts; a returned cheque's
outstanding equals its Payment Ledger balance.
"""

import frappe
from frappe.utils import add_days, flt, today

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.cheques.constants import (
	CANCELLED,
	CHEQUE_DIMENSION_FIELD,
	CLEARED,
	ISSUED,
	PARTIALLY_SETTLED,
	REPLACED,
	RETURNED,
	SETTLED,
)
from erpnext.cheques.engine.ledger import get_gl_balances, get_return_debt
from erpnext.cheques.engine.lifecycle import ChequeOperationNotLatest
from erpnext.cheques.engine.outstanding import sync_all_returned_cheques, sync_pending_cheques
from erpnext.cheques.engine.state_machine import InvalidChequeTransition
from erpnext.cheques.print_format import get_print_format_name
from erpnext.cheques.tests.test_incoming import CASH, FX_ACCOUNT, IncomingChequeTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY

SUPPLIER = "_Test Supplier"  # payable in INR
SUPPLIER_USD = "_Test Supplier USD"  # payable in USD
CREDITORS = "Creditors - _TC"
CREDITORS_USD = "_Test Payable USD - _TC"
OUTGOING = "Outgoing"


class TestOutgoingCheques(IncomingChequeTestCase):
	# ------------------------------------------------------------------
	# helpers
	# ------------------------------------------------------------------
	def issue(self, amounts=(1000,), party=SUPPLIER, bank_account=None, rate=1, references=None, **kwargs):
		entry = frappe.get_doc(
			{
				"doctype": "Cheque Entry",
				"entry_type": "Issue",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": "Supplier",
				"party": party,
				"company_bank_account": bank_account or self.inr.bank_account,
				"exchange_rate": rate,
				"items": kwargs.pop("items", None)
				or [
					{
						"cheque_no": frappe.generate_hash(length=10),
						"due_date": kwargs.get("due_date", today()),
						"amount": amount,
					}
					for amount in amounts
				],
				"references": references or [],
			}
		)
		entry.insert()
		if kwargs.get("submit", True):
			entry.submit()
		return entry

	def replace(self, old, amounts, **kwargs):
		return self.issue(
			items=[
				{
					"cheque_no": frappe.generate_hash(length=10),
					"due_date": add_days(today(), 30),
					"amount": amount,
					"replaces": old,
				}
				for amount in amounts
			],
			**kwargs,
		)

	def out(self, operation, cheques, **kwargs):
		return self.operate(operation, cheques, direction=OUTGOING, **kwargs)

	def l1(self, bank="inr"):
		return self.fx[{"inr": "INR", "usd": "USD"}[bank]].notes_payable_account

	# ------------------------------------------------------------------
	# OUT-01 / OUT-02
	# ------------------------------------------------------------------
	def test_issue_allocate_and_clear(self):
		invoice = make_purchase_invoice(supplier=SUPPLIER, rate=1000, qty=1)
		entry = self.issue(
			amounts=(600, 700),
			references=[
				{
					"reference_doctype": "Purchase Invoice",
					"reference_name": invoice.name,
					"allocated_amount": 1000,
				}
			],
		)
		first, second = self.cheques_of(entry)
		self.assert_engine_journal(entry.journal_entry, entry)
		self.assertEqual(entry.currency, "INR")
		self.assertEqual(entry.unallocated_amount, 300)

		ap = self.gl(entry.journal_entry, CREDITORS)
		self.assertEqual(ap.debit, 1300)
		self.assertEqual(self.gl(entry.journal_entry, self.l1()).credit, 1300)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount"), 0)
		advance = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": entry.journal_entry, "is_advance": "Yes"},
			fields=["debit_in_account_currency", CHEQUE_DIMENSION_FIELD],
		)
		self.assertEqual(
			[(a.debit_in_account_currency, a.get(CHEQUE_DIMENSION_FIELD)) for a in advance], [(300, second)]
		)

		for name in (first, second):
			cheque = self.assert_invariant(name, self.l1())
			self.assertEqual((cheque.status, cheque.direction), (ISSUED, OUTGOING))
			self.assertEqual(cheque.company_bank_account, self.inr.bank_account)
			self.assertTrue(cheque.amount_in_words)

		clear = self.out("Clear", [], items=[{"cheque": first, "charges": 3}])
		je = clear.items[0].journal_entry
		self.assert_engine_journal(je, clear)
		self.assertEqual(self.gl(je, self.inr.bank_gl).credit, 603)
		self.assertEqual(self.gl(je, self.l1()).debit, 600)
		self.assertEqual(self.gl(je, self.fx.pl.bank_charges_account).debit, 3)
		self.assertTrue(frappe.db.get_value("Journal Entry", je, "clearance_date"))
		cheque = self.assert_invariant(first)
		self.assertEqual(cheque.status, CLEARED)
		self.assertEqual([h.operation for h in cheque.history], ["Issue", "Clear"])

	def test_usd_cheque_cleared_at_another_rate(self):
		entry = self.issue(amounts=(1000,), party=SUPPLIER_USD, bank_account=self.usd.bank_account, rate=80)
		(name,) = self.cheques_of(entry)
		self.assertEqual(entry.currency, "USD")
		l1 = get_gl_balances(name)[self.l1("usd")]
		self.assertEqual((l1.amount, l1.base_amount), (-1000, -80000))
		ap = self.gl(entry.journal_entry, CREDITORS_USD)
		self.assertEqual((ap.debit_in_account_currency, ap.debit), (1000, 80000))

		clear = self.out("Clear", [name], exchange_rate=82)
		je = clear.items[0].journal_entry
		self.assertEqual(self.gl(je, self.usd.bank_gl).credit, 82000)
		self.assertEqual(self.gl(je, FX_ACCOUNT).debit, 2000)  # realised loss: we paid more INR
		self.assert_invariant(name)
		self.assertNotIn(self.l1("usd"), get_gl_balances(name))

	# ------------------------------------------------------------------
	# OUT-03 / OUT-05 with an external payment
	# ------------------------------------------------------------------
	def test_return_and_settle(self):
		entry = self.issue(amounts=(500,))
		(name,) = self.cheques_of(entry)
		ret = self.out("Return", [], items=[{"cheque": name, "charges": 10}], return_reason=self.reason())
		je = ret.items[0].journal_entry
		self.assert_engine_journal(je, ret)
		self.assertEqual(self.gl(je, self.l1()).debit, 500)
		self.assertEqual(self.gl(je, CREDITORS).credit, 500)
		self.assertEqual(self.gl(je, self.fx.pl.bank_charges_account).debit, 10)
		self.assertEqual(self.gl(je, self.inr.bank_gl).credit, 10)

		cheque = self.assert_invariant(name)
		self.assertEqual(
			(cheque.status, cheque.return_amount, cheque.outstanding_amount), (RETURNED, 500, 500)
		)
		self.assertEqual(cheque.location, "Party")

		settle = self.out("Settle", [], items=[{"cheque": name, "allocated_amount": 200}], paid_to=CASH)
		je = settle.items[0].journal_entry
		self.assertEqual(self.gl(je, CASH).credit, 200)
		self.assertEqual(self.gl(je, CREDITORS).debit, 200)
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (PARTIALLY_SETTLED, 300))

		payment = self.pay_supplier_against(cheque, 300)
		sync_pending_cheques()
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (SETTLED, 0))

		payment.cancel()
		sync_pending_cheques()
		sync_all_returned_cheques()
		self.assertEqual(self.assert_invariant(name).status, PARTIALLY_SETTLED)

		self.assertFails(ChequeOperationNotLatest, ret.cancel)
		settle.reload()
		settle.cancel()
		ret.reload()
		ret.cancel()
		cheque = self.assert_invariant(name, self.l1())
		self.assertEqual((cheque.status, cheque.returned_count), (ISSUED, 0))

	def test_settle_usd_supplier_from_inr_cash(self):
		entry = self.issue(amounts=(100,), party=SUPPLIER_USD, bank_account=self.usd.bank_account, rate=80)
		(name,) = self.cheques_of(entry)
		self.out("Return", [name], return_reason=self.reason(), exchange_rate=81)
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.return_amount, 100)  # USD debt booked at 81

		settle = self.out(
			"Settle", [], items=[{"cheque": name, "allocated_amount": 100}], paid_to=CASH, exchange_rate=83
		)
		je = settle.items[0].journal_entry
		self.assertEqual(self.gl(je, CASH).credit, 8300)
		ap = self.gl(je, CREDITORS_USD)
		self.assertEqual((ap.debit_in_account_currency, ap.debit), (100, 8100))
		self.assertEqual(self.gl(je, FX_ACCOUNT).debit, 200)
		self.assertEqual(self.assert_invariant(name).status, SETTLED)

	# ------------------------------------------------------------------
	# OUT-04
	# ------------------------------------------------------------------
	def test_replace_issued_cheque(self):
		(old,) = self.cheques_of(self.issue(amounts=(1000,)))

		# two new cheques for more than the old one: the excess is an advance
		entry = self.replace(old, (600, 700))
		new = self.cheques_of(entry)
		je = entry.journal_entry
		self.assert_engine_journal(je, entry)
		self.assertEqual(self.gl(je, self.l1()).debit, 1000)
		self.assertEqual(self.gl(je, self.l1()).credit, 1300)
		self.assertEqual(self.gl(je, CREDITORS).debit, 300)

		cheque = self.assert_invariant(old)
		self.assertEqual((cheque.status, cheque.replaced_by), (REPLACED, new[0]))
		for name in new:
			self.assertEqual(self.assert_invariant(name, self.l1()).replaces, old)

		# undo: the old cheque is issued again, the new ones are cancelled
		entry.cancel()
		self.assertEqual(self.assert_invariant(old, self.l1()).status, ISSUED)
		self.assertFalse(self.cheque(old).replaced_by)
		for name in new:
			self.assertEqual(self.assert_invariant(name).status, CANCELLED)

		# one smaller cheque: the rest is owed to the supplier again
		entry = self.replace(old, (800,))
		self.assertEqual(self.gl(entry.journal_entry, CREDITORS).credit, 200)
		self.assertEqual(self.assert_invariant(old).status, REPLACED)

	def test_replace_returned_cheque(self):
		(old,) = self.cheques_of(self.issue(amounts=(500,)))
		self.out("Return", [old], return_reason=self.reason())
		cheque = self.cheque(old)

		# a partial replacement must go through Settle instead
		self.assertFails(frappe.ValidationError, self.replace, old, (400,))

		entry = self.replace(old, (500,))
		je = entry.journal_entry
		row = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": je, "account": CREDITORS},
			fields=["debit", "reference_type", "reference_name"],
		)
		self.assertEqual(
			[(r.debit, r.reference_type, r.reference_name) for r in row],
			[(500, "Journal Entry", cheque.return_journal_entry)],
		)
		self.assertEqual(
			get_return_debt(cheque.return_journal_entry, "Supplier", SUPPLIER, CREDITORS).outstanding, 0
		)
		self.assertEqual(self.assert_invariant(old).status, REPLACED)
		(new,) = self.cheques_of(entry)
		self.assert_invariant(new, self.l1())

		entry.cancel()
		cheque = self.assert_invariant(old)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (RETURNED, 500))

	# ------------------------------------------------------------------
	# OUT-06 and rejected cases
	# ------------------------------------------------------------------
	def test_cancel_issue(self):
		invoice = make_purchase_invoice(supplier=SUPPLIER, rate=300, qty=1)
		entry = self.issue(
			amounts=(300,),
			references=[
				{
					"reference_doctype": "Purchase Invoice",
					"reference_name": invoice.name,
					"allocated_amount": 300,
				}
			],
		)
		(name,) = self.cheques_of(entry)
		entry.cancel()
		self.assertEqual(self.assert_invariant(name).status, CANCELLED)
		self.assertEqual(frappe.db.get_value("Purchase Invoice", invoice.name, "outstanding_amount"), 300)

		entry = self.issue(amounts=(100,))
		(name,) = self.cheques_of(entry)
		self.out("Clear", [name])
		self.assertFails(InvalidChequeTransition, entry.cancel)

	def test_rejected_outgoing_cases(self):
		entry = self.issue(amounts=(100,))
		(name,) = self.cheques_of(entry)
		number = entry.items[0].cheque_no

		# the same leaf of the same bank account cannot be issued twice
		self.assertFails(
			frappe.ValidationError,
			self.issue,
			items=[{"cheque_no": number, "due_date": today(), "amount": 5}],
		)
		# but the same number on another bank account is another cheque
		self.issue(
			party=SUPPLIER_USD,
			bank_account=self.usd.bank_account,
			rate=80,
			items=[{"cheque_no": number, "due_date": today(), "amount": 5}],
		)
		# incoming operations do not apply to issued cheques and vice versa
		self.assertFails(
			frappe.ValidationError, self.out, "Deposit", [name], bank_account=self.inr.bank_account
		)
		incoming = self.cheques_of(self.receive(amounts=(10,)))
		self.assertFails(frappe.ValidationError, self.out, "Clear", incoming)
		self.assertFails(frappe.ValidationError, self.operate, "Clear", incoming)
		# a customer cannot receive an issued cheque
		self.assertFails(frappe.ValidationError, self.issue, party="_Test Customer")

	# ------------------------------------------------------------------
	# printing
	# ------------------------------------------------------------------
	def test_cheque_print_format(self):
		template = frappe.get_doc(
			{
				"doctype": "Cheque Print Template",
				"bank_name": "_Test Cheque Print Bank",
				"cheque_size": "Regular",
				"cheque_width": 20,
				"cheque_height": 9,
				"is_account_payable": 1,
				"message_to_show": "يصرف للمستفيد الأول",
				"date_dist_from_top_edge": 1,
				"date_dist_from_left_edge": 15,
				"payer_name_from_top_edge": 2,
				"payer_name_from_left_edge": 3,
				"amt_in_words_from_top_edge": 3,
				"amt_in_words_from_left_edge": 3,
				"amt_in_word_width": 15,
				"amt_in_words_line_spacing": 0.5,
				"amt_in_figures_from_top_edge": 3,
				"amt_in_figures_from_left_edge": 16,
				"signatory_from_top_edge": 6,
				"signatory_from_left_edge": 14,
			}
		).insert()
		print_format = get_print_format_name(template.name)
		self.assertEqual(frappe.db.get_value("Print Format", print_format, "doc_type"), "Cheque")

		(name,) = self.cheques_of(self.issue(amounts=(1250,)))
		cheque = self.cheque(name)
		html = frappe.get_print("Cheque", name, print_format=print_format)
		self.assertIn(cheque.party_name, html)
		self.assertIn(cheque.amount_in_words, html)
		self.assertIn("يصرف للمستفيد الأول", html)

		template.delete()
		self.assertFalse(frappe.db.exists("Print Format", print_format))

	# ------------------------------------------------------------------
	def pay_supplier_against(self, cheque, amount):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Pay",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": cheque.party_type,
				"party": cheque.party,
				"paid_from": CASH,
				"paid_to": cheque.party_account,
				"paid_amount": amount,
				"received_amount": amount,
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "PE-OUT",
				"reference_date": today(),
				"references": [
					{
						"reference_doctype": "Journal Entry",
						"reference_name": cheque.return_journal_entry,
						"allocated_amount": amount,
					}
				],
			}
		)
		payment.insert()
		payment.submit()
		return payment

	def test_amounts_are_rounded_consistently(self):
		"""Odd foreign amounts must leave nothing behind on L1 in either currency."""
		entry = self.issue(
			amounts=(1234.57,), party=SUPPLIER_USD, bank_account=self.usd.bank_account, rate=3.7123
		)
		(name,) = self.cheques_of(entry)
		self.out("Clear", [name], exchange_rate=3.7391)
		self.assertEqual(
			flt(get_gl_balances(name).get(self.l1("usd"), frappe._dict(base_amount=0)).base_amount), 0
		)
		self.assert_invariant(name)
