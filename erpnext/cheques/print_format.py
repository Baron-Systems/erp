# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Print issued cheques from ERPNext's Cheque Print Template.

ERPNext builds a print format for Payment Entry from each template. The Cheques
module builds a second one, ``<template> - Cheque``, for the Cheque document,
using the same positions. It is refreshed whenever the template is saved.
"""

import frappe
from frappe import _

PRINT_FORMAT_SUFFIX = " - Cheque"

_HTML = """
<style>
	.print-format {{ padding: 0px; }}
	@media screen {{ .print-format {{ padding: 0in; }} }}
	.cheque-field {{ position: absolute; white-space: nowrap; }}
</style>
<div style="position: relative; top:{start}cm">
	<div style="width:{width}cm; height:{height}cm;">
		{acc_pay}
		<span class="cheque-field" style="top:{date_top}cm; left:{date_left}cm;">
			{{{{ frappe.utils.formatdate(doc.due_date) or '' }}}}
		</span>
		<span class="cheque-field" style="top:{acc_no_top}cm; left:{acc_no_left}cm; min-width: 6cm;">
			{{{{ doc.drawer_account_no or '' }}}}
		</span>
		<span class="cheque-field" style="top:{payee_top}cm; left:{payee_left}cm; min-width: 6cm;">
			{{{{ doc.party_name or '' }}}}
		</span>
		<span style="position: absolute; top:{words_top}cm; left:{words_left}cm; display: block;
			width: {words_width}cm; line-height:{words_spacing}cm; word-wrap: break-word;">
			{{{{ doc.amount_in_words or '' }}}}
		</span>
		<span class="cheque-field" style="top:{figures_top}cm; left:{figures_left}cm; min-width: 4cm;">
			{{{{ doc.get_formatted("amount") }}}}
		</span>
		<span class="cheque-field" style="top:{sign_top}cm; left:{sign_left}cm; min-width: 6cm;">
			{{{{ doc.company }}}}
		</span>
	</div>
</div>
"""


def get_print_format_name(template_name: str) -> str:
	return f"{template_name}{PRINT_FORMAT_SUFFIX}"


def make_cheque_print_format(template_name: str):
	"""Create or refresh the Cheque print format of a Cheque Print Template."""
	template = frappe.get_doc("Cheque Print Template", template_name)
	name = get_print_format_name(template_name)
	if frappe.db.exists("Print Format", name):
		print_format = frappe.get_doc("Print Format", name)
	else:
		print_format = frappe.new_doc("Print Format")
		print_format.update(
			{
				"name": name,
				"doc_type": "Cheque",
				"module": "Cheques",
				"standard": "No",
				"custom_format": 1,
				"print_format_type": "Jinja",
			}
		)

	acc_pay = ""
	if template.is_account_payable:
		acc_pay = (
			f'<span class="cheque-field" style="top:{template.acc_pay_dist_from_top_edge}cm; '
			f"left:{template.acc_pay_dist_from_left_edge}cm; border-bottom: solid 1px; "
			f'border-top: solid 1px; width: 2cm; text-align: center;">'
			f"{frappe.utils.escape_html(template.message_to_show or _('Account Pay Only'))}</span>"
		)

	print_format.html = _HTML.format(
		start=template.starting_position_from_top_edge if template.cheque_size == "A4" else 0.0,
		width=template.cheque_width,
		height=template.cheque_height,
		acc_pay=acc_pay,
		date_top=template.date_dist_from_top_edge,
		date_left=template.date_dist_from_left_edge,
		acc_no_top=template.acc_no_dist_from_top_edge,
		acc_no_left=template.acc_no_dist_from_left_edge,
		payee_top=template.payer_name_from_top_edge,
		payee_left=template.payer_name_from_left_edge,
		words_top=template.amt_in_words_from_top_edge,
		words_left=template.amt_in_words_from_left_edge,
		words_width=template.amt_in_word_width,
		words_spacing=template.amt_in_words_line_spacing,
		figures_top=template.amt_in_figures_from_top_edge,
		figures_left=template.amt_in_figures_from_left_edge,
		sign_top=template.signatory_from_top_edge,
		sign_left=template.signatory_from_left_edge,
	)
	print_format.flags.ignore_permissions = True
	print_format.save()
	return print_format


def on_cheque_print_template_update(doc, method=None):
	make_cheque_print_format(doc.name)


def on_cheque_print_template_trash(doc, method=None):
	frappe.delete_doc_if_exists("Print Format", get_print_format_name(doc.name))


def make_all_cheque_print_formats():
	for name in frappe.get_all("Cheque Print Template", pluck="name"):
		make_cheque_print_format(name)
