# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

import frappe

from erpnext.cheques.constants import (
	CANCELLED,
	DEPOSITED,
	ENDORSED_DISHONOURED,
	ENDORSED_RETURNED,
	ENDORSED_WOR,
	ENDORSED_WR,
	FINAL_STATUSES,
	IN_SAFE,
	INCOMING,
	INCOMING_STATUSES,
	ISSUED,
	OUTGOING,
	OUTGOING_STATUSES,
	RETURNED,
	ROLE_ACCOUNTS_MANAGER,
	ROLE_CHEQUE_MANAGER,
	ROLE_CHEQUE_USER,
	SETTLED,
	UNDER_INSTALLMENT,
)
from erpnext.cheques.engine import state_machine as sm
from erpnext.tests.utils import ERPNextTestSuite

# Final statuses that still accept informational / exceptional operations
# Final statuses that still accept operations: endorsed without recourse (rescission,
# dishonour), and Settled (a completed installment plan can open again: system only)
FINAL_WITH_OPERATIONS = {ENDORSED_WOR, ENDORSED_DISHONOURED, SETTLED}


class TestChequeStateMachine(ERPNextTestSuite):
	def test_every_transition_uses_known_statuses(self):
		for (direction, from_status, op), to_status in sm.TRANSITIONS.items():
			allowed = INCOMING_STATUSES if direction == INCOMING else OUTGOING_STATUSES
			self.assertIn(to_status, allowed, (direction, from_status, op))
			if from_status is not None:
				self.assertIn(from_status, allowed, (direction, from_status, op))

	def test_every_status_is_reachable(self):
		for direction, statuses in ((INCOMING, INCOMING_STATUSES), (OUTGOING, OUTGOING_STATUSES)):
			reached = {None}
			changed = True
			while changed:
				changed = False
				for (d, s, _op), to in sm.TRANSITIONS.items():
					if d == direction and s in reached and to not in reached:
						reached.add(to)
						changed = True
			self.assertEqual(set(statuses) - reached, set(), direction)

	def test_non_final_statuses_have_an_exit(self):
		for direction, statuses in ((INCOMING, INCOMING_STATUSES), (OUTGOING, OUTGOING_STATUSES)):
			for status in statuses:
				ops = [op for (d, s, op) in sm.TRANSITIONS if d == direction and s == status]
				if status in FINAL_STATUSES and status not in FINAL_WITH_OPERATIONS:
					self.assertEqual(ops, [], f"{direction} final status {status} must not have operations")
				elif status not in FINAL_STATUSES:
					self.assertTrue(ops, f"{direction} status {status} has no way out")

	def test_creation_transitions(self):
		self.assertEqual(sm.validate_transition(INCOMING, None, sm.OP_RECEIVE), IN_SAFE)
		self.assertEqual(sm.validate_transition(OUTGOING, None, sm.OP_ISSUE), ISSUED)
		self.assertRaises(sm.InvalidChequeTransition, sm.validate_transition, INCOMING, None, sm.OP_ISSUE)

	def test_key_paths(self):
		path = [
			(INCOMING, IN_SAFE, sm.OP_DEPOSIT, DEPOSITED),
			(INCOMING, DEPOSITED, sm.OP_RETURN, RETURNED),
			(INCOMING, RETURNED, sm.OP_INSTALLMENT_PLAN, UNDER_INSTALLMENT),
			(INCOMING, UNDER_INSTALLMENT, sm.OP_MARK_SETTLED, SETTLED),
			(INCOMING, IN_SAFE, sm.OP_ENDORSE_WR, ENDORSED_WR),
			(INCOMING, ENDORSED_WR, sm.OP_ENDORSEMENT_RETURN, ENDORSED_RETURNED),
			(INCOMING, ENDORSED_RETURNED, sm.OP_TRANSFER_TO_CUSTOMER, RETURNED),
			(OUTGOING, ISSUED, sm.OP_RETURN, RETURNED),
			(OUTGOING, ISSUED, sm.OP_CANCEL, CANCELLED),
		]
		for direction, from_status, op, expected in path:
			self.assertEqual(sm.validate_transition(direction, from_status, op), expected)

	def test_invalid_transitions_raise(self):
		invalid = [
			(INCOMING, DEPOSITED, sm.OP_DEPOSIT),  # deposit twice
			(INCOMING, DEPOSITED, sm.OP_CANCEL),  # cancel after a movement
			(INCOMING, ENDORSED_WR, sm.OP_TRANSFER_TO_CUSTOMER),  # before supplier returned it
			(INCOMING, ENDORSED_WOR, sm.OP_ENDORSEMENT_RETURN),  # no recourse -> no return
			(INCOMING, IN_SAFE, sm.OP_CLEAR),  # outgoing-only operation
			(OUTGOING, ISSUED, sm.OP_DEPOSIT),  # incoming-only operation
			(INCOMING, CANCELLED, sm.OP_DEPOSIT),
		]
		for direction, status, op in invalid:
			with self.assertRaises(sm.InvalidChequeTransition, msg=(direction, status, op)):
				sm.validate_transition(direction, status, op)

	def test_every_operation_has_a_role(self):
		operations = {op for (_d, _s, op) in sm.TRANSITIONS}
		self.assertEqual(operations - set(sm.OPERATION_ROLES), set())

	def test_role_hierarchy(self):
		self.assertTrue(sm.has_operation_role(sm.OP_DEPOSIT, [ROLE_CHEQUE_USER]))
		self.assertTrue(sm.has_operation_role(sm.OP_DEPOSIT, [ROLE_ACCOUNTS_MANAGER]))
		self.assertFalse(sm.has_operation_role(sm.OP_RETURN, [ROLE_CHEQUE_USER]))
		self.assertTrue(sm.has_operation_role(sm.OP_RETURN, [ROLE_CHEQUE_MANAGER]))
		self.assertFalse(sm.has_operation_role(sm.OP_WRITE_OFF, [ROLE_CHEQUE_MANAGER]))
		self.assertTrue(sm.has_operation_role(sm.OP_WRITE_OFF, [ROLE_ACCOUNTS_MANAGER]))
		self.assertFalse(sm.has_operation_role(sm.OP_DEPOSIT, ["Sales User"]))

	def test_allowed_operations(self):
		ops = sm.get_allowed_operations(INCOMING, IN_SAFE)
		self.assertIn(sm.OP_DEPOSIT, ops)
		self.assertIn(sm.OP_ENDORSE_WR, ops)
		self.assertNotIn(sm.OP_RECEIVE, ops)

		user_ops = sm.get_allowed_operations(INCOMING, IN_SAFE, [ROLE_CHEQUE_USER])
		self.assertIn(sm.OP_DEPOSIT, user_ops)
		self.assertNotIn(sm.OP_ENDORSE_WR, user_ops)
		self.assertNotIn(sm.OP_CANCEL, user_ops)

		# Mark Settled is computed from the Payment Ledger and never offered to users
		self.assertNotIn(sm.OP_MARK_SETTLED, sm.get_allowed_operations(INCOMING, RETURNED))

	def test_validate_operation_role(self):
		user = "cheque-user-sm@example.com"
		if not frappe.db.exists("User", user):
			frappe.get_doc(
				{"doctype": "User", "email": user, "first_name": "Cheque", "send_welcome_email": 0}
			).insert(ignore_permissions=True)
		frappe.get_doc("User", user).add_roles(ROLE_CHEQUE_USER)

		sm.validate_operation_role(sm.OP_DEPOSIT, user)
		self.assertRaises(sm.ChequeOperationNotPermitted, sm.validate_operation_role, sm.OP_RETURN, user)
