# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 1 acceptance tests: incoming cheques (IN-01 .. IN-06, IN-10).

Every scenario checks the control invariant after each step: the balance of the
cheque (through the cheque dimension) in every clearing account matches its
status, in account currency and in company currency, and the outstanding of a
returned cheque equals its Payment Ledger balance.
"""

import frappe
from frappe.utils import add_days, flt, today

from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.cheques.constants import (
	ACC_RETURNED_FEE_INCOME,
	CANCELLED,
	CHEQUE_DIMENSION_FIELD,
	CLEARING_ACCOUNT_ROLES,
	COLLECTED,
	DEPOSITED,
	IN_SAFE,
	ISSUED,
	JE_REFERENCE_NAME_FIELD,
	JE_REFERENCE_TYPE_FIELD,
	PARTIALLY_SETTLED,
	RETURNED,
	ROLE_CHEQUE_USER,
	SETTLED,
)
from erpnext.cheques.engine.ledger import get_gl_balances, get_return_debt
from erpnext.cheques.engine.lifecycle import ChequeOperationNotLatest
from erpnext.cheques.engine.outstanding import (
	_PENDING_KEY,
	sync_all_returned_cheques,
	sync_pending_cheques,
)
from erpnext.cheques.engine.state_machine import ChequeOperationNotPermitted, InvalidChequeTransition
from erpnext.cheques.report.cheque_register.cheque_register import execute as cheque_register
from erpnext.cheques.report.returned_cheques.returned_cheques import execute as returned_cheques
from erpnext.cheques.tests.utils import TEST_BANK, TEST_COMPANY, USD, make_incoming_fixtures
from erpnext.tests.utils import ERPNextTestSuite

CUSTOMER = "_Test Customer"  # receivable in INR (company currency)
CUSTOMER_USD = "_Test Customer USD"  # receivable in USD
CASH = "_Test Cash - _TC"
FX_ACCOUNT = "Exchange Gain/Loss - _TC"
INR = "INR"


class IncomingChequeTestCase(ERPNextTestSuite):
	def setUp(self):
		# ERPNextTestSuite rolls back after every test, so fixtures are built per test
		self.fx = make_incoming_fixtures()
		self.inr = self.fx[INR]
		self.usd = self.fx[USD]
		# A6 is a receivable (the plan's debt, checked by reconcile_plan) and A5 holds the
		# asset acquired in a settlement (its fair value): neither carries a cheque's face value
		self.clearing_accounts = {
			row.get(role)
			for table in ("currency_accounts", "bank_accounts")
			for row in self.fx.settings.get(table)
			for role in CLEARING_ACCOUNT_ROLES
			if row.get(role) and role not in ("installments_receivable_account", "settlement_assets_account")
		}

	# ------------------------------------------------------------------
	# helpers
	# ------------------------------------------------------------------
	def receive(self, amounts=(1000,), party=CUSTOMER, currency=INR, rate=1, references=None, **kwargs):
		entry = frappe.get_doc(
			{
				"doctype": "Cheque Entry",
				"entry_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": kwargs.pop("posting_date", today()),
				"party_type": "Customer",
				"party": party,
				"party_account": kwargs.pop("party_account", None),
				"currency": currency,
				"exchange_rate": rate,
				"items": [
					{
						"cheque_no": frappe.generate_hash(length=10),
						"bank": TEST_BANK,
						"drawer_account_no": "D-1",
						"drawer_name": "Drawer",
						"due_date": kwargs.get("due_date", today()),
						"amount": amount,
					}
					for amount in amounts
				],
				"references": references or [],
			}
		)
		entry.insert()
		entry.submit()
		return entry

	def operate(self, operation, cheques, submit=True, items=None, **kwargs):
		doc = frappe.get_doc(
			{
				"doctype": "Cheque Operation",
				"operation_type": operation,
				"company": TEST_COMPANY,
				"posting_date": kwargs.pop("posting_date", today()),
				"items": items or [{"cheque": c} for c in cheques],
				**kwargs,
			}
		)
		doc.insert()
		if submit:
			doc.submit()
		return doc

	def assertFailsWith(self, exception, pattern, func, *args, **kwargs):
		"""assertFails that also checks the reason (message) of the failure."""
		frappe.db.savepoint("cheque_test")
		try:
			with self.assertRaisesRegex(exception, pattern):
				func(*args, **kwargs)
		finally:
			frappe.db.rollback(save_point="cheque_test")

	def assertFails(self, exception, func, *args, **kwargs):
		"""assertRaises that also undoes what the failed call wrote before raising
		(a real request is rolled back as a whole; a test transaction is not)."""
		frappe.db.savepoint("cheque_test")
		try:
			self.assertRaises(exception, func, *args, **kwargs)
		finally:
			frappe.db.rollback(save_point="cheque_test")

	def reason(self):
		return frappe.get_all("Cheque Return Reason", filters={"disabled": 0}, pluck="name", limit=1)[0]

	def make_payment_against(self, cheque, amount):
		payment = frappe.get_doc(
			{
				"doctype": "Payment Entry",
				"payment_type": "Receive",
				"company": TEST_COMPANY,
				"posting_date": today(),
				"party_type": cheque.party_type,
				"party": cheque.party,
				"paid_from": cheque.party_account,
				"paid_to": CASH,
				"paid_amount": amount,
				"received_amount": amount,
				"source_exchange_rate": 1,
				"target_exchange_rate": 1,
				"reference_no": "PE-REF",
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

	def make_cheque_user(self):
		email = "cheque.user@example.com"
		if not frappe.db.exists("User", email):
			user = frappe.get_doc(
				{"doctype": "User", "email": email, "first_name": "Cheque", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		else:
			user = frappe.get_doc("User", email)
		user.add_roles(ROLE_CHEQUE_USER, "Accounts User")
		return email

	def cheque(self, name):
		return frappe.get_doc("Cheque", name)

	def cheques_of(self, entry):
		entry.reload()
		return [item.cheque for item in entry.items]

	def expected_holdings(self, cheque) -> dict:
		"""Clearing accounts that must carry the cheque in its status, with the sign:
		assets a debit (+), liabilities a credit (-). Everything else must be zero."""
		from erpnext.cheques.constants import (
			ACC_ENDORSED_WR_ASSET,
			ACC_ENDORSED_WR_LIABILITY,
			ACC_IN_SAFE,
			ACC_NOTES_PAYABLE,
			ACC_UNDER_COLLECTION,
			ENDORSED_RETURNED,
			ENDORSED_WR,
		)
		from erpnext.cheques.engine.accounts import get_account

		def acc(role, **kw):
			return get_account(cheque.company, role, **kw)

		currency, bank = cheque.currency, cheque.company_bank_account
		return {
			IN_SAFE: {acc(ACC_IN_SAFE, currency=currency): 1},
			DEPOSITED: {acc(ACC_UNDER_COLLECTION, bank_account=bank): 1} if bank else {},
			ISSUED: {acc(ACC_NOTES_PAYABLE, bank_account=bank): -1} if bank else {},
			ENDORSED_WR: {
				acc(ACC_ENDORSED_WR_ASSET, currency=currency): 1,
				acc(ACC_ENDORSED_WR_LIABILITY, currency=currency): -1,
			},
			ENDORSED_RETURNED: {acc(ACC_ENDORSED_WR_ASSET, currency=currency): 1},
		}.get(cheque.status, {})

	def assert_invariant(self, name, account=None):
		"""Clearing balances of the cheque match its status (``account``, when given,
		must be one of the accounts expected to hold it)."""
		cheque = self.cheque(name)
		balances = {
			acc: bal for acc, bal in get_gl_balances(cheque.name).items() if acc in self.clearing_accounts
		}
		expected = self.expected_holdings(cheque)
		if account:
			self.assertIn(account, expected, f"{cheque.name} {cheque.status} is not expected on {account}")
		self.assertEqual(set(balances), set(expected), f"{cheque.name} {cheque.status}: {balances}")
		for acc, sign in expected.items():
			self.assertEqual(balances[acc].amount, sign * cheque.amount, f"{cheque.name} {acc}")
			self.assertGreater(sign * balances[acc].base_amount, 0, f"{cheque.name} {acc}")

		if cheque.return_journal_entry and cheque.status in (RETURNED, PARTIALLY_SETTLED, SETTLED):
			ledger = get_return_debt(
				cheque.return_journal_entry, cheque.party_type, cheque.party, cheque.party_account
			)
			self.assertEqual(ledger.outstanding, cheque.outstanding_amount)
			self.assertEqual(ledger.debt, cheque.return_amount)
		return cheque

	def assert_engine_journal(self, je_name, reference):
		je = frappe.get_doc("Journal Entry", je_name)
		self.assertEqual(je.docstatus, 1)
		self.assertEqual(je.get(JE_REFERENCE_TYPE_FIELD), reference.doctype)
		self.assertEqual(je.get(JE_REFERENCE_NAME_FIELD), reference.name)
		self.assertTrue(all(row.get(CHEQUE_DIMENSION_FIELD) for row in je.accounts))
		self.assertEqual(flt(je.total_debit, 2), flt(je.total_credit, 2))
		return je

	def gl(self, voucher_no, account):
		rows = frappe.get_all(
			"GL Entry",
			filters={"voucher_no": voucher_no, "account": account, "is_cancelled": 0},
			fields=["debit", "credit", "debit_in_account_currency", "credit_in_account_currency"],
		)
		return frappe._dict(
			debit=flt(sum(r.debit for r in rows), 2),
			credit=flt(sum(r.credit for r in rows), 2),
			debit_in_account_currency=flt(sum(r.debit_in_account_currency for r in rows), 2),
			credit_in_account_currency=flt(sum(r.credit_in_account_currency for r in rows), 2),
		)


class TestIncomingCheques(IncomingChequeTestCase):
	# ------------------------------------------------------------------
	# IN-01 / IN-02 / IN-03 in company currency
	# ------------------------------------------------------------------
	def test_receive_allocate_deposit_collect(self):
		invoice = create_sales_invoice(customer=CUSTOMER, rate=1500, qty=1)
		entry = self.receive(
			amounts=(1000, 700),
			references=[
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": invoice.name,
					"allocated_amount": 1500,
				}
			],
		)
		first, second = self.cheques_of(entry)
		self.assert_engine_journal(entry.journal_entry, entry)

		# FIFO: cheque 1 pays 1000 of the invoice, cheque 2 pays 500 + 200 advance
		invoice.reload()
		self.assertEqual(invoice.outstanding_amount, 0)
		advance = frappe.get_all(
			"Journal Entry Account",
			filters={"parent": entry.journal_entry, "is_advance": "Yes"},
			fields=["credit_in_account_currency", CHEQUE_DIMENSION_FIELD],
		)
		self.assertEqual(len(advance), 1)
		self.assertEqual(advance[0].credit_in_account_currency, 200)
		self.assertEqual(advance[0].get(CHEQUE_DIMENSION_FIELD), second)
		self.assertEqual(entry.unallocated_amount, 200)

		for name in (first, second):
			cheque = self.assert_invariant(name, self.inr.cheques_in_safe_account)
			self.assertEqual(cheque.status, IN_SAFE)
			self.assertEqual(cheque.party_account, "Debtors - _TC")
			self.assertEqual(cheque.history[0].journal_entry, entry.journal_entry)

		deposit = self.operate(OP_DEPOSIT, [first, second], bank_account=self.inr.bank_account)
		self.assert_engine_journal(deposit.journal_entry, deposit)
		for name in (first, second):
			cheque = self.assert_invariant(name, self.inr.under_collection_account)
			self.assertEqual(cheque.status, DEPOSITED)
			self.assertEqual(cheque.company_bank_account, self.inr.bank_account)

		collect = self.operate(OP_COLLECT, [], items=[{"cheque": first, "charges": 5}, {"cheque": second}])
		for item in collect.items:
			self.assert_engine_journal(item.journal_entry, collect)
			self.assertEqual(item.to_status, COLLECTED)
			self.assertTrue(frappe.db.get_value("Journal Entry", item.journal_entry, "clearance_date"))
			self.assert_invariant(item.cheque)

		bank = self.gl(collect.items[0].journal_entry, self.inr.bank_gl)
		self.assertEqual((bank.debit, bank.credit), (1000, 5))
		charges = self.gl(collect.items[0].journal_entry, self.fx.pl.bank_charges_account)
		self.assertEqual(charges.debit, 5)

		history = [h.operation for h in self.cheque(first).history]
		self.assertEqual(history, ["Receive", "Deposit", "Collect"])

	# ------------------------------------------------------------------
	# USD cheque, USD receivable, rate changes between operations
	# ------------------------------------------------------------------
	def test_usd_cheque_with_rate_changes(self):
		entry = self.receive(amounts=(1000,), party=CUSTOMER_USD, currency=USD, rate=80)
		(name,) = self.cheques_of(entry)
		cheque = self.assert_invariant(name, self.usd.cheques_in_safe_account)
		self.assertEqual(cheque.base_amount, 80000)
		self.assertEqual(cheque.party_account_currency, USD)
		a1 = get_gl_balances(name)[self.usd.cheques_in_safe_account]
		self.assertEqual((a1.amount, a1.base_amount), (1000, 80000))

		# the deposit moves the book value: rate of the day is ignored
		self.operate(OP_DEPOSIT, [name], bank_account=self.usd.bank_account, exchange_rate=81)
		a2 = get_gl_balances(name)[self.usd.under_collection_account]
		self.assertEqual((a2.amount, a2.base_amount), (1000, 80000))
		self.assertNotIn(self.usd.cheques_in_safe_account, get_gl_balances(name))

		collect = self.operate(OP_COLLECT, [name], exchange_rate=82)
		je = collect.items[0].journal_entry
		self.assertEqual(self.gl(je, self.usd.bank_gl).debit, 82000)
		self.assertEqual(self.gl(je, FX_ACCOUNT).credit, 2000)  # realised gain
		# nothing left on the clearing accounts, in USD or in INR
		self.assert_invariant(name)
		self.assertEqual({k: v for k, v in get_gl_balances(name).items() if k in self.clearing_accounts}, {})

	def test_usd_cheque_on_company_currency_receivable(self):
		"""USD cheque from a customer whose receivable is in INR."""
		entry = self.receive(amounts=(100,), party=CUSTOMER, currency=USD, rate=80)
		(name,) = self.cheques_of(entry)
		ar = self.gl(entry.journal_entry, "Debtors - _TC")
		self.assertEqual(ar.credit_in_account_currency, 8000)

		ret = self.operate(OP_RETURN, [name], return_reason=self.reason(), exchange_rate=83)
		je = ret.items[0].journal_entry
		self.assertEqual(self.gl(je, "Debtors - _TC").debit, 8300)
		self.assertEqual(self.gl(je, self.usd.cheques_in_safe_account).credit, 8000)
		self.assertEqual(self.gl(je, FX_ACCOUNT).credit, 300)
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.return_amount, cheque.outstanding_amount), (8300, 8300))

	# ------------------------------------------------------------------
	# IN-05 / IN-05c / IN-05d and IN-06 with external payments
	# ------------------------------------------------------------------
	def test_return_with_charges_and_settlement(self):
		entry = self.receive(amounts=(1000,))
		(name,) = self.cheques_of(entry)
		self.operate(OP_DEPOSIT, [name], bank_account=self.inr.bank_account)
		ret = self.operate(
			OP_RETURN,
			[],
			items=[{"cheque": name, "charges": 15}],
			return_reason=self.reason(),
			recover_charges=1,
		)
		je = ret.items[0].journal_entry
		self.assert_engine_journal(je, ret)
		self.assertEqual(self.gl(je, "Debtors - _TC").debit, 1015)
		self.assertEqual(self.gl(je, self.inr.under_collection_account).credit, 1000)
		self.assertEqual(self.gl(je, self.fx.pl.bank_charges_account).debit, 15)
		self.assertEqual(self.gl(je, self.inr.bank_gl).credit, 15)
		self.assertEqual(self.gl(je, self.fx.settings.get(ACC_RETURNED_FEE_INCOME)).credit, 15)

		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, RETURNED)
		self.assertEqual(
			(cheque.return_amount, cheque.outstanding_amount, cheque.returned_count), (1015, 1015, 1)
		)
		self.assertEqual(cheque.return_reason, self.reason())
		self.assertEqual(cheque.location, "Safe")

		# IN-06 partial settlement
		settle = self.operate(OP_SETTLE, [], items=[{"cheque": name, "allocated_amount": 400}], paid_to=CASH)
		self.assert_engine_journal(settle.items[0].journal_entry, settle)
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (PARTIALLY_SETTLED, 615))

		# over-settlement is rejected
		self.assertFails(
			frappe.ValidationError,
			self.operate,
			OP_SETTLE,
			[],
			items=[{"cheque": name, "allocated_amount": 700}],
			paid_to=CASH,
		)

		# the rest is paid by a normal Payment Entry matched against the return journal
		payment = self.make_payment_against(cheque, 615)
		self.assertIn(("Cheque", name), frappe.flags.get(_PENDING_KEY) or set())
		sync_pending_cheques()  # what the commit hook does
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (SETTLED, 0))
		self.assertEqual(cheque.history[-1].operation, "Outstanding Sync")

		# syncing again (commit hook + hourly job) never counts the payment twice
		rows = len(cheque.history)
		sync_pending_cheques()
		sync_all_returned_cheques()
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.outstanding_amount, len(cheque.history)), (0, rows))

		# cancelling that payment reopens the debt
		payment.cancel()
		sync_pending_cheques()
		sync_all_returned_cheques()
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (PARTIALLY_SETTLED, 615))

		# the return cannot be cancelled while a settlement is matched against it
		self.assertFails(ChequeOperationNotLatest, ret.cancel)
		settle.reload()
		settle.cancel()
		cheque = self.assert_invariant(name)
		self.assertEqual((cheque.status, cheque.outstanding_amount), (RETURNED, 1015))

		ret.reload()
		ret.cancel()
		cheque = self.assert_invariant(name, self.inr.under_collection_account)
		self.assertEqual(cheque.status, DEPOSITED)
		self.assertEqual(cheque.returned_count, 0)
		self.assertFalse(cheque.return_journal_entry)

	def test_settle_in_foreign_currency(self):
		entry = self.receive(amounts=(500,), party=CUSTOMER_USD, currency=USD, rate=80)
		(name,) = self.cheques_of(entry)
		self.operate(OP_RETURN, [name], return_reason=self.reason(), exchange_rate=81)
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.return_amount, 500)  # USD debt

		# paid in INR cash at 84: the USD debt (booked at 81) is cleared with a gain
		settle = self.operate(
			OP_SETTLE, [], items=[{"cheque": name, "allocated_amount": 500}], paid_to=CASH, exchange_rate=84
		)
		je = settle.items[0].journal_entry
		self.assertEqual(self.gl(je, CASH).debit, 42000)
		ar = self.gl(je, "_Test Receivable USD - _TC")
		self.assertEqual((ar.credit_in_account_currency, ar.credit), (500, 40500))
		self.assertEqual(self.gl(je, FX_ACCOUNT).credit, 1500)
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, SETTLED)

	# ------------------------------------------------------------------
	# IN-04 / IN-05b
	# ------------------------------------------------------------------
	def test_cash_collect_and_return_from_safe(self):
		entry = self.receive(amounts=(300, 400))
		first, second = self.cheques_of(entry)

		cash = self.operate(OP_CASH_COLLECT, [first], paid_to=CASH)
		self.assertEqual(self.gl(cash.items[0].journal_entry, CASH).debit, 300)
		cheque = self.assert_invariant(first)
		self.assertEqual((cheque.status, cheque.location), (COLLECTED, "Party"))

		# charges are only possible on cheques returned by the bank
		self.assertFails(
			frappe.ValidationError,
			self.operate,
			OP_RETURN,
			[],
			items=[{"cheque": second, "charges": 5}],
			return_reason=self.reason(),
		)
		ret = self.operate(OP_RETURN, [second], return_reason=self.reason())
		self.assertEqual(self.gl(ret.items[0].journal_entry, self.inr.cheques_in_safe_account).credit, 400)
		self.assertEqual(self.assert_invariant(second).status, RETURNED)

	# ------------------------------------------------------------------
	# IN-10 and LIFO reversal
	# ------------------------------------------------------------------
	def test_cancel_entry(self):
		invoice = create_sales_invoice(customer=CUSTOMER, rate=600, qty=1)
		entry = self.receive(
			amounts=(600,),
			references=[
				{
					"reference_doctype": "Sales Invoice",
					"reference_name": invoice.name,
					"allocated_amount": 600,
				}
			],
		)
		(name,) = self.cheques_of(entry)
		entry.cancel()

		self.assertEqual(frappe.db.get_value("Journal Entry", entry.journal_entry, "docstatus"), 2)
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, CANCELLED)
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 600)

		# a cancelled cheque number can be registered again
		self.receive(amounts=(600,))

	def test_cancel_entry_blocked_after_deposit(self):
		entry = self.receive(amounts=(100,))
		(name,) = self.cheques_of(entry)
		deposit = self.operate(OP_DEPOSIT, [name], bank_account=self.inr.bank_account)
		self.assertFails(InvalidChequeTransition, entry.cancel)

		deposit.cancel()
		cheque = self.assert_invariant(name, self.inr.cheques_in_safe_account)
		self.assertEqual((cheque.status, cheque.location), (IN_SAFE, "Safe"))
		self.assertFalse(cheque.company_bank_account)
		self.assertEqual(frappe.db.get_value("Journal Entry", deposit.journal_entry, "docstatus"), 2)

		entry.reload()
		entry.cancel()
		self.assertEqual(self.cheque(name).status, CANCELLED)

	def test_only_latest_operation_can_be_cancelled(self):
		entry = self.receive(amounts=(100,))
		(name,) = self.cheques_of(entry)
		deposit = self.operate(OP_DEPOSIT, [name], bank_account=self.inr.bank_account)
		collect = self.operate(OP_COLLECT, [name])
		self.assertFails(ChequeOperationNotLatest, deposit.cancel)
		collect.cancel()
		self.assert_invariant(name, self.inr.under_collection_account)
		deposit.reload()
		deposit.cancel()
		self.assert_invariant(name, self.inr.cheques_in_safe_account)

	# ------------------------------------------------------------------
	# rejected cases
	# ------------------------------------------------------------------
	def test_rejected_operations(self):
		entry = self.receive(amounts=(100,))
		(name,) = self.cheques_of(entry)

		# collect before deposit
		self.assertFails(frappe.ValidationError, self.operate, OP_COLLECT, [name])
		# duplicate cheque number
		item = entry.items[0]
		duplicate = frappe.copy_doc(entry)
		duplicate.items[0].cheque_no = item.cheque_no
		self.assertFails(frappe.ValidationError, duplicate.insert)
		# a USD cheque cannot go to an INR bank
		usd = self.receive(amounts=(10,), party=CUSTOMER_USD, currency=USD, rate=80)
		self.assertFails(
			frappe.ValidationError,
			self.operate,
			OP_DEPOSIT,
			self.cheques_of(usd),
			bank_account=self.inr.bank_account,
		)

	def test_concurrent_operations_on_same_cheque(self):
		entry = self.receive(amounts=(100,))
		(name,) = self.cheques_of(entry)
		first = self.operate(OP_DEPOSIT, [name], submit=False, bank_account=self.inr.bank_account)
		second = self.operate(OP_RETURN, [name], submit=False, return_reason=self.reason())
		first.submit()
		self.assertFails(frappe.ValidationError, second.submit)
		self.assert_invariant(name, self.inr.under_collection_account)

	def test_operation_roles(self):
		user = self.make_cheque_user()
		entry = self.receive(amounts=(100,))
		(name,) = self.cheques_of(entry)
		frappe.set_user(user)
		try:
			deposit = self.operate(OP_DEPOSIT, [name], bank_account=self.inr.bank_account)
			self.assertEqual(self.cheque(name).status, DEPOSITED)
			ret = self.operate(OP_RETURN, [name], submit=False, return_reason=self.reason())
			self.assertFails(ChequeOperationNotPermitted, ret.submit)
			self.assertFails(ChequeOperationNotPermitted, deposit.cancel)
		finally:
			frappe.set_user("Administrator")

	def test_credit_limit_does_not_block_a_return(self):
		customer = frappe.get_doc("Customer", CUSTOMER)
		customer.set("credit_limits", [{"company": TEST_COMPANY, "credit_limit": 1}])
		customer.save()
		try:
			entry = self.receive(amounts=(100,))
			(name,) = self.cheques_of(entry)
			self.operate(OP_RETURN, [name], return_reason=self.reason())
			self.assertEqual(self.cheque(name).status, RETURNED)

			# the bypass is limited to cheque journals: a normal entry is still checked
			journal = frappe.get_doc(
				{
					"doctype": "Journal Entry",
					"company": TEST_COMPANY,
					"posting_date": today(),
					"accounts": [
						{
							"account": "Debtors - _TC",
							"party_type": "Customer",
							"party": CUSTOMER,
							"debit_in_account_currency": 500,
						},
						{"account": CASH, "credit_in_account_currency": 500},
					],
				}
			).insert()
			frappe.db.savepoint("credit_limit")
			with self.assertRaisesRegex(frappe.ValidationError, "credit limit"):
				journal.submit()
			frappe.db.rollback(save_point="credit_limit")
		finally:
			customer.reload()
			customer.set("credit_limits", [])
			customer.save()

	def test_policies(self):
		settings = frappe.get_doc("Cheque Settings", TEST_COMPANY)
		settings.deposit_before_due_date = "Block"
		settings.returned_cheques_limit = 1
		settings.returned_cheques_action = "Block"
		settings.save()
		try:
			entry = self.receive(amounts=(100,), due_date=add_days(today(), 10))
			(name,) = self.cheques_of(entry)
			self.assertFails(
				frappe.ValidationError, self.operate, OP_DEPOSIT, [name], bank_account=self.inr.bank_account
			)
			self.operate(OP_RETURN, [name], return_reason=self.reason())
			# the customer now has one unsettled returned cheque: limit reached
			self.assertFails(frappe.ValidationError, self.receive, amounts=(50,))
		finally:
			settings.reload()
			settings.deposit_before_due_date = "Warn"
			settings.returned_cheques_limit = 0
			settings.save()

	def test_reports(self):
		entry = self.receive(amounts=(250,))
		(name,) = self.cheques_of(entry)
		self.operate(OP_RETURN, [name], return_reason=self.reason())
		self.operate(OP_SETTLE, [], items=[{"cheque": name, "allocated_amount": 100}], paid_to=CASH)

		_columns, data = cheque_register({"company": TEST_COMPANY, "status": [PARTIALLY_SETTLED]})
		self.assertIn(name, [row.name for row in data])

		_columns, data = returned_cheques(
			{"company": TEST_COMPANY, "party_type": "Customer", "party": CUSTOMER}
		)
		row = next(r for r in data if r.name == name)
		self.assertEqual((row.return_amount, row.paid_amount, row.outstanding), (250, 100, 150))
		self.assertGreaterEqual(row.party_returned, 1)

	# ------------------------------------------------------------------


OP_DEPOSIT = "Deposit"
OP_COLLECT = "Collect"
OP_CASH_COLLECT = "Cash Collect"
OP_RETURN = "Return"
OP_SETTLE = "Settle"
