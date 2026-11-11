# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Idempotent setup of the Cheques module.

Called from the patch ``erpnext.patches.v16_0.setup_cheques_module`` on existing
sites and from ``after_install`` on new sites (patches are only marked as done
on a fresh install, never executed).
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from erpnext.cheques.constants import (
	CHEQUE_DIMENSION_DOCTYPE,
	CHEQUE_DIMENSION_FIELD,
	CHEQUE_ROLES,
	JE_REFERENCE_NAME_FIELD,
	JE_REFERENCE_TYPE_FIELD,
)

# Default return reasons used by banks in Palestine (editable master data)
DEFAULT_RETURN_REASONS = (
	"عدم كفاية الرصيد",
	"الحساب مغلق",
	"الحساب محجوز",
	"توقيع غير مطابق",
	"إيقاف صرف بأمر الساحب",
	"تقديم الشيك قبل تاريخ استحقاقه",
	"شيك منتهي الصلاحية",
	"كشط أو تعديل في الشيك",
	"عدم تطابق المبلغ رقماً وكتابة",
	"تظهير غير صحيح",
	"سبب آخر",
)

# Doctypes on which the cheque dimension stays visible (read only). Everywhere
# else it is hidden: users must never pick a cheque on an invoice or a manual JE.
DIMENSION_VISIBLE_DOCTYPES = ("Journal Entry Account", "GL Entry", "Payment Ledger Entry")


def setup_cheques():
	create_roles()
	create_return_reasons()
	create_journal_entry_fields()
	create_cheque_dimension()
	create_cheque_print_formats()


def after_install():
	setup_cheques()


def create_cheque_print_formats():
	from erpnext.cheques.print_format import make_all_cheque_print_formats

	make_all_cheque_print_formats()


def create_roles():
	for role in CHEQUE_ROLES:
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
				ignore_permissions=True
			)


def create_return_reasons():
	for reason in DEFAULT_RETURN_REASONS:
		if not frappe.db.exists("Cheque Return Reason", reason):
			frappe.get_doc({"doctype": "Cheque Return Reason", "reason_name": reason}).insert(
				ignore_permissions=True
			)


def get_journal_entry_custom_fields():
	return {
		"Journal Entry": [
			{
				"fieldname": "cheque_reference_section",
				"fieldtype": "Section Break",
				"label": "Cheque Reference",
				"insert_after": "user_remark",
				"collapsible": 1,
				"depends_on": f"eval:doc.{JE_REFERENCE_NAME_FIELD}",
			},
			{
				"fieldname": JE_REFERENCE_TYPE_FIELD,
				"fieldtype": "Link",
				"label": "Cheque Document Type",
				"options": "DocType",
				"insert_after": "cheque_reference_section",
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
			},
			{
				"fieldname": JE_REFERENCE_NAME_FIELD,
				"fieldtype": "Dynamic Link",
				"label": "Cheque Document",
				"options": JE_REFERENCE_TYPE_FIELD,
				"insert_after": JE_REFERENCE_TYPE_FIELD,
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"search_index": 1,
			},
		]
	}


def create_journal_entry_fields():
	create_custom_fields(get_journal_entry_custom_fields(), ignore_validate=True, update=True)


def create_cheque_dimension():
	from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
		get_doctypes_with_dimensions,
		make_dimension_in_accounting_doctypes,
	)

	name = frappe.db.get_value("Accounting Dimension", {"document_type": CHEQUE_DIMENSION_DOCTYPE})
	if name:
		dimension = frappe.get_doc("Accounting Dimension", name)
	else:
		dimension = frappe.get_doc(
			{
				"doctype": "Accounting Dimension",
				"document_type": CHEQUE_DIMENSION_DOCTYPE,
				"label": CHEQUE_DIMENSION_DOCTYPE,
				"fieldname": CHEQUE_DIMENSION_FIELD,
			}
		).insert(ignore_permissions=True)

	if dimension.fieldname != CHEQUE_DIMENSION_FIELD:
		frappe.throw(
			f"Accounting Dimension {dimension.name} uses fieldname {dimension.fieldname}, "
			f"expected {CHEQUE_DIMENSION_FIELD}."
		)

	# on_update only enqueues the field creation; create the fields now so the
	# module is usable as soon as the migration finishes. The function skips
	# doctypes that already have the field, so the queued job becomes a no-op.
	make_dimension_in_accounting_doctypes(dimension)
	set_dimension_field_visibility(get_doctypes_with_dimensions())


def set_dimension_field_visibility(doctypes):
	for doctype in doctypes:
		name = frappe.db.get_value("Custom Field", {"dt": doctype, "fieldname": CHEQUE_DIMENSION_FIELD})
		if not name:
			continue
		if doctype in DIMENSION_VISIBLE_DOCTYPES:
			values = {"hidden": 0, "read_only": 1, "no_copy": 0}
		else:
			values = {"hidden": 1, "read_only": 1}
		frappe.db.set_value("Custom Field", name, values, update_modified=False)
		frappe.clear_cache(doctype=doctype)
