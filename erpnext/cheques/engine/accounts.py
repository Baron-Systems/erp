# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Resolve the GL account for an account role from Cheque Settings.

Posting code never reads Cheque Settings directly; it asks this module, which
fails loudly with a message telling the user what to configure.
"""

import frappe
from frappe import _

from erpnext.cheques.constants import (
	BANK_ACCOUNT_ROLES,
	COMPANY_ACCOUNT_ROLES,
	CURRENCY_ACCOUNT_ROLES,
)


class ChequeAccountNotConfigured(frappe.ValidationError):
	pass


def get_settings(company: str):
	if not frappe.db.exists("Cheque Settings", company):
		frappe.throw(
			_("Cheque Settings are not configured for company {0}.").format(frappe.bold(company)),
			ChequeAccountNotConfigured,
		)
	return frappe.get_cached_doc("Cheque Settings", company)


def get_account(
	company: str,
	role: str,
	currency: str | None = None,
	bank_account: str | None = None,
) -> str:
	"""GL account configured for ``role``.

	- currency roles (A1, A5, A6, A7, L2) need ``currency``
	- bank roles (A2, L1) need ``bank_account`` (company Bank Account)
	- company roles (E1, E2, I1, G1) need nothing else
	"""
	settings = get_settings(company)
	label = _(frappe.get_meta("Cheque Settings").get_label(role) or "") or role

	if role in COMPANY_ACCOUNT_ROLES:
		account = settings.get(role)
		context = company

	elif role in CURRENCY_ACCOUNT_ROLES:
		if not currency:
			frappe.throw(_("Currency is required to resolve the cheque account {0}.").format(role))
		row = next((r for r in settings.currency_accounts if r.currency == currency), None)
		account = row.get(role) if row else None
		context = _("currency {0}").format(currency)
		label = _(frappe.get_meta("Cheque Settings Currency Account").get_label(role) or "") or role

	elif role in BANK_ACCOUNT_ROLES:
		if not bank_account:
			frappe.throw(_("Bank Account is required to resolve the cheque account {0}.").format(role))
		row = next((r for r in settings.bank_accounts if r.bank_account == bank_account), None)
		account = row.get(role) if row else None
		context = _("bank account {0}").format(bank_account)
		label = _(frappe.get_meta("Cheque Settings Bank Account").get_label(role) or "") or role

	else:
		frappe.throw(_("Unknown cheque account role {0}.").format(role))

	if not account:
		frappe.throw(
			_("Please set {0} for {1} in Cheque Settings of company {2}.").format(
				frappe.bold(label), context, frappe.bold(company)
			),
			ChequeAccountNotConfigured,
		)
	return account
