# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Phase 0: module setup (patch / after_install) and the Journal Entry guard."""

import frappe

from erpnext.accounts.doctype.journal_entry.test_journal_entry import make_journal_entry
from erpnext.cheques.constants import (
	CHEQUE_DIMENSION_FIELD,
	CHEQUE_ROLES,
	ENGINE_FLAG,
	JE_REFERENCE_NAME_FIELD,
	JE_REFERENCE_TYPE_FIELD,
)
from erpnext.cheques.journal_entry_guard import ChequeJournalEntryProtected
from erpnext.cheques.setup import DEFAULT_RETURN_REASONS, setup_cheques
from erpnext.cheques.tests.utils import make_test_cheque
from erpnext.tests.utils import ERPNextTestSuite


class TestChequesSetup(ERPNextTestSuite):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		# idempotent: running it again must not fail or duplicate anything
		setup_cheques()

	def test_setup_is_idempotent(self):
		setup_cheques()
		self.assertEqual(frappe.db.count("Accounting Dimension", {"document_type": "Cheque"}), 1)

	def test_roles_and_return_reasons(self):
		for role in CHEQUE_ROLES:
			self.assertTrue(frappe.db.exists("Role", role))
		for reason in DEFAULT_RETURN_REASONS:
			self.assertTrue(frappe.db.exists("Cheque Return Reason", reason))

	def test_journal_entry_reference_fields(self):
		meta = frappe.get_meta("Journal Entry", cached=False)
		ref_type = meta.get_field(JE_REFERENCE_TYPE_FIELD)
		ref_name = meta.get_field(JE_REFERENCE_NAME_FIELD)
		self.assertEqual(ref_type.fieldtype, "Link")
		self.assertEqual(ref_name.fieldtype, "Dynamic Link")
		self.assertTrue(ref_type.read_only and ref_type.no_copy)
		self.assertTrue(ref_name.read_only and ref_name.no_copy)

	def test_accounting_dimension(self):
		fieldname = frappe.db.get_value("Accounting Dimension", {"document_type": "Cheque"}, "fieldname")
		self.assertEqual(fieldname, CHEQUE_DIMENSION_FIELD)

		for doctype in ("Journal Entry Account", "GL Entry", "Payment Ledger Entry"):
			field = frappe.get_meta(doctype, cached=False).get_field(CHEQUE_DIMENSION_FIELD)
			self.assertIsNotNone(field, doctype)
			self.assertEqual(field.options, "Cheque")
			self.assertFalse(field.hidden, doctype)

		self.assertTrue(frappe.get_meta("Journal Entry Account").get_field(CHEQUE_DIMENSION_FIELD).read_only)
		for doctype in ("Sales Invoice", "Sales Invoice Item", "Purchase Invoice", "Payment Entry"):
			field = frappe.get_meta(doctype, cached=False).get_field(CHEQUE_DIMENSION_FIELD)
			self.assertIsNotNone(field, doctype)
			self.assertTrue(field.hidden, f"Cheque dimension must be hidden on {doctype}")


class TestJournalEntryGuard(ERPNextTestSuite):
	def make_je(self, cheque=None, reference=None, engine=False, submit=True):
		je = make_journal_entry("_Test Bank - _TC", "_Test Cash - _TC", 100, save=False)
		if cheque:
			for row in je.accounts:
				row.set(CHEQUE_DIMENSION_FIELD, cheque)
		if reference:
			je.set(JE_REFERENCE_TYPE_FIELD, "Cheque")
			je.set(JE_REFERENCE_NAME_FIELD, reference)
		if engine:
			je.flags[ENGINE_FLAG] = True
		je.insert()
		if submit:
			je.submit()
		return je

	def test_normal_journal_entry_is_not_affected(self):
		je = self.make_je()
		je.cancel()

	def test_manual_journal_with_cheque_dimension_is_blocked(self):
		cheque = make_test_cheque(cheque_no="600001")
		self.assertRaises(ChequeJournalEntryProtected, self.make_je, cheque=cheque.name)

	def test_manual_journal_with_cheque_reference_is_blocked(self):
		cheque = make_test_cheque(cheque_no="600002")
		self.assertRaises(ChequeJournalEntryProtected, self.make_je, reference=cheque.name)

	def test_engine_journal_is_protected_after_submit(self):
		cheque = make_test_cheque(cheque_no="600003")
		je = self.make_je(cheque=cheque.name, reference=cheque.name, engine=True)

		gl_dims = frappe.get_all(
			"GL Entry", {"voucher_no": je.name, "is_cancelled": 0}, pluck=CHEQUE_DIMENSION_FIELD
		)
		self.assertEqual(set(gl_dims), {cheque.name}, "cheque dimension must reach the General Ledger")

		manual = frappe.get_doc("Journal Entry", je.name)
		self.assertRaises(ChequeJournalEntryProtected, manual.cancel)

		manual.reload()
		manual.accounts[0].set(CHEQUE_DIMENSION_FIELD, None)
		# blocked by our guard, or by Frappe's update-after-submit check when the
		# dimension is not editable after submit; either way the change must fail
		self.assertRaises(frappe.ValidationError, manual.save)
		self.assertEqual(
			frappe.db.get_value("Journal Entry Account", manual.accounts[0].name, CHEQUE_DIMENSION_FIELD),
			cheque.name,
		)

		engine = frappe.get_doc("Journal Entry", je.name)
		engine.flags[ENGINE_FLAG] = True
		engine.cancel()
		self.assertEqual(engine.docstatus, 2)

		# amending a cancelled engine journal is a manual journal with the cheque dimension
		amended = frappe.copy_doc(engine)
		amended.amended_from = engine.name
		amended.docstatus = 0
		self.assertRaises(ChequeJournalEntryProtected, amended.insert)

	def test_engine_journal_cannot_be_deleted_manually(self):
		cheque = make_test_cheque(cheque_no="600004")
		je = self.make_je(cheque=cheque.name, reference=cheque.name, engine=True, submit=False)
		self.assertRaises(ChequeJournalEntryProtected, frappe.delete_doc, "Journal Entry", je.name)
