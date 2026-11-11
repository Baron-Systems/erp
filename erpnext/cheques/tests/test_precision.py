# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Rounding: amounts follow the currency precision and a cheque never leaves a
residue on a clearing account, in its own currency or in company currency."""

import random

import frappe
from frappe.utils import flt

from erpnext.cheques.engine.journal import ChequeJournal, ChequeLedgerResidue
from erpnext.cheques.engine.ledger import get_gl_balances
from erpnext.cheques.engine.precision import currency_precision, round_amount, solve_exchange_rate
from erpnext.cheques.tests.test_incoming import CUSTOMER_USD, IncomingChequeTestCase
from erpnext.cheques.tests.utils import USD


class TestChequePrecision(IncomingChequeTestCase):
	def test_solved_rate_reproduces_the_book_value(self):
		rng = random.Random(16)
		for precision in (2, 3):
			for _i in range(3000):
				amount = flt(rng.uniform(0.01, 5_000_000), precision)
				base = flt(amount * rng.uniform(0.2, 120), precision)
				if not amount or not base:
					continue
				rate = solve_exchange_rate(amount, base, precision)
				self.assertEqual(flt(amount * rate, precision), base, (amount, base, precision))

	def test_currency_precision_follows_the_system_setting(self):
		self.assertEqual(currency_precision(USD), 2)
		with self.currency_precision(3):
			self.assertEqual(currency_precision(USD), 3)
			self.assertEqual(round_amount(10.12345, USD), 10.123)

	def test_awkward_amounts_leave_nothing_behind(self):
		self.run_cycle(1234.57, (3.7123, 3.7391, 3.7010))

	def test_three_decimal_currency_cycle(self):
		"""JOD has three decimals; the whole cycle must close at that precision."""
		with self.currency_precision(3):
			self.run_cycle(1000.123, (80.0007, 81.3333, 79.9999))

	def test_residue_is_rejected(self):
		(name,) = self.cheques_of(self.receive(amounts=(100,), party=CUSTOMER_USD, currency=USD, rate=80))
		in_safe = self.usd.cheques_in_safe_account
		journal = ChequeJournal("_Test Company", frappe.utils.today(), self.cheque(name), "residue test")
		# move the face amount out but 0.01 less than the book value: must be refused
		journal.add(in_safe, name, credit=100, base_amount=7999.99, clears=True)
		journal.add(self.usd.under_collection_account, name, debit=100, base_amount=7999.99)
		self.assertFails(ChequeLedgerResidue, journal.post)

	# ------------------------------------------------------------------
	def run_cycle(self, amount, rates):
		receive_rate, return_rate, collect_rate = rates
		(name,) = self.cheques_of(
			self.receive(amounts=(amount,), party=CUSTOMER_USD, currency=USD, rate=receive_rate)
		)
		self.assert_clean(name, self.usd.cheques_in_safe_account)
		self.operate("Deposit", [name], bank_account=self.usd.bank_account)
		self.assert_clean(name, self.usd.under_collection_account)
		self.operate("Return", [name], return_reason=self.reason(), exchange_rate=return_rate)
		self.assert_clean(name)
		self.operate("Redeposit", [name], bank_account=self.usd.bank_account, exchange_rate=collect_rate)
		self.assert_clean(name, self.usd.under_collection_account)
		self.operate("Collect", [name], exchange_rate=collect_rate)
		self.assert_clean(name)

	def assert_clean(self, name, holding=None):
		"""Only ``holding`` may carry the cheque, and nothing else may keep even a cent."""
		self.assert_invariant(name, holding)
		for account, balance in get_gl_balances(name).items():
			if account in self.clearing_accounts and account != holding:
				self.fail(f"{account} keeps {balance} for {name}")

	def currency_precision(self, value):
		test = self

		class _Setting:
			def __enter__(self):
				self.previous = frappe.db.get_default("currency_precision")
				frappe.db.set_default("currency_precision", value)
				frappe.clear_cache()
				return test

			def __exit__(self, *exc):
				frappe.db.set_default("currency_precision", self.previous or "")
				frappe.clear_cache()

		return _Setting()
