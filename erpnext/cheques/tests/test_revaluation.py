# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 5: Exchange Rate Revaluation (ERR) of the cheque clearing accounts.

USD cheques in safe (A1): 100 at 80 and 50 at 82; revalued at 85.
- the revaluation journal carries every cheque on its own dimension: each cheque
  now has its revalued book value (8,500 and 4,250), unrealised gain 650
- cheque 1 is deposited and collected at 90: the realised difference is only
  the movement after the revaluation (500), so the total for the cheque is
  1,000 = 100 x (90 - 80): no double counting, no residue on A1 / A2
- order: the revaluation cannot be cancelled after a cheque moved, a cheque
  journal before it cannot be cancelled while it stands, and a revaluation
  cannot be dated before a later movement of a cheque on the account
"""

import frappe
from frappe.utils import add_days, today

from erpnext.cheques.constants import CHEQUE_DIMENSION_FIELD
from erpnext.cheques.engine.journal import get_exchange_gain_loss_account
from erpnext.cheques.engine.ledger import get_gl_balance, get_gl_balances
from erpnext.cheques.engine.reconciliation import get_clearing_differences
from erpnext.cheques.engine.revaluation import ChequeRevaluationOrder
from erpnext.cheques.tests.test_incoming import CUSTOMER_USD, IncomingChequeTestCase
from erpnext.cheques.tests.utils import TEST_COMPANY, USD, make_account


class TestRevaluation(IncomingChequeTestCase):
	def setUp(self):
		super().setUp()
		self.unrealised = make_account(TEST_COMPANY, "Unrealized Exchange Gain Loss", "Indirect Expenses")
		frappe.db.set_value("Company", TEST_COMPANY, "unrealized_exchange_gain_loss_account", self.unrealised)
		frappe.clear_cache(doctype="Company")
		self.a1 = self.usd.cheques_in_safe_account

	def set_rate(self, rate, date=None):
		date = date or today()
		existing = frappe.db.get_value(
			"Currency Exchange", {"date": date, "from_currency": USD, "to_currency": "INR"}, "name"
		)
		if existing:
			frappe.db.set_value("Currency Exchange", existing, "exchange_rate", rate)
		else:
			frappe.get_doc(
				{
					"doctype": "Currency Exchange",
					"date": date,
					"from_currency": USD,
					"to_currency": "INR",
					"exchange_rate": rate,
					"for_buying": 1,
					"for_selling": 1,
				}
			).insert()

	def revalue(self, rate, posting_date=None, submit=True):
		posting_date = posting_date or today()
		self.set_rate(rate, posting_date)
		err = frappe.new_doc("Exchange Rate Revaluation")
		err.company = TEST_COMPANY
		err.posting_date = posting_date
		err.rounding_loss_allowance = 0.05
		# only the cheque account under test (the test company has other USD balances)
		err.extend("accounts", [a for a in err.get_accounts_data() if a["account"] == self.a1])
		err.insert()
		err.submit()
		je = frappe.get_doc("Journal Entry", err.make_jv_entries()["revaluation_jv"])
		if submit:
			je.submit()
		return je

	def receive_usd(self, amount, rate):
		return self.receive(amounts=(amount,), party=CUSTOMER_USD, currency=USD, rate=rate)

	def test_revaluation_is_carried_by_each_cheque(self):
		e1, e2 = self.receive_usd(100, 80), self.receive_usd(50, 82)
		(c1,), (c2,) = self.cheques_of(e1), self.cheques_of(e2)

		je = self.revalue(85)
		rows = [r for r in je.accounts if r.account == self.a1]
		self.assertEqual({r.get(CHEQUE_DIMENSION_FIELD) for r in rows}, {c1, c2})
		gain = next(r for r in je.accounts if r.account == self.unrealised)
		self.assertEqual((gain.debit, gain.credit), (0, 650))
		self.assertEqual(get_gl_balance(c1, self.a1).base_amount, 8500)
		self.assertEqual(get_gl_balance(c2, self.a1).base_amount, 4250)
		self.assertEqual(get_clearing_differences(TEST_COMPANY), [])  # nothing left without a cheque

		# collect cheque 1 at 90: only the movement after the revaluation is realised
		deposit = self.operate("Deposit", [c1], bank_account=self.usd.bank_account)
		self.assertEqual(get_gl_balance(c1, self.usd.under_collection_account).base_amount, 8500)
		collect = self.operate("Collect", [c1], exchange_rate=90)
		fx = self.gl(collect.items[0].journal_entry, get_exchange_gain_loss_account(TEST_COMPANY))
		self.assertEqual(fx.credit - fx.debit, 500)
		self.assertEqual(
			{a: b for a, b in get_gl_balances(c1).items() if a in self.clearing_accounts}, {}
		)  # no residue
		self.assertEqual(get_clearing_differences(TEST_COMPANY), [])

		# order
		self.assertFailsWith(ChequeRevaluationOrder, "moved afterwards", je.cancel)
		self.assertFailsWith(ChequeRevaluationOrder, "Cancel it first", e2.cancel)

		# LIFO back: collection, deposit, revaluation, then the receipt
		collect.cancel()
		deposit.reload()
		deposit.cancel()
		self.assertEqual(get_gl_balance(c1, self.a1).base_amount, 8500)  # back at its revalued value
		je.reload()
		je.cancel()
		self.assertEqual(get_gl_balance(c2, self.a1).base_amount, 4100)
		e2.reload()
		e2.cancel()

	def test_revaluation_cannot_precede_a_later_movement(self):
		(c1,) = self.cheques_of(self.receive_usd(100, 80))
		self.operate("Deposit", [c1], bank_account=self.usd.bank_account, posting_date=add_days(today(), 1))
		# A1 still shows the cheque on today, but it left the account tomorrow
		self.assertFailsWith(ChequeRevaluationOrder, "movements after", self.revalue, 85)
