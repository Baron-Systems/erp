# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Default cheque accounts and Cheque Settings for a company, in one currency.

Adds the cheque accounts to the company's existing chart of accounts (next to
the receivables, payables and indirect income / expense groups it already has)
and fills the blank fields of Cheque Settings with them. Idempotent: an account
that exists (by name) is reused, and a field that is already set is never
changed, so running it again only completes what is missing.

Per-bank accounts (cheques under collection, issued cheques) are created for the
enabled company Bank Accounts whose GL account is in the currency.
"""

import math

import frappe
from frappe import _
from frappe.utils import cint

from erpnext.cheques.constants import (
	ACC_BANK_CHARGES,
	ACC_ENDORSED_WR_ASSET,
	ACC_ENDORSED_WR_LIABILITY,
	ACC_IN_SAFE,
	ACC_INSTALLMENTS_RECEIVABLE,
	ACC_NOTES_PAYABLE,
	ACC_RETURNED_FEE_INCOME,
	ACC_SETTLEMENT_ASSETS,
	ACC_SETTLEMENT_GAIN,
	ACC_UNDER_COLLECTION,
	ACC_WRITE_OFF,
)

# role -> (English name, Arabic name, account type)
NAMES = {
	"receivable_group": ("Cheques Receivable", "أوراق القبض (الشيكات)", None),
	"payable_group": ("Cheques Payable", "أوراق الدفع (الشيكات)", None),
	ACC_IN_SAFE: ("Cheques in Safe", "شيكات في الخزنة", None),
	ACC_ENDORSED_WR_ASSET: ("Endorsed Cheques With Recourse", "شيكات مظهرة مع حق الرجوع", None),
	ACC_SETTLEMENT_ASSETS: ("Assets Acquired in Debt Settlement", "أصول مستلمة تسوية ديون", None),
	ACC_INSTALLMENTS_RECEIVABLE: ("Cheque Installments Receivable", "ذمم أقساط الشيكات", "Receivable"),
	ACC_ENDORSED_WR_LIABILITY: ("Endorsed Cheques Liability", "التزام الشيكات المظهرة", None),
	ACC_UNDER_COLLECTION: ("Cheques Under Collection", "شيكات برسم التحصيل", None),
	ACC_NOTES_PAYABLE: ("Issued Cheques", "شيكات صادرة", None),
	ACC_BANK_CHARGES: ("Cheque Bank Charges", "عمولات بنكية على الشيكات", None),
	ACC_WRITE_OFF: ("Cheque Bad Debts and Settlement Losses", "ديون معدومة وخسائر تسوية الشيكات", None),
	ACC_RETURNED_FEE_INCOME: (
		"Returned Cheque Fees Recovered",
		"إيراد استرداد عمولات الشيكات الراجعة",
		None,
	),
	ACC_SETTLEMENT_GAIN: ("Debt Settlement Gains", "أرباح تسوية الديون", None),
}


@frappe.whitelist()
def make_default_accounts(company: str, currency: str | None = None) -> dict:
	"""Create the cheque accounts of ``currency`` (default: company currency) and
	complete Cheque Settings. Returns the accounts created and the settings name."""
	frappe.has_permission("Account", "create", throw=True)
	frappe.has_permission(
		"Cheque Settings", "write" if frappe.db.exists("Cheque Settings", company) else "create", throw=True
	)
	return DefaultAccounts(company, currency).run()


class DefaultAccounts:
	def __init__(self, company: str, currency: str | None = None):
		self.company = company
		self.company_doc = frappe.get_cached_doc("Company", company)
		self.company_currency = self.company_doc.default_currency
		self.currency = currency or self.company_currency
		self.arabic = self.chart_is_arabic()
		self.numbered = bool(
			frappe.db.exists("Account", {"company": company, "account_number": ("is", "set")})
		)
		self.created: list[str] = []

	# ------------------------------------------------------------------
	def run(self) -> dict:
		settings = self.get_settings()
		foreign = self.currency != self.company_currency

		# balance sheet accounts, in the currency
		receivables = self.parent_of(self.company_doc.default_receivable_account)
		payables = self.parent_of(self.company_doc.default_payable_account)
		current_assets = self.parent_of(receivables) or self.root("Asset")
		current_liabilities = self.parent_of(payables) or self.root("Liability")

		row = next((r for r in settings.currency_accounts if r.currency == self.currency), None)
		if not row:
			row = settings.append("currency_accounts", {"currency": self.currency})

		cheque_assets = None
		for role in (ACC_IN_SAFE, ACC_ENDORSED_WR_ASSET, ACC_SETTLEMENT_ASSETS):
			if not row.get(role):
				cheque_assets = cheque_assets or self.account("receivable_group", current_assets, group=True)
				row.set(role, self.account(role, cheque_assets))
		if not row.get(ACC_INSTALLMENTS_RECEIVABLE):
			row.set(
				ACC_INSTALLMENTS_RECEIVABLE,
				self.account(ACC_INSTALLMENTS_RECEIVABLE, receivables or current_assets),
			)

		cheque_liabilities = None
		if not row.get(ACC_ENDORSED_WR_LIABILITY):
			cheque_liabilities = self.account("payable_group", current_liabilities, group=True)
			row.set(ACC_ENDORSED_WR_LIABILITY, self.account(ACC_ENDORSED_WR_LIABILITY, cheque_liabilities))

		# per company bank account in the currency
		for bank in self.get_bank_accounts():
			bank_row = next((r for r in settings.bank_accounts if r.bank_account == bank.name), None)
			if not bank_row:
				bank_row = settings.append("bank_accounts", {"bank_account": bank.name})
			label = frappe.db.get_value("Account", bank.account, "account_name")
			if not bank_row.get(ACC_UNDER_COLLECTION):
				cheque_assets = cheque_assets or self.account("receivable_group", current_assets, group=True)
				bank_row.set(
					ACC_UNDER_COLLECTION, self.account(ACC_UNDER_COLLECTION, cheque_assets, suffix=label)
				)
			if not bank_row.get(ACC_NOTES_PAYABLE):
				cheque_liabilities = cheque_liabilities or self.account(
					"payable_group", current_liabilities, group=True
				)
				bank_row.set(
					ACC_NOTES_PAYABLE, self.account(ACC_NOTES_PAYABLE, cheque_liabilities, suffix=label)
				)

		# profit and loss accounts, always in the company currency
		if not foreign:
			expenses = self.indirect_group("Expense")
			income = self.indirect_group("Income")
			for role, parent in (
				(ACC_BANK_CHARGES, expenses),
				(ACC_WRITE_OFF, expenses),
				(ACC_RETURNED_FEE_INCOME, income),
				(ACC_SETTLEMENT_GAIN, income),
			):
				if not settings.get(role):
					settings.set(role, self.account(role, parent))

		if not settings.cost_center:
			settings.cost_center = self.company_doc.cost_center

		settings.save()
		return {"settings": settings.name, "created": self.created}

	def get_settings(self):
		if frappe.db.exists("Cheque Settings", self.company):
			return frappe.get_doc("Cheque Settings", self.company)
		return frappe.new_doc("Cheque Settings", company=self.company)

	def get_bank_accounts(self) -> list:
		Bank = frappe.qb.DocType("Bank Account")
		Account = frappe.qb.DocType("Account")
		return (
			frappe.qb.from_(Bank)
			.join(Account)
			.on(Account.name == Bank.account)
			.select(Bank.name, Bank.account)
			.where(
				(Bank.company == self.company)
				& (Bank.is_company_account == 1)
				& (Bank.disabled == 0)
				& (Account.account_currency == self.currency)
			)
			.orderby(Bank.name)
			.run(as_dict=True)
		)

	# ------------------------------------------------------------------
	# chart of accounts
	# ------------------------------------------------------------------
	def parent_of(self, account: str | None) -> str | None:
		return frappe.db.get_value("Account", account, "parent_account") if account else None

	def chart_is_arabic(self) -> bool:
		"""Name the new accounts like the chart they join (or in the user's language)."""
		name = frappe.db.get_value("Account", self.company_doc.default_receivable_account, "account_name")
		if name:
			return any("\u0600" <= ch <= "\u06ff" for ch in name)
		return (frappe.local.lang or "").startswith("ar")

	def root(self, root_type: str) -> str:
		return frappe.db.get_value(
			"Account",
			{
				"company": self.company,
				"root_type": root_type,
				"is_group": 1,
				"parent_account": ("is", "not set"),
			},
			"name",
		)

	def indirect_group(self, root_type: str) -> str:
		"""Indirect income / expenses group of the chart (falls back to the root)."""
		account_type = "Indirect Income" if root_type == "Income" else "Indirect Expense"
		for account in (
			frappe.db.get_value(
				"Account", {"company": self.company, "account_type": account_type, "is_group": 0}, "name"
			),
			self.company_doc.round_off_account if root_type == "Expense" else None,
			self.company_doc.exchange_gain_loss_account if root_type == "Expense" else None,
		):
			parent = self.parent_of(account)
			if parent and frappe.db.get_value("Account", parent, "root_type") == root_type:
				return parent
		group = frappe.db.get_value(
			"Account", {"company": self.company, "account_type": account_type, "is_group": 1}, "name"
		)
		return group or self.root(root_type)

	def account(self, role: str, parent: str, group: bool = False, suffix: str | None = None) -> str:
		english, arabic, account_type = NAMES[role]
		name = arabic if self.arabic else english
		if suffix:
			name = f"{name} - {suffix}"
		if not group and self.currency != self.company_currency and not self.is_pl(parent):
			name = f"{name} ({self.currency})"

		existing = frappe.db.get_value("Account", {"company": self.company, "account_name": name}, "name")
		if existing:
			return existing

		doc = frappe.get_doc(
			{
				"doctype": "Account",
				"company": self.company,
				"account_name": name,
				"parent_account": parent,
				"is_group": cint(group),
				"account_type": account_type or "",
				"account_number": self.next_number(parent),
			}
		)
		if not group and not self.is_pl(parent):
			doc.account_currency = self.currency
		doc.insert()
		self.created.append(doc.name)
		return doc.name

	def is_pl(self, parent: str) -> bool:
		return frappe.db.get_value("Account", parent, "report_type") == "Profit and Loss"

	def next_number(self, parent: str) -> str | None:
		"""Next free account number below ``parent`` in a numbered chart.

		Children of a new group are numbered group + 1, + 2, ...; other accounts
		continue the siblings' sequence and step (1, 10, 100)."""
		if not self.numbered:
			return None
		parent_number = frappe.db.get_value("Account", parent, "account_number")
		siblings = [
			int(n)
			for n in frappe.get_all(
				"Account",
				filters={"company": self.company, "parent_account": parent},
				pluck="account_number",
			)
			if n and str(n).isdigit()
		]
		if siblings:
			step = 1
			for candidate in (100, 10):
				if all(n % candidate == 0 for n in siblings):
					step = candidate
					break
			number = max(siblings) + step
			number = math.ceil(number / step) * step
		elif parent_number and str(parent_number).isdigit():
			step = 1
			number = int(parent_number) + 1
		else:
			return None

		used = set(
			frappe.get_all(
				"Account",
				filters={"company": self.company, "account_number": ("is", "set")},
				pluck="account_number",
			)
		)
		while str(number) in used:
			number += step
		return str(number)
