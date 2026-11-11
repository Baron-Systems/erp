# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe

from erpnext.cheques.constants import ENGINE_FLAG
from erpnext.cheques.doctype.cheque.cheque import (
	ChequeModificationNotAllowed,
	DuplicateCheque,
	engine_write,
)
from erpnext.cheques.tests.utils import TEST_BANK, make_test_cheque
from erpnext.tests.utils import ERPNextTestSuite


class TestCheque(ERPNextTestSuite):
	def test_direct_creation_is_blocked(self):
		doc = frappe.get_doc(
			{
				"doctype": "Cheque",
				"company": "_Test Company",
				"direction": "Incoming",
				"cheque_no": "X-1",
				"amount": 10,
				"currency": "INR",
				"due_date": frappe.utils.today(),
				"status": "In Safe",
			}
		)
		self.assertRaises(ChequeModificationNotAllowed, doc.insert, ignore_permissions=True)

	def test_engine_creation_and_blocked_edit_and_delete(self):
		cheque = make_test_cheque(cheque_no="200001")
		self.assertTrue(cheque.name.startswith("CHQ-"))

		cheque.reload()
		cheque.amount = 5
		self.assertRaises(ChequeModificationNotAllowed, cheque.save, ignore_permissions=True)

		self.assertRaises(
			ChequeModificationNotAllowed, frappe.delete_doc, "Cheque", cheque.name, ignore_permissions=True
		)

		cheque.reload()
		with engine_write(cheque):
			cheque.remarks = "engine update"
			cheque.save(ignore_permissions=True)

		# the flag is removed after the engine block, so the same object is protected again
		self.assertNotIn(ENGINE_FLAG, cheque.flags)
		cheque.remarks = "manual update"
		self.assertRaises(ChequeModificationNotAllowed, cheque.save, ignore_permissions=True)

	def test_users_have_no_write_permission(self):
		for ptype in ("create", "write", "delete"):
			for role in ("Cheque User", "Cheque Manager", "Accounts Manager", "System Manager"):
				perms = [p for p in frappe.get_meta("Cheque").permissions if p.role == role and p.get(ptype)]
				self.assertEqual(perms, [], f"{role} must not have {ptype} on Cheque")

	def test_validations(self):
		self.assertRaises(frappe.ValidationError, make_test_cheque, cheque_no="200002", amount=0)
		self.assertRaises(frappe.ValidationError, make_test_cheque, cheque_no="200003", status="Issued")
		self.assertRaises(
			frappe.ValidationError,
			make_test_cheque,
			cheque_no="200004",
			direction="Outgoing",
			status="In Safe",
		)

	def test_duplicate_incoming_cheque(self):
		make_test_cheque(cheque_no="300001", drawer_account_no="ACC-9")
		self.assertRaises(DuplicateCheque, make_test_cheque, cheque_no="300001", drawer_account_no="ACC-9")
		# same number on another drawer account is a different cheque
		make_test_cheque(cheque_no="300001", drawer_account_no="ACC-10")

	def test_cancelled_cheque_can_be_registered_again(self):
		make_test_cheque(cheque_no="400001", status="Cancelled")
		make_test_cheque(cheque_no="400001")

	def test_duplicate_outgoing_cheque(self):
		from erpnext.cheques.tests.utils import make_company_bank_account

		bank_account = make_company_bank_account()
		kwargs = dict(
			cheque_no="500001",
			direction="Outgoing",
			status="Issued",
			bank=TEST_BANK,
			company_bank_account=bank_account,
		)
		make_test_cheque(**kwargs)
		self.assertRaises(DuplicateCheque, make_test_cheque, **kwargs)
