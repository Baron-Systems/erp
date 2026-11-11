# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document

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
	BANK_ACCOUNT_ROLES,
	COMPANY_ACCOUNT_ROLES,
	CURRENCY_ACCOUNT_ROLES,
)

# account types that must never be used as a cheque clearing account
_LEDGER_TYPES = ("Receivable", "Payable", "Bank", "Cash", "Stock")

# role -> (root_type, required_account_type, forbidden_account_types)
ACCOUNT_RULES: dict[str, tuple[str, str | None, tuple[str, ...]]] = {
	ACC_IN_SAFE: ("Asset", None, _LEDGER_TYPES),
	ACC_UNDER_COLLECTION: ("Asset", None, _LEDGER_TYPES),
	ACC_SETTLEMENT_ASSETS: ("Asset", None, ("Receivable", "Payable", "Bank", "Cash")),
	ACC_INSTALLMENTS_RECEIVABLE: ("Asset", "Receivable", ()),
	ACC_ENDORSED_WR_ASSET: ("Asset", None, _LEDGER_TYPES),
	ACC_NOTES_PAYABLE: ("Liability", None, _LEDGER_TYPES),
	ACC_ENDORSED_WR_LIABILITY: ("Liability", None, _LEDGER_TYPES),
	ACC_BANK_CHARGES: ("Expense", None, ()),
	ACC_WRITE_OFF: ("Expense", None, ()),
	ACC_RETURNED_FEE_INCOME: ("Income", None, ()),
	ACC_SETTLEMENT_GAIN: ("Income", None, ()),
}


class ChequeSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.cheques.doctype.cheque_settings_bank_account.cheque_settings_bank_account import (
			ChequeSettingsBankAccount,
		)
		from erpnext.cheques.doctype.cheque_settings_currency_account.cheque_settings_currency_account import (
			ChequeSettingsCurrencyAccount,
		)

		bank_accounts: DF.Table[ChequeSettingsBankAccount]
		bank_charges_account: DF.Link | None
		clearing_days: DF.Int
		company: DF.Link
		cost_center: DF.Link | None
		currency_accounts: DF.Table[ChequeSettingsCurrencyAccount]
		default_endorsement_type: DF.Literal["With Recourse", "Without Recourse"]
		deposit_before_due_date: DF.Literal["Allow", "Warn", "Block"]
		endorsement_confirmation_days: DF.Int
		reminder_days: DF.Int
		returned_cheques_action: DF.Literal["Warn", "Block"]
		returned_cheques_limit: DF.Int
		returned_fee_income_account: DF.Link | None
		settlement_gain_account: DF.Link | None
		write_off_account: DF.Link | None
	# end: auto-generated types

	def validate(self):
		self.company_currency = frappe.get_cached_value("Company", self.company, "default_currency")
		self.validate_cost_center()
		self.validate_company_accounts()
		self.validate_currency_accounts()
		self.validate_bank_accounts()
		self.validate_clearing_accounts_are_distinct()

	# ------------------------------------------------------------------
	def validate_cost_center(self):
		if not self.cost_center:
			return
		company, is_group = frappe.get_cached_value("Cost Center", self.cost_center, ["company", "is_group"])
		if company != self.company or is_group:
			frappe.throw(
				_("Cost Center {0} must be a non-group cost center of company {1}.").format(
					frappe.bold(self.cost_center), frappe.bold(self.company)
				)
			)

	def validate_company_accounts(self):
		for role in COMPANY_ACCOUNT_ROLES:
			if self.get(role):
				self.validate_account(self.get(role), role, self.company_currency, self.meta.get_label(role))

	def validate_currency_accounts(self):
		seen = set()
		for row in self.currency_accounts:
			if row.currency in seen:
				frappe.throw(
					_("Row #{0}: Currency {1} is added more than once.").format(
						row.idx, frappe.bold(row.currency)
					)
				)
			seen.add(row.currency)
			meta = frappe.get_meta(row.doctype)
			for role in CURRENCY_ACCOUNT_ROLES:
				if row.get(role):
					self.validate_account(
						row.get(role),
						role,
						row.currency,
						_("Row #{0}: {1}").format(row.idx, _(meta.get_label(role))),
					)

	def validate_bank_accounts(self):
		seen = set()
		for row in self.bank_accounts:
			if row.bank_account in seen:
				frappe.throw(
					_("Row #{0}: Bank Account {1} is added more than once.").format(
						row.idx, frappe.bold(row.bank_account)
					)
				)
			seen.add(row.bank_account)

			bank = frappe.db.get_value(
				"Bank Account",
				row.bank_account,
				["company", "is_company_account", "account", "disabled"],
				as_dict=True,
			)
			if not bank or not bank.is_company_account or bank.company != self.company or bank.disabled:
				frappe.throw(
					_("Row #{0}: {1} must be an enabled company bank account of {2}.").format(
						row.idx, frappe.bold(row.bank_account), frappe.bold(self.company)
					)
				)
			if not bank.account:
				frappe.throw(
					_("Row #{0}: Set the Company Account (GL) on Bank Account {1}.").format(
						row.idx, frappe.bold(row.bank_account)
					)
				)
			row.currency = frappe.get_cached_value("Account", bank.account, "account_currency")

			meta = frappe.get_meta(row.doctype)
			for role in BANK_ACCOUNT_ROLES:
				if row.get(role):
					if row.get(role) == bank.account:
						frappe.throw(
							_("Row #{0}: {1} cannot be the bank's own GL account.").format(
								row.idx, _(meta.get_label(role))
							)
						)
					self.validate_account(
						row.get(role),
						role,
						row.currency,
						_("Row #{0}: {1}").format(row.idx, _(meta.get_label(role))),
					)

	def validate_clearing_accounts_are_distinct(self):
		"""A GL account may serve one role only, otherwise balances of different
		cheque states would mix and the status/GL invariant could not be checked."""
		used: dict[str, str] = {}

		def register(account, role):
			if not account:
				return
			if used.setdefault(account, role) != role:
				frappe.throw(
					_(
						"Account {0} is used for both {1} and {2}. Each cheque role needs its own account."
					).format(
						frappe.bold(account),
						frappe.bold(_(self.get_role_label(used[account]))),
						frappe.bold(_(self.get_role_label(role))),
					)
				)

		for row in self.currency_accounts:
			for role in CURRENCY_ACCOUNT_ROLES:
				register(row.get(role), role)
		for row in self.bank_accounts:
			for role in BANK_ACCOUNT_ROLES:
				register(row.get(role), role)

	# ------------------------------------------------------------------
	def validate_account(self, account: str, role: str, currency: str, label: str):
		root_type, required_type, forbidden_types = ACCOUNT_RULES[role]
		acc = frappe.get_cached_value(
			"Account",
			account,
			["company", "is_group", "disabled", "root_type", "account_type", "account_currency"],
			as_dict=True,
		)
		if not acc:
			frappe.throw(_("{0}: Account {1} does not exist.").format(label, frappe.bold(account)))

		errors = []
		if acc.company != self.company:
			errors.append(_("belongs to company {0}").format(acc.company))
		if acc.is_group:
			errors.append(_("is a group account"))
		if acc.disabled:
			errors.append(_("is disabled"))
		if acc.root_type != root_type:
			errors.append(_("must have Root Type {0}").format(_(root_type)))
		if required_type and acc.account_type != required_type:
			errors.append(_("must have Account Type {0}").format(_(required_type)))
		if acc.account_type in forbidden_types:
			errors.append(_("cannot have Account Type {0}").format(_(acc.account_type)))
		if acc.account_currency != currency:
			errors.append(_("must be in currency {0}").format(currency))

		if errors:
			frappe.throw(
				_("{0}: Account {1} {2}.").format(label, frappe.bold(account), ", ".join(errors)),
				title=_("Invalid Cheque Account"),
			)

	def get_role_label(self, role: str) -> str:
		for dt in ("Cheque Settings Currency Account", "Cheque Settings Bank Account", "Cheque Settings"):
			label = frappe.get_meta(dt).get_label(role)
			if label and label != role:
				return label
		return role
