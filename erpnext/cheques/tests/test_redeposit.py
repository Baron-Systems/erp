# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""IN-11: depositing a returned cheque again.

After every step the test checks the control invariant (A2 holds the cheque only
while it is deposited) and the cheque's receivable balance through the cheque
dimension: receipt credit + live return debt + recovered charges. A doubled debt
would show up as one more cheque amount on that balance.
"""

import frappe
from frappe.utils import flt

from erpnext.cheques.constants import COLLECTED, DEPOSITED, PARTIALLY_SETTLED, RETURNED
from erpnext.cheques.engine.ledger import (
	get_gl_balance,
	get_gl_balances,
	get_return_debt,
	get_return_journals,
)
from erpnext.cheques.engine.lifecycle import ChequeOperationNotLatest
from erpnext.cheques.tests.test_incoming import (
	CASH,
	CUSTOMER,
	CUSTOMER_USD,
	FX_ACCOUNT,
	IncomingChequeTestCase,
)
from erpnext.cheques.tests.utils import USD

DEBTORS = "Debtors - _TC"
DEBTORS_USD = "_Test Receivable USD - _TC"


class TestRedeposit(IncomingChequeTestCase):
	def ar(self, name, account=DEBTORS):
		return get_gl_balance(name, account)

	def returned(self, name, cheque_return):
		"""Outstanding left on one return journal of the cheque."""
		cheque = self.cheque(name)
		return get_return_debt(
			cheque_return.items[0].journal_entry, cheque.party_type, cheque.party, cheque.party_account
		).outstanding

	def redeposit(self, name, **kwargs):
		kwargs.setdefault("bank_account", self.inr.bank_account)
		return self.operate("Redeposit", [name], **kwargs)

	# ------------------------------------------------------------------
	def test_redeposit_usd_after_rate_change(self):
		(name,) = self.cheques_of(self.receive(amounts=(1000,), party=CUSTOMER_USD, currency=USD, rate=80))
		self.operate("Deposit", [name], bank_account=self.usd.bank_account)
		first = self.operate(
			"Return",
			[],
			items=[{"cheque": name, "charges": 5}],
			return_reason=self.reason(),
			recover_charges=1,
			exchange_rate=81,
		)
		self.assertEqual(self.ar(name, DEBTORS_USD).amount, 5)  # -1000 receipt +1000 debt +5 charges

		# today's rate is 85, but the cheque returns to A2 at the 81 its debt carries
		redeposit = self.redeposit(name, bank_account=self.usd.bank_account, exchange_rate=85)
		je = redeposit.items[0].journal_entry
		self.assert_engine_journal(je, redeposit)
		self.assertEqual(
			self.gl(je, FX_ACCOUNT),
			frappe._dict(debit=0, credit=0, debit_in_account_currency=0, credit_in_account_currency=0),
		)
		a2 = get_gl_balances(name)[self.usd.under_collection_account]
		self.assertEqual((a2.amount, a2.base_amount), (1000, 81000))
		ar = self.gl(je, DEBTORS_USD)
		self.assertEqual((ar.credit_in_account_currency, ar.credit), (1000, 81000))

		cheque = self.assert_invariant(name, self.usd.under_collection_account)
		self.assertEqual((cheque.status, cheque.deposit_count, cheque.returned_count), (DEPOSITED, 2, 1))
		self.assertEqual(self.ar(name, DEBTORS_USD).amount, -995)  # the cheque pays again; charges still owed
		self.assertEqual(self.returned(name, first), 5)

		# collected at 86: the whole gain since the return is recognised once, here
		collect = self.operate("Collect", [name], exchange_rate=86)
		self.assertEqual(self.gl(collect.items[0].journal_entry, FX_ACCOUNT).credit, 5000)
		self.assertEqual(self.assert_invariant(name).status, COLLECTED)
		self.assertNotIn(self.usd.under_collection_account, get_gl_balances(name))
		self.assertEqual(self.returned(name, first), 5)

	def test_redeposit_and_return_again_without_double_debt(self):
		(name,) = self.cheques_of(self.receive(amounts=(1000,)))
		self.operate("Deposit", [name], bank_account=self.inr.bank_account)
		first = self.operate(
			"Return",
			[],
			items=[{"cheque": name, "charges": 10}],
			return_reason=self.reason(),
			recover_charges=1,
		)
		self.assertEqual(self.ar(name).amount, 10)
		self.assertEqual(self.assert_invariant(name).outstanding_amount, 1010)

		self.redeposit(name)
		self.assert_invariant(name, self.inr.under_collection_account)
		self.assertEqual(self.ar(name).amount, -990)
		self.assertEqual(self.returned(name, first), 10)  # old charges stay a separate debt

		second = self.operate("Return", [name], return_reason=self.reason())
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, RETURNED)
		self.assertEqual(
			(cheque.return_journal_entry, cheque.return_amount), (second.items[0].journal_entry, 1000)
		)
		self.assertEqual((cheque.returned_count, cheque.deposit_count), (2, 2))
		# one cheque debt + the old charges: never two cheque debts
		self.assertEqual(self.ar(name).amount, 10)
		self.assertEqual((self.returned(name, first), self.returned(name, second)), (10, 1000))
		# every earlier return stays linked to the cheque with its own balance
		journals = get_return_journals(self.cheque(name))
		self.assertEqual(
			[(j.journal_entry, j.debt, j.outstanding, j.is_current) for j in journals],
			[
				(first.items[0].journal_entry, 1010, 10, False),
				(second.items[0].journal_entry, 1000, 1000, True),
			],
		)

		# a third presentation, this time paid
		self.redeposit(name)
		self.operate("Collect", [name])
		cheque = self.assert_invariant(name)
		self.assertEqual(cheque.status, COLLECTED)
		self.assertEqual(self.ar(name).amount, -990)
		self.assertEqual(
			[h.operation for h in cheque.history],
			["Receive", "Deposit", "Return", "Redeposit", "Return", "Redeposit", "Collect"],
		)
		returns = [h for h in cheque.history if h.operation == "Return"]
		self.assertEqual(len({h.journal_entry for h in returns}), 2)

	def test_cancel_redeposit_follows_lifo(self):
		(name,) = self.cheques_of(self.receive(amounts=(700,)))
		self.operate("Deposit", [name], bank_account=self.inr.bank_account)
		self.operate(
			"Return",
			[],
			items=[{"cheque": name, "charges": 7}],
			return_reason=self.reason(),
			recover_charges=1,
		)
		before = self.cheque(name)
		redeposit = self.redeposit(name)
		collect = self.operate("Collect", [name])

		self.assertFails(ChequeOperationNotLatest, redeposit.cancel)
		collect.cancel()
		self.assert_invariant(name, self.inr.under_collection_account)
		redeposit.reload()
		redeposit.cancel()

		cheque = self.assert_invariant(name)
		for field in (
			"status",
			"location",
			"company_bank_account",
			"deposit_date",
			"deposit_count",
			"return_journal_entry",
			"return_amount",
			"outstanding_amount",
			"returned_count",
		):
			self.assertEqual(cheque.get(field), before.get(field), field)
		self.assertEqual(self.ar(name).amount, 7)
		self.assertNotIn(self.inr.under_collection_account, get_gl_balances(name))

	def test_redeposit_only_from_unpaid_returned(self):
		(name,) = self.cheques_of(self.receive(amounts=(500,)))
		# not returned yet
		self.assertFails(frappe.ValidationError, self.redeposit, name)
		self.operate("Return", [name], return_reason=self.reason())
		# a returned cheque goes back to the bank through Redeposit, never Deposit
		self.assertFails(
			frappe.ValidationError, self.operate, "Deposit", [name], bank_account=self.inr.bank_account
		)

		# partly paid outside the module and not synced yet: the ledger still blocks it
		payment = self.make_payment_against(self.cheque(name), 100)
		frappe.flags.pop("cheques_pending_outstanding_sync", None)
		self.assertEqual(self.cheque(name).status, RETURNED)
		frappe.db.savepoint("paid_elsewhere")
		with self.assertRaisesRegex(frappe.ValidationError, "already paid"):
			self.redeposit(name)
		frappe.db.rollback(save_point="paid_elsewhere")

		payment.cancel()
		self.operate("Settle", [], items=[{"cheque": name, "allocated_amount": 100}], paid_to=CASH)
		self.assertEqual(self.cheque(name).status, PARTIALLY_SETTLED)
		self.assertFails(frappe.ValidationError, self.redeposit, name)

		# cancelled cheques cannot be deposited again either
		entry = self.receive(amounts=(50,))
		(cancelled,) = self.cheques_of(entry)
		entry.cancel()
		self.assertFails(frappe.ValidationError, self.redeposit, cancelled)

	def test_redeposit_role(self):
		user = self.make_cheque_user()
		(name,) = self.cheques_of(self.receive(amounts=(100,)))
		self.operate("Return", [name], return_reason=self.reason())
		frappe.set_user(user)
		try:
			doc = self.operate("Redeposit", [name], submit=False, bank_account=self.inr.bank_account)
			self.assertFails(frappe.PermissionError, doc.submit)
		finally:
			frappe.set_user("Administrator")
		self.assertEqual(flt(self.cheque(name).outstanding_amount), 100)
