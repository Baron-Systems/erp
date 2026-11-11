# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe

from erpnext.cheques.constants import (
	ACC_BANK_CHARGES,
	ACC_IN_SAFE,
	ACC_INSTALLMENTS_RECEIVABLE,
	ACC_NOTES_PAYABLE,
	ACC_UNDER_COLLECTION,
)
from erpnext.cheques.engine.accounts import ChequeAccountNotConfigured, get_account
from erpnext.cheques.tests.utils import (
	TEST_COMPANY,
	make_account,
	make_cheque_accounts,
	make_cheque_settings,
	make_company_bank_account,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestChequeSettings(ERPNextTestSuite):
	def setUp(self):
		self.settings = make_cheque_settings(save=False)

	def assert_invalid(self, doc=None):
		self.assertRaises(frappe.ValidationError, (doc or self.settings).insert, ignore_permissions=True)

	def test_valid_settings_and_account_resolution(self):
		self.settings.insert(ignore_permissions=True)
		row = self.settings.currency_accounts[0]
		bank_row = self.settings.bank_accounts[0]

		self.assertEqual(bank_row.currency, "INR")  # fetched from the bank's GL account
		self.assertEqual(get_account(TEST_COMPANY, ACC_IN_SAFE, currency="INR"), row.cheques_in_safe_account)
		self.assertEqual(
			get_account(TEST_COMPANY, ACC_UNDER_COLLECTION, bank_account=bank_row.bank_account),
			bank_row.under_collection_account,
		)
		self.assertEqual(get_account(TEST_COMPANY, ACC_BANK_CHARGES), self.settings.bank_charges_account)

	def test_missing_configuration_is_reported(self):
		self.settings.insert(ignore_permissions=True)
		self.assertRaises(ChequeAccountNotConfigured, get_account, TEST_COMPANY, ACC_IN_SAFE, currency="USD")
		self.assertRaises(
			ChequeAccountNotConfigured, get_account, "_Test Company 1", ACC_IN_SAFE, currency="USD"
		)
		self.assertRaises(
			ChequeAccountNotConfigured, get_account, TEST_COMPANY, ACC_NOTES_PAYABLE, bank_account="NOPE"
		)

	def test_cheques_in_safe_cannot_be_receivable(self):
		self.settings.currency_accounts[0].cheques_in_safe_account = "Debtors - _TC"
		self.assert_invalid()

	def test_installments_account_must_be_receivable(self):
		self.settings.currency_accounts[0].installments_receivable_account = make_account(
			TEST_COMPANY, "Plain Asset For Cheque Test", "Current Assets"
		)
		self.assert_invalid()

	def test_root_type_is_enforced(self):
		# liability account in an asset role
		self.settings.currency_accounts[0].cheques_in_safe_account = self.settings.currency_accounts[
			0
		].endorsed_liability_account
		self.assert_invalid()

	def test_pl_accounts_are_checked(self):
		self.settings.bank_charges_account = self.settings.returned_fee_income_account  # income as expense
		self.assert_invalid()

	def test_currency_must_match(self):
		usd = make_cheque_accounts(TEST_COMPANY, currency="USD", suffix="USD")
		self.settings.currency_accounts[0].cheques_in_safe_account = usd.cheques_in_safe_account
		self.assert_invalid()

	def test_second_currency_row(self):
		usd = make_cheque_accounts(TEST_COMPANY, currency="USD", suffix="USD")
		self.settings.append(
			"currency_accounts",
			{
				"currency": "USD",
				**{
					k: usd[k]
					for k in (
						"cheques_in_safe_account",
						"settlement_assets_account",
						"installments_receivable_account",
						"endorsed_with_recourse_account",
						"endorsed_liability_account",
					)
				},
			},
		)
		self.settings.insert(ignore_permissions=True)
		self.assertEqual(get_account(TEST_COMPANY, ACC_IN_SAFE, currency="USD"), usd.cheques_in_safe_account)
		self.assertEqual(
			get_account(TEST_COMPANY, ACC_INSTALLMENTS_RECEIVABLE, currency="USD"),
			usd.installments_receivable_account,
		)

	def test_duplicate_currency_row(self):
		self.settings.append(
			"currency_accounts", self.settings.currency_accounts[0].as_dict(no_default_fields=True)
		)
		self.assert_invalid()

	def test_same_account_cannot_serve_two_roles(self):
		row = self.settings.currency_accounts[0]
		self.settings.bank_accounts[0].under_collection_account = row.cheques_in_safe_account
		self.assert_invalid()

	def test_bank_gl_account_cannot_be_clearing_account(self):
		bank_gl = frappe.db.get_value("Bank Account", self.settings.bank_accounts[0].bank_account, "account")
		self.settings.bank_accounts[0].under_collection_account = bank_gl
		self.assert_invalid()

	def test_bank_account_must_belong_to_company(self):
		other_gl = make_account("_Test Company 1", "_Test Cheque Bank GL", "Bank Accounts", "Bank")
		other_bank_account = make_company_bank_account(
			"_Test Company 1", gl_account=other_gl, account_name="_Test Cheque Account TC1"
		)
		self.settings.bank_accounts[0].bank_account = other_bank_account
		self.assert_invalid()

	def test_one_settings_per_company(self):
		self.settings.insert(ignore_permissions=True)
		duplicate = frappe.copy_doc(self.settings)
		self.assertRaises(frappe.DuplicateEntryError, duplicate.insert, ignore_permissions=True)
