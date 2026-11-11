# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Test fixtures shared by every phase of the Cheques module."""

import frappe

from erpnext.cheques.doctype.cheque.cheque import engine_write

TEST_COMPANY = "_Test Company"
TEST_BANK = "_Test Cheque Bank"


def get_group(company: str, account_name: str) -> str:
	name = frappe.db.get_value("Account", {"company": company, "account_name": account_name, "is_group": 1})
	if not name:
		raise AssertionError(f"Group account {account_name} not found in {company}")
	return name


def make_account(company, account_name, parent_name, account_type=None, currency=None) -> str:
	abbr = frappe.get_cached_value("Company", company, "abbr")
	name = f"{account_name} - {abbr}"
	if frappe.db.exists("Account", name):
		return name
	doc = frappe.get_doc(
		{
			"doctype": "Account",
			"account_name": account_name,
			"parent_account": get_group(company, parent_name),
			"company": company,
			"account_type": account_type,
			"account_currency": currency or frappe.get_cached_value("Company", company, "default_currency"),
		}
	).insert(ignore_permissions=True)
	return doc.name


def make_cheque_accounts(company=TEST_COMPANY, currency=None, suffix="") -> frappe._dict:
	"""Create one account per cheque role. ``suffix`` allows a second currency set."""
	s = f" {suffix}" if suffix else ""
	return frappe._dict(
		cheques_in_safe_account=make_account(
			company, f"Cheques in Safe{s}", "Current Assets", currency=currency
		),
		under_collection_account=make_account(
			company, f"Cheques Under Collection{s}", "Current Assets", currency=currency
		),
		settlement_assets_account=make_account(
			company, f"Assets Acquired in Settlement{s}", "Current Assets", currency=currency
		),
		installments_receivable_account=make_account(
			company, f"Cheque Installments Receivable{s}", "Current Assets", "Receivable", currency=currency
		),
		endorsed_with_recourse_account=make_account(
			company, f"Endorsed Cheques With Recourse{s}", "Current Assets", currency=currency
		),
		notes_payable_account=make_account(
			company, f"Issued Cheques{s}", "Current Liabilities", currency=currency
		),
		endorsed_liability_account=make_account(
			company, f"Endorsed Cheques Liability{s}", "Current Liabilities", currency=currency
		),
	)


def make_pl_accounts(company=TEST_COMPANY) -> frappe._dict:
	return frappe._dict(
		bank_charges_account=make_account(company, "Cheque Bank Charges", "Indirect Expenses"),
		write_off_account=make_account(company, "Cheque Bad Debts", "Indirect Expenses"),
		returned_fee_income_account=make_account(company, "Returned Cheque Fee Income", "Indirect Income"),
		settlement_gain_account=make_account(company, "Debt Settlement Gain", "Indirect Income"),
	)


def make_company_bank_account(company=TEST_COMPANY, gl_account=None, account_name="_Test Cheque Account"):
	if not frappe.db.exists("Bank", TEST_BANK):
		frappe.get_doc({"doctype": "Bank", "bank_name": TEST_BANK}).insert(ignore_permissions=True)

	gl_account = gl_account or make_account(company, "_Test Cheque Bank GL", "Bank Accounts", "Bank")
	name = frappe.db.get_value("Bank Account", {"account": gl_account, "company": company})
	if name:
		return name
	return (
		frappe.get_doc(
			{
				"doctype": "Bank Account",
				"account_name": account_name,
				"bank": TEST_BANK,
				"account": gl_account,
				"company": company,
				"is_company_account": 1,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def make_cheque_settings(company=TEST_COMPANY, save=True):
	"""Fully configured settings for the company currency and one bank account."""
	currency = frappe.get_cached_value("Company", company, "default_currency")
	accounts = make_cheque_accounts(company)
	bank_account = make_company_bank_account(company)

	if frappe.db.exists("Cheque Settings", company):
		frappe.delete_doc("Cheque Settings", company, force=True, ignore_permissions=True)

	doc = frappe.get_doc(
		{
			"doctype": "Cheque Settings",
			"company": company,
			**make_pl_accounts(company),
			"currency_accounts": [
				{
					"currency": currency,
					"cheques_in_safe_account": accounts.cheques_in_safe_account,
					"settlement_assets_account": accounts.settlement_assets_account,
					"installments_receivable_account": accounts.installments_receivable_account,
					"endorsed_with_recourse_account": accounts.endorsed_with_recourse_account,
					"endorsed_liability_account": accounts.endorsed_liability_account,
				}
			],
			"bank_accounts": [
				{
					"bank_account": bank_account,
					"under_collection_account": accounts.under_collection_account,
					"notes_payable_account": accounts.notes_payable_account,
				}
			],
		}
	)
	if save:
		doc.insert(ignore_permissions=True)
	return doc


def make_test_cheque(**kwargs):
	"""Insert a Cheque the way the engine does (with the engine flag)."""
	values = {
		"doctype": "Cheque",
		"company": TEST_COMPANY,
		"direction": "Incoming",
		"cheque_no": "100001",
		"bank": TEST_BANK,
		"drawer_account_no": "ACC-1",
		"amount": 1000,
		"currency": "INR",
		"due_date": frappe.utils.add_days(frappe.utils.today(), 30),
		"status": "In Safe",
	}
	values.update(kwargs)
	if not frappe.db.exists("Bank", TEST_BANK):
		frappe.get_doc({"doctype": "Bank", "bank_name": TEST_BANK}).insert(ignore_permissions=True)
	doc = frappe.get_doc(values)
	with engine_write(doc):
		doc.insert(ignore_permissions=True)
	return doc


# ---------------------------------------------------------------------------
# Phase 1: incoming cheques
# ---------------------------------------------------------------------------
USD = "USD"


def make_incoming_fixtures(company=TEST_COMPANY) -> frappe._dict:
	"""Cheque Settings for the company currency and USD, with one bank account each.

	Returns the accounts by role, per currency: ``fx.INR.cheques_in_safe_account``.
	"""
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	settings = make_cheque_settings(company, save=False)
	base = make_cheque_accounts(company)
	base.bank_account = settings.bank_accounts[0].bank_account
	base.bank_gl = frappe.db.get_value("Bank Account", base.bank_account, "account")

	usd = make_cheque_accounts(company, USD, USD)
	usd.bank_gl = make_account(company, "_Test Cheque Bank GL USD", "Bank Accounts", "Bank", USD)
	usd.bank_account = make_company_bank_account(company, usd.bank_gl, "_Test Cheque Account USD")
	usd.cash = make_account(company, "_Test Cheque Cash USD", "Cash In Hand", "Cash", USD)

	settings.append(
		"currency_accounts",
		{
			"currency": USD,
			"cheques_in_safe_account": usd.cheques_in_safe_account,
			"settlement_assets_account": usd.settlement_assets_account,
			"installments_receivable_account": usd.installments_receivable_account,
			"endorsed_with_recourse_account": usd.endorsed_with_recourse_account,
			"endorsed_liability_account": usd.endorsed_liability_account,
		},
	)
	settings.append(
		"bank_accounts",
		{
			"bank_account": usd.bank_account,
			"under_collection_account": usd.under_collection_account,
			"notes_payable_account": usd.notes_payable_account,
		},
	)
	settings.cost_center = frappe.get_cached_value("Company", company, "cost_center")
	settings.insert(ignore_permissions=True)
	frappe.clear_document_cache("Cheque Settings", company)

	return frappe._dict(
		{
			company_currency: base,
			USD: usd,
			"settings": settings,
			"pl": make_pl_accounts(company),
		}
	)
