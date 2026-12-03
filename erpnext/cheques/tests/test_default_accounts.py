# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Default cheque accounts and Cheque Settings (``make_default_accounts``)."""

import frappe

from erpnext.cheques.constants import (
	BANK_ACCOUNT_ROLES,
	COMPANY_ACCOUNT_ROLES,
	CURRENCY_ACCOUNT_ROLES,
)
from erpnext.cheques.default_accounts import make_default_accounts
from erpnext.cheques.tests.utils import TEST_BANK
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Cheque Defaults"


class TestDefaultAccounts(ERPNextTestSuite):
	def setUp(self):
		if not frappe.db.exists("Company", COMPANY):
			frappe.get_doc(
				{
					"doctype": "Company",
					"company_name": COMPANY,
					"abbr": "_TCHD",
					"default_currency": "INR",
					"country": "India",
					"chart_of_accounts": "Standard with Numbers",
					"create_chart_of_accounts_based_on": "Standard Template",
				}
			).insert()
		if not frappe.db.exists("Bank", TEST_BANK):
			frappe.get_doc({"doctype": "Bank", "bank_name": TEST_BANK}).insert()
		bank_gl = frappe.db.get_value(
			"Account", {"company": COMPANY, "account_name": "Cheque Defaults Bank GL"}
		)
		if not bank_gl:
			bank_gl = (
				frappe.get_doc(
					{
						"doctype": "Account",
						"company": COMPANY,
						"account_name": "Cheque Defaults Bank GL",
						"parent_account": frappe.db.get_value(
							"Account", {"company": COMPANY, "account_type": "Bank", "is_group": 1}
						),
						"account_type": "Bank",
					}
				)
				.insert()
				.name
			)
		self.bank_account = frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": "Cheque Defaults Bank",
				"bank": TEST_BANK,
				"account": bank_gl,
				"company": COMPANY,
				"is_company_account": 1,
			}
		).insert()
		self.bank_label = frappe.db.get_value("Account", bank_gl, "account_name")

	def test_creates_accounts_and_settings(self):
		result = make_default_accounts(COMPANY)
		settings = frappe.get_doc("Cheque Settings", COMPANY)
		self.assertEqual(settings.cost_center, frappe.db.get_value("Company", COMPANY, "cost_center"))

		(row,) = settings.currency_accounts
		self.assertEqual(row.currency, "INR")
		(bank_row,) = settings.bank_accounts
		self.assertEqual(bank_row.bank_account, self.bank_account.name)
		accounts = [row.get(r) for r in CURRENCY_ACCOUNT_ROLES] + [
			bank_row.get(r) for r in BANK_ACCOUNT_ROLES
		]
		accounts += [settings.get(r) for r in COMPANY_ACCOUNT_ROLES]
		self.assertTrue(all(accounts), accounts)
		self.assertEqual(len(set(accounts)), len(accounts))  # one account per role
		self.assertEqual(sorted(result["created"]), sorted(accounts + self.groups()))

		for account in accounts:
			number = frappe.db.get_value("Account", account, "account_number")
			self.assertTrue(number and number.isdigit(), account)

		receivable = frappe.db.get_value("Company", COMPANY, "default_receivable_account")
		a6 = frappe.db.get_value(
			"Account", row.installments_receivable_account, ["account_type", "parent_account"], as_dict=True
		)
		self.assertEqual(a6.account_type, "Receivable")
		self.assertEqual(a6.parent_account, frappe.db.get_value("Account", receivable, "parent_account"))

		in_safe_group = frappe.db.get_value("Account", row.cheques_in_safe_account, "parent_account")
		self.assertEqual(
			frappe.db.get_value("Account", bank_row.under_collection_account, "parent_account"), in_safe_group
		)
		self.assertIn(self.bank_label, bank_row.under_collection_account)
		self.assertEqual(
			frappe.db.get_value("Account", settings.bank_charges_account, "root_type"), "Expense"
		)
		self.assertEqual(
			frappe.db.get_value("Account", settings.settlement_gain_account, "root_type"), "Income"
		)

		# running it again changes nothing
		self.assertEqual(make_default_accounts(COMPANY)["created"], [])
		self.assertEqual(len(frappe.get_doc("Cheque Settings", COMPANY).currency_accounts), 1)

	def test_keeps_values_already_set(self):
		make_default_accounts(COMPANY)
		settings = frappe.get_doc("Cheque Settings", COMPANY)
		original = settings.currency_accounts[0].cheques_in_safe_account
		settings.currency_accounts[0].endorsed_liability_account = None
		settings.save()

		created = make_default_accounts(COMPANY)["created"]
		settings.reload()
		self.assertEqual(settings.currency_accounts[0].cheques_in_safe_account, original)
		self.assertTrue(settings.currency_accounts[0].endorsed_liability_account)
		self.assertEqual(created, [])  # the account existed already: reused, not duplicated

	def test_second_currency(self):
		make_default_accounts(COMPANY)
		pl = frappe.db.get_value("Cheque Settings", COMPANY, "bank_charges_account")
		created = make_default_accounts(COMPANY, "USD")["created"]

		settings = frappe.get_doc("Cheque Settings", COMPANY)
		usd = next(r for r in settings.currency_accounts if r.currency == "USD")
		for role in CURRENCY_ACCOUNT_ROLES:
			self.assertEqual(frappe.db.get_value("Account", usd.get(role), "account_currency"), "USD", role)
		self.assertEqual(sorted(created), sorted(usd.get(r) for r in CURRENCY_ACCOUNT_ROLES))
		self.assertEqual(settings.bank_charges_account, pl)
		self.assertEqual(len(settings.bank_accounts), 1)  # the INR bank only

	def groups(self):
		return frappe.get_all(
			"Account",
			filters={
				"company": COMPANY,
				"is_group": 1,
				"account_name": ("in", ("Cheques Receivable", "Cheques Payable")),
			},
			pluck="name",
		)
