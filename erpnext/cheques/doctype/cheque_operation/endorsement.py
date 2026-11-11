# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Endorsement operations of Cheque Operation (Phase 3, EN-01 .. EN-13).

Handing a cheque to a supplier does not by itself transfer its risks and
rewards. The user chooses the endorsement type, and the accounting follows it
(IFRS 9 section 3.2):

With recourse: the company still bears the default risk, so the cheque stays on
the balance sheet and the supplier's payment becomes an associated liability.
    EN-01 Endorse        Dr A7 (book value)         Cr A1 (book value)
                         Dr AP supplier (FIFO / advance)   Cr L2 (rate of the day)
    EN-02 Confirm        Dr L2 (book)               Cr A7 (book)            + FX
    EN-03 Returned       Dr L2 (book)               Cr AP supplier          + FX   supplier is owed again
          Endorsee Settlement  Dr AP (against EN-03)  Cr Cash / Bank        + FX
    EN-04 To customer    Dr AR original customer    Cr A7 (book)            + FX   becomes a returned cheque

Without recourse: risks and rewards pass to the supplier (proof required), the
cheque is derecognised.
    EN-11 Endorse        Dr AP supplier (accepted value) + Dr E2 (discount)   Cr A1 (book)   + FX
    EN-12 Confirm        no journal
    Dishonoured at Endorsee   no journal: the endorsee holds the claim against the
                         drawer; without recourse the company owes the endorsee nothing.
    EN-13 Rescission (Accounts Manager, documented basis, paper back / condition met)
                         Dr A1 (not dishonoured: a valid cheque again)  or
                         Dr AR original customer (dishonoured: only a claim)
                                                    Cr AP endorsee (refund agreed, R)
                                                    Cr E2 (original discount reversed)
                         accepted - R: Cr G1 (gain) / Dr E2 (loss)        + FX
"""

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.accounts.party import get_party_account
from erpnext.cheques.constants import (
	ACC_ENDORSED_WR_ASSET,
	ACC_ENDORSED_WR_LIABILITY,
	ACC_IN_SAFE,
	ACC_SETTLEMENT_GAIN,
	ACC_WRITE_OFF,
	CHEQUE_DIMENSION_DOCTYPE,
	CHEQUE_DIMENSION_FIELD,
	ENDORSED_DISHONOURED,
	LOC_ENDORSEE,
	LOC_SAFE,
	WITH_RECOURSE,
	WITHOUT_RECOURSE,
)
from erpnext.cheques.engine.accounts import get_account
from erpnext.cheques.engine.allocation import allocate, reference_rate, validate_references
from erpnext.cheques.engine.journal import ChequeJournal, get_account_currency
from erpnext.cheques.engine.ledger import (
	get_book_value,
	get_ledger_exchange_rate,
	get_return_debt,
)
from erpnext.cheques.engine.lifecycle import apply_operation, lock_cheque, save_cheque
from erpnext.cheques.engine.precision import round_amount
from erpnext.cheques.engine.state_machine import (
	OP_CONFIRM_ENDORSEMENT,
	OP_ENDORSE_WOR,
	OP_ENDORSE_WR,
	OP_ENDORSEMENT_RETURN,
	OP_RECORD_DISHONOUR,
	OP_RESCIND_ENDORSEMENT,
	OP_SETTLE_ENDORSEE,
	OP_TRANSFER_TO_CUSTOMER,
	get_next_status,
)

ENDORSE_OPERATIONS = (OP_ENDORSE_WR, OP_ENDORSE_WOR)
ENDORSEMENT_OPERATIONS = (
	OP_ENDORSE_WR,
	OP_ENDORSE_WOR,
	OP_CONFIRM_ENDORSEMENT,
	OP_ENDORSEMENT_RETURN,
	OP_SETTLE_ENDORSEE,
	OP_TRANSFER_TO_CUSTOMER,
	OP_RECORD_DISHONOUR,
	OP_RESCIND_ENDORSEMENT,
)


class EndorsementOperations:
	"""Mixin for ChequeOperation; relies on its helpers (journal, money_in, ...)."""

	# ------------------------------------------------------------------
	# EN-01 / EN-11: endorse to a supplier
	# ------------------------------------------------------------------
	def validate_endorse_with_recourse(self):
		self.validate_endorsement()

	def validate_endorse_without_recourse(self):
		"""Derecognition needs substantially all risks and rewards to pass (IFRS 9
		3.2.6). The clause on the paper is necessary but not enough: the Accounts
		Manager submitting the document states the assessment and both conditions.
		Anything less (a guarantee, a repurchase promise, a partial guarantee) is an
		endorsement with recourse."""
		missing = []
		if not self.endorsement_proof:
			missing.append(_("a copy of the cheque endorsed without recourse (بدون ضمان)"))
		if not self.no_recourse_agreement:
			missing.append(
				_("confirmation that no guarantee, repurchase or conditional-payment agreement exists")
			)
		if not self.no_continuing_involvement:
			missing.append(_("confirmation that the company keeps no continuing involvement"))
		if not (self.derecognition_assessment or "").strip():
			missing.append(_("the accountant's assessment of the transfer of risks and rewards"))
		if missing:
			frappe.throw(
				_("An endorsement without recourse needs {0}. Otherwise endorse with recourse.").format(
					"; ".join(missing)
				),
				title=_("Derecognition Not Supported"),
			)
		self.validate_endorsement()

	def validate_endorsement(self):
		self.validate_no_charges()
		if not self.endorsee:
			frappe.throw(_("Endorsee is required."))
		if not self.endorsee_account:
			self.endorsee_account = get_party_account("Supplier", self.endorsee, self.company)
		account = frappe.get_cached_value(
			"Account",
			self.endorsee_account,
			["company", "account_type", "account_currency", "is_group", "disabled"],
			as_dict=True,
		)
		if (
			not account
			or account.company != self.company
			or account.account_type != "Payable"
			or account.is_group
			or account.disabled
		):
			frappe.throw(
				_("Endorsee Account must be an enabled Payable account of company {0}.").format(self.company)
			)
		if account.account_currency not in (self.currency, self.company_currency):
			frappe.throw(
				_("Endorsee Account must be in {0} or in the company currency {1}.").format(
					self.currency, self.company_currency
				)
			)

		without_recourse = self.operation_type == OP_ENDORSE_WOR
		for item in self.items:
			if without_recourse:
				item.accepted_amount = round_amount(item.accepted_amount or item.amount, self.currency)
				if item.accepted_amount <= 0 or item.accepted_amount > flt(item.amount):
					frappe.throw(
						_("Row #{0}: Accepted Amount must be more than zero and at most {1}.").format(
							item.idx, item.amount
						)
					)
			else:
				item.accepted_amount = 0

		get_account(self.company, ACC_IN_SAFE, currency=self.currency)
		if without_recourse:
			if any(flt(i.accepted_amount) < flt(i.amount) for i in self.items):
				get_account(self.company, ACC_WRITE_OFF)
		else:
			get_account(self.company, ACC_ENDORSED_WR_ASSET, currency=self.currency)
			get_account(self.company, ACC_ENDORSED_WR_LIABILITY, currency=self.currency)

		validate_references(self, self.references, "Supplier", self.endorsee, self.endorsee_account)
		available = sum(self.endorsee_amounts().values())
		allocated = sum(flt(r.allocated_amount) for r in self.references)
		currency = account.account_currency
		if round_amount(allocated, currency) > round_amount(available, currency):
			frappe.throw(
				_("Total allocated {0} cannot exceed what the cheques pay the endorsee ({1}).").format(
					allocated, available
				)
			)

	def endorsee_amounts(self) -> dict:
		"""What each cheque pays the endorsee, in the endorsee account currency."""
		value = "accepted_amount" if self.operation_type == OP_ENDORSE_WOR else "amount"
		return {item.idx: self.money_in(self.endorsee_account, item.get(value))[0] for item in self.items}

	def submit_endorse_with_recourse(self, item, cheque):
		self.mark_endorsed(item, cheque, OP_ENDORSE_WR, WITH_RECOURSE)

	def submit_endorse_without_recourse(self, item, cheque):
		self.mark_endorsed(item, cheque, OP_ENDORSE_WOR, WITHOUT_RECOURSE)

	def mark_endorsed(self, item, cheque, operation, endorsement_type):
		item.to_status = get_next_status(cheque.direction, cheque.status, operation)
		apply_operation(
			cheque,
			operation,
			self,
			self.posting_date,
			values={
				"location": LOC_ENDORSEE,
				"endorsement_type": endorsement_type,
				"endorsee": self.endorsee,
				"endorsee_account": self.endorsee_account,
				"endorsement_date": self.posting_date,
				"endorsement_accepted_amount": item.accepted_amount
				if endorsement_type == WITHOUT_RECOURSE
				else 0,
			},
			remarks=_("Endorsed to {0} ({1})").format(self.endorsee, _(endorsement_type))
			+ (
				"\n" + _("Derecognition assessment: {0}").format(self.derecognition_assessment)
				if endorsement_type == WITHOUT_RECOURSE
				else ""
			),
		)

	def post_endorsement_journal(self):
		"""One journal for the whole endorsement, with one group of rows per cheque."""
		with_recourse = self.operation_type == OP_ENDORSE_WR
		in_safe = get_account(self.company, ACC_IN_SAFE, currency=self.currency)
		journal = ChequeJournal(
			self.company,
			self.posting_date,
			self,
			_("[{0}] Cheques endorsed to {1} ({2})").format(
				self.name, self.endorsee, _(WITH_RECOURSE if with_recourse else WITHOUT_RECOURSE)
			),
			cheque_no=self.items[0].cheque_no if len(self.items) == 1 else self.name,
			cheque_date=self.posting_date,
		)
		party = {"party_type": "Supplier", "party": self.endorsee}
		allocations = allocate(
			self.endorsee_amounts(), self.references, get_account_currency(self.endorsee_account)
		)

		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			book = get_book_value(cheque, in_safe)
			journal.add(in_safe, cheque.name, credit=cheque.amount, base_amount=book.base_amount, clears=True)
			if with_recourse:
				# the cheque stays an asset; the supplier's payment is a liability until it clears
				journal.add(
					get_account(self.company, ACC_ENDORSED_WR_ASSET, currency=cheque.currency),
					cheque.name,
					debit=cheque.amount,
					base_amount=book.base_amount,
				)
				journal.add(
					get_account(self.company, ACC_ENDORSED_WR_LIABILITY, currency=cheque.currency),
					cheque.name,
					credit=cheque.amount,
					exchange_rate=self.exchange_rate,
				)
			elif flt(item.accepted_amount) < flt(cheque.amount):
				journal.add(
					get_account(self.company, ACC_WRITE_OFF),
					cheque.name,
					debit=self.to_company(flt(cheque.amount) - flt(item.accepted_amount)),
					remark=_("Endorsement discount"),
				)
			for reference, amount in allocations[item.idx]:
				journal.add(
					self.endorsee_account,
					cheque.name,
					debit=amount,
					exchange_rate=reference_rate(
						reference,
						self.endorsee,
						self.endorsee_account,
						self.company_currency,
						self.exchange_rate,
					),
					reference_type=reference.reference_doctype if reference else None,
					reference_name=reference.reference_name if reference else None,
					is_advance="No" if reference else "Yes",
					**party,
				)
			journal.add_exchange_difference(cheque.name)
		je = journal.post()

		self.db_set("journal_entry", je.name)
		for item in self.items:
			item.db_set("journal_entry", je.name)
			cheque = lock_cheque(item.cheque)
			cheque.endorsement_journal_entry = je.name
			cheque.history[-1].journal_entry = je.name
			save_cheque(cheque)

	# ------------------------------------------------------------------
	# EN-02 / EN-12: the cheque was paid to the endorsee
	# ------------------------------------------------------------------
	def validate_confirm_endorsement(self):
		self.validate_no_charges()

	def submit_confirm_endorsement(self, item, cheque):
		je = None
		if cheque.endorsement_type == WITH_RECOURSE:
			asset = get_account(self.company, ACC_ENDORSED_WR_ASSET, currency=cheque.currency)
			liability = get_account(self.company, ACC_ENDORSED_WR_LIABILITY, currency=cheque.currency)
			journal = self.journal(
				cheque, _("Endorsed cheque {0} paid to the endorsee").format(cheque.cheque_no)
			)
			journal.add(
				liability,
				cheque.name,
				debit=cheque.amount,
				base_amount=get_book_value(cheque, liability, credit=True).base_amount,
				clears=True,
			)
			journal.add(
				asset,
				cheque.name,
				credit=cheque.amount,
				base_amount=get_book_value(cheque, asset).base_amount,
				clears=True,
			)
			journal.add_exchange_difference(cheque.name)
			je = journal.post().name

		item.journal_entry = je
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_CONFIRM_ENDORSEMENT)
		apply_operation(
			cheque,
			OP_CONFIRM_ENDORSEMENT,
			self,
			self.posting_date,
			values={"endorsement_confirmation_date": self.posting_date},
			journal_entry=je,
		)

	# ------------------------------------------------------------------
	# EN-03: the endorsee returns the cheque (with recourse)
	# ------------------------------------------------------------------
	def validate_endorsement_return(self):
		self.validate_no_charges()
		self.validate_reason()

	def validate_reason(self):
		if not self.return_reason:
			frappe.throw(_("Return Reason is required."))
		if frappe.db.get_value("Cheque Return Reason", self.return_reason, "disabled"):
			frappe.throw(_("Return Reason {0} is disabled.").format(self.return_reason))

	def submit_endorsement_return(self, item, cheque):
		liability = get_account(self.company, ACC_ENDORSED_WR_LIABILITY, currency=cheque.currency)
		owed, rate = self.money_in(cheque.endorsee_account, cheque.amount)

		journal = self.journal(
			cheque, _("Endorsed cheque {0} returned by {1}").format(cheque.cheque_no, cheque.endorsee)
		)
		journal.add(
			liability,
			cheque.name,
			debit=cheque.amount,
			base_amount=get_book_value(cheque, liability, credit=True).base_amount,
			clears=True,
		)
		journal.add(
			cheque.endorsee_account,
			cheque.name,
			credit=owed,
			exchange_rate=rate,
			party_type="Supplier",
			party=cheque.endorsee,
		)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_ENDORSEMENT_RETURN)
		apply_operation(
			cheque,
			OP_ENDORSEMENT_RETURN,
			self,
			self.posting_date,
			values={
				"location": LOC_SAFE,
				"return_reason": self.return_reason,
				"endorsee_debt_journal_entry": je.name,
			},
			journal_entry=je.name,
			remarks=self.return_reason,
		)

	# ------------------------------------------------------------------
	# Endorsee Settlement: pay the supplier again after EN-03
	# ------------------------------------------------------------------
	def endorsee_debt(self, cheque):
		return get_return_debt(
			cheque.endorsee_debt_journal_entry, "Supplier", cheque.endorsee, cheque.endorsee_account
		)

	def validate_endorsee_settlement(self):
		self.validate_paid_to()
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			item.outstanding_amount = self.endorsee_debt(cheque).outstanding
			if flt(item.allocated_amount) <= 0:
				frappe.throw(_("Row #{0}: Settled Amount must be greater than zero.").format(item.idx))
			if round_amount(item.allocated_amount, self.currency) > item.outstanding_amount:
				frappe.throw(
					_("Row #{0}: Settled Amount {1} exceeds what is owed to {2} ({3}).").format(
						item.idx, item.allocated_amount, cheque.endorsee, item.outstanding_amount
					)
				)

	def submit_endorsee_settlement(self, item, cheque):
		outstanding = self.endorsee_debt(cheque).outstanding
		if round_amount(item.allocated_amount, self.currency) > outstanding:
			frappe.throw(
				_("Row #{0}: Settled Amount exceeds the outstanding {1}.").format(item.idx, outstanding)
			)
		paid, rate = self.money_in(self.paid_to, item.allocated_amount)

		journal = self.journal(
			cheque, _("Endorsee {0} paid for cheque {1}").format(cheque.endorsee, cheque.cheque_no)
		)
		journal.add(
			cheque.endorsee_account,
			cheque.name,
			debit=item.allocated_amount,
			exchange_rate=get_ledger_exchange_rate(
				cheque.endorsee_debt_journal_entry, cheque.endorsee_account, cheque.name
			),
			party_type="Supplier",
			party=cheque.endorsee,
			reference_type="Journal Entry",
			reference_name=cheque.endorsee_debt_journal_entry,
		)
		journal.add(self.paid_to, cheque.name, credit=paid, exchange_rate=rate)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		item.journal_entry = je.name
		item.to_status = cheque.status
		apply_operation(
			cheque,
			OP_SETTLE_ENDORSEE,
			self,
			self.posting_date,
			journal_entry=je.name,
			amount=item.allocated_amount,
		)

	# ------------------------------------------------------------------
	# EN-04: the claim moves to the original customer
	# ------------------------------------------------------------------
	def validate_transfer_to_customer(self):
		self.validate_no_charges()
		self.validate_reason()
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			self.validate_endorsee_settled(item, cheque)

	def validate_endorsee_settled(self, item, cheque):
		if cheque.location != LOC_SAFE:
			frappe.throw(_("Row #{0}: Cheque {1} is not back in the safe.").format(item.idx, cheque.name))
		outstanding = self.endorsee_debt(cheque).outstanding
		if outstanding > 0:
			frappe.throw(
				_(
					"Row #{0}: {1} must be paid first ({2} still owed for cheque {3}). "
					"Use Endorsee Settlement, a Payment Entry or an issued cheque."
				).format(item.idx, cheque.endorsee, outstanding, cheque.name)
			)

	def submit_transfer_to_customer(self, item, cheque):
		self.validate_endorsee_settled(item, cheque)
		asset = get_account(self.company, ACC_ENDORSED_WR_ASSET, currency=cheque.currency)
		debt, rate = self.money_in(cheque.party_account, cheque.amount)

		journal = self.journal(
			cheque, _("Endorsed cheque {0} charged back to {1}").format(cheque.cheque_no, cheque.party)
		)
		journal.add(
			cheque.party_account,
			cheque.name,
			debit=debt,
			exchange_rate=rate,
			party_type=cheque.party_type,
			party=cheque.party,
		)
		journal.add(
			asset,
			cheque.name,
			credit=cheque.amount,
			base_amount=get_book_value(cheque, asset).base_amount,
			clears=True,
		)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()
		self.mark_returned_to_customer(item, cheque, OP_TRANSFER_TO_CUSTOMER, je.name, debt)

	def mark_returned_to_customer(self, item, cheque, operation, journal_entry, debt, values=None):
		item.journal_entry = journal_entry
		item.to_status = get_next_status(cheque.direction, cheque.status, operation)
		apply_operation(
			cheque,
			operation,
			self,
			self.posting_date,
			values={
				"location": LOC_SAFE,
				"return_date": self.posting_date,
				"return_reason": self.return_reason,
				"return_journal_entry": journal_entry,
				"return_amount": debt,
				"outstanding_amount": debt,
				"returned_count": (cheque.returned_count or 0) + 1,
				**(values or {}),
			},
			journal_entry=journal_entry,
			remarks=self.return_reason,
		)

	# ------------------------------------------------------------------
	# Dishonoured at Endorsee: information only
	# ------------------------------------------------------------------
	def validate_dishonoured_at_endorsee(self):
		self.validate_no_charges()
		self.validate_reason()

	def submit_dishonoured_at_endorsee(self, item, cheque):
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_RECORD_DISHONOUR)
		apply_operation(
			cheque,
			OP_RECORD_DISHONOUR,
			self,
			self.posting_date,
			values={"return_reason": self.return_reason},
			remarks=_("Dishonoured while held by {0}: {1}. No liability without recourse.").format(
				cheque.endorsee, self.return_reason
			),
		)

	# ------------------------------------------------------------------
	# EN-13: rescission of an endorsement without recourse
	# ------------------------------------------------------------------
	def validate_endorsement_rescission(self):
		self.validate_no_charges()
		if not self.rescission_basis:
			frappe.throw(_("State the basis of the rescission."))
		if not self.rescission_document:
			frappe.throw(_("Attach the document supporting the rescission."))
		if not self.cheque_recovered:
			frappe.throw(
				_("Confirm that the cheque is back with the company or the rescission condition is met.")
			)
		get_account(self.company, ACC_WRITE_OFF)
		for item in self.items:
			cheque = frappe.get_doc(CHEQUE_DIMENSION_DOCTYPE, item.cheque)
			accepted = flt(cheque.endorsement_accepted_amount) or flt(cheque.amount)
			item.refund_amount = round_amount(item.refund_amount or accepted, self.currency)
			if item.refund_amount <= 0:
				frappe.throw(_("Row #{0}: Refund to Endorsee must be more than zero.").format(item.idx))
			if item.refund_amount != accepted:
				get_account(self.company, ACC_SETTLEMENT_GAIN)

	def submit_endorsement_rescission(self, item, cheque):
		dishonoured = cheque.status == ENDORSED_DISHONOURED
		accepted = flt(cheque.endorsement_accepted_amount) or flt(cheque.amount)
		refund, refund_rate = self.money_in(cheque.endorsee_account, item.refund_amount)
		discount = self.endorsement_discount(cheque)

		journal = self.journal(
			cheque,
			_("Endorsement of cheque {0} to {1} rescinded ({2})").format(
				cheque.cheque_no, cheque.endorsee, _(self.rescission_basis)
			),
		)
		if dishonoured:
			# the drawer already refused it: the company gets a claim, never a cheque asset
			debt, rate = self.money_in(cheque.party_account, cheque.amount)
			journal.add(
				cheque.party_account,
				cheque.name,
				debit=debt,
				exchange_rate=rate,
				party_type=cheque.party_type,
				party=cheque.party,
			)
		else:
			journal.add(
				get_account(self.company, ACC_IN_SAFE, currency=cheque.currency),
				cheque.name,
				debit=cheque.amount,
				exchange_rate=self.exchange_rate,
			)
		journal.add(
			cheque.endorsee_account,
			cheque.name,
			credit=refund,
			exchange_rate=refund_rate,
			party_type="Supplier",
			party=cheque.endorsee,
		)
		if discount:
			# the transfer is undone, so is the loss it caused
			journal.add(
				get_account(self.company, ACC_WRITE_OFF),
				cheque.name,
				credit=discount,
				remark=_("Endorsement discount reversed"),
			)
		difference = self.to_company(accepted - flt(item.refund_amount))
		if difference > 0:
			journal.add(
				get_account(self.company, ACC_SETTLEMENT_GAIN),
				cheque.name,
				credit=difference,
				remark=_("Endorsee refunded less than it accepted"),
			)
		elif difference < 0:
			journal.add(
				get_account(self.company, ACC_WRITE_OFF),
				cheque.name,
				debit=-difference,
				remark=_("Endorsee refunded more than it accepted"),
			)
		journal.add_exchange_difference(cheque.name)
		je = journal.post()

		values = {"endorsee_debt_journal_entry": je.name}
		if dishonoured:
			self.return_reason = self.return_reason or cheque.return_reason
			self.mark_returned_to_customer(item, cheque, OP_RESCIND_ENDORSEMENT, je.name, debt, values=values)
			return
		item.journal_entry = je.name
		item.to_status = get_next_status(cheque.direction, cheque.status, OP_RESCIND_ENDORSEMENT)
		apply_operation(
			cheque,
			OP_RESCIND_ENDORSEMENT,
			self,
			self.posting_date,
			values={"location": LOC_SAFE, **values},
			journal_entry=je.name,
			remarks=_(self.rescission_basis),
		)

	def endorsement_discount(self, cheque) -> float:
		"""Company currency loss booked on E2 when the cheque was endorsed without recourse."""
		write_off = get_account(self.company, ACC_WRITE_OFF)
		rows = frappe.get_all(
			"GL Entry",
			filters={
				"voucher_no": cheque.endorsement_journal_entry,
				"account": write_off,
				CHEQUE_DIMENSION_FIELD: cheque.name,
				"is_cancelled": 0,
			},
			fields=["debit", "credit"],
		)
		return round_amount(sum(flt(r.debit) - flt(r.credit) for r in rows), self.company_currency)
