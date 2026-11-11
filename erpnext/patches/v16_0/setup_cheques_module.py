# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe

from erpnext.cheques.setup import setup_cheques

CHEQUE_DOCTYPES = (
	"cheque_settings_currency_account",
	"cheque_settings_bank_account",
	"cheque_settings",
	"cheque_return_reason",
	"cheque_history",
	"cheque",
	"cheque_entry_item",
	"cheque_entry_reference",
	"cheque_entry",
	"cheque_operation_item",
	"cheque_operation",
	"cheque_installment_plan_cheque",
	"cheque_installment",
	"cheque_installment_plan",
	"cheque_installment_payment",
	"cheque_installment_closure_item",
	"cheque_installment_closure",
)


def execute():
	# The module map is built from cache when the site connects, before migrate
	# clears the cache, so a module added to modules.txt is unknown during the first
	# migration and its doctypes are skipped by the model sync. Rebuild the map and
	# load the doctypes explicitly so the first migration succeeds.
	frappe.cache.delete_value("app_modules")
	frappe.client_cache.delete_value("installed_app_modules")
	frappe.setup_module_map()
	for doctype in CHEQUE_DOCTYPES:
		frappe.reload_doc("cheques", "doctype", doctype)

	setup_cheques()
