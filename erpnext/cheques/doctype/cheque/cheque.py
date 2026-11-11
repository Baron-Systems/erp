# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Central cheque register.

A Cheque is never created or edited by users. The engine (Cheque Entry /
Cheque Operation / Cheque Installment Plan) sets ``doc.flags.from_cheque_engine``
before saving; any save or delete without that flag is rejected.
"""

from contextlib import contextmanager

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt

from erpnext.cheques.constants import (
	CANCELLED,
	ENGINE_FLAG,
	INCOMING,
	INCOMING_STATUSES,
	OUTGOING,
	OUTGOING_STATUSES,
)


class ChequeModificationNotAllowed(frappe.PermissionError):
	pass


class DuplicateCheque(frappe.ValidationError):
	pass


class Cheque(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.cheques.doctype.cheque_history.cheque_history import ChequeHistory

		amount: DF.Currency
		amount_in_words: DF.Data | None
		bank: DF.Link | None
		bank_branch: DF.Data | None
		base_amount: DF.Currency
		cheque_no: DF.Data | None
		company: DF.Link | None
		company_bank_account: DF.Link | None
		collection_date: DF.Date | None
		currency: DF.Link | None
		deposit_count: DF.Int
		deposit_date: DF.Date | None
		direction: DF.Literal["Incoming", "Outgoing"]
		drawer_account_no: DF.Data | None
		drawer_name: DF.Data | None
		due_date: DF.Date | None
		endorsee: DF.Link | None
		endorsee_account: DF.Link | None
		endorsee_debt_journal_entry: DF.Link | None
		endorsement_accepted_amount: DF.Currency
		endorsement_confirmation_date: DF.Date | None
		endorsement_date: DF.Date | None
		endorsement_journal_entry: DF.Link | None
		endorsement_type: DF.Literal["", "With Recourse", "Without Recourse"]
		exchange_rate: DF.Float
		history: DF.Table[ChequeHistory]
		issue_date: DF.Date | None
		journal_entry: DF.Link | None
		location: DF.Literal["Safe", "Bank", "Endorsee", "Party", "None"]
		naming_series: DF.Literal["CHQ-.YYYY.-"]
		original_customer: DF.Link | None
		outstanding_amount: DF.Currency
		party: DF.DynamicLink | None
		party_account: DF.Link | None
		party_account_currency: DF.Link | None
		party_name: DF.Data | None
		party_type: DF.Link | None
		receipt_date: DF.Date | None
		remarks: DF.SmallText | None
		replaced_by: DF.Link | None
		replaces: DF.Link | None
		return_amount: DF.Currency
		return_date: DF.Date | None
		return_journal_entry: DF.Link | None
		return_reason: DF.Link | None
		returned_count: DF.Int
		source_doctype: DF.Link | None
		source_name: DF.DynamicLink | None
		status: DF.Literal[
			"In Safe",
			"Deposited",
			"Collected",
			"Returned",
			"Partially Settled",
			"Settled",
			"Under Installment",
			"Replaced",
			"Settled by Asset",
			"Written Off",
			"Endorsed (With Recourse)",
			"Endorsed (Without Recourse)",
			"Endorsement Cleared",
			"Endorsed Returned",
			"Endorsed Dishonoured",
			"Cancelled",
			"Issued",
			"Cleared",
		]
	# end: auto-generated types

	def validate(self):
		guard_engine_write(self)
		self.validate_mandatory_fields()
		self.validate_status()
		self.validate_amount()
		self.validate_duplicate()

	def on_trash(self):
		guard_engine_write(self, _("deleted"))

	# ------------------------------------------------------------------
	def validate_mandatory_fields(self):
		missing = [
			_(self.meta.get_label(fieldname))
			for fieldname in ("company", "direction", "cheque_no", "currency", "due_date", "status")
			if not self.get(fieldname)
		]
		if missing:
			frappe.throw(_("Cheque is missing: {0}").format(", ".join(missing)))

	def validate_status(self):
		allowed = INCOMING_STATUSES if self.direction == INCOMING else OUTGOING_STATUSES
		if self.status not in allowed:
			frappe.throw(
				_("Status {0} is not valid for an {1} cheque.").format(self.status, _(self.direction))
			)

	def validate_amount(self):
		if flt(self.amount) <= 0:
			frappe.throw(_("Cheque amount must be greater than zero."))

	def validate_duplicate(self):
		duplicate = find_duplicate_cheque(
			company=self.company,
			direction=self.direction,
			cheque_no=self.cheque_no,
			bank=self.bank,
			drawer_account_no=self.drawer_account_no,
			company_bank_account=self.company_bank_account,
			exclude=self.name if not self.is_new() else None,
		)
		if duplicate:
			frappe.throw(
				_("Cheque No {0} is already registered as {1}.").format(
					frappe.bold(self.cheque_no), frappe.get_desk_link("Cheque", duplicate)
				),
				DuplicateCheque,
			)


@contextmanager
def engine_write(*docs):
	"""Mark documents as written by the cheque engine for the duration of the block.

	The flag is always removed afterwards (``reload`` keeps ``doc.flags``), so an
	engine document object can never be saved again later without the engine.
	"""
	for doc in docs:
		doc.flags[ENGINE_FLAG] = True
	try:
		yield docs[0] if len(docs) == 1 else docs
	finally:
		for doc in docs:
			doc.flags.pop(ENGINE_FLAG, None)


def guard_engine_write(doc, action=None):
	if not doc.flags.get(ENGINE_FLAG):
		frappe.throw(
			_("Cheques cannot be {0} directly. Use Cheque Entry or Cheque Operation.").format(
				action or _("created or modified")
			),
			ChequeModificationNotAllowed,
			title=_("Not Allowed"),
		)


def find_duplicate_cheque(
	company,
	direction,
	cheque_no,
	bank=None,
	drawer_account_no=None,
	company_bank_account=None,
	exclude=None,
) -> str | None:
	"""A cheque is identified by its number and the account it is drawn on.

	Incoming: (company, drawee bank, drawer account no, cheque no).
	Outgoing: (company, issuing company bank account, cheque no).
	Cancelled cheques are ignored so a mistaken entry can be registered again.
	"""
	filters = {
		"company": company,
		"direction": direction,
		"cheque_no": (cheque_no or "").strip(),
		"status": ("!=", CANCELLED),
	}
	if direction == INCOMING:
		filters["bank"] = bank or ("is", "not set")
		filters["drawer_account_no"] = (drawer_account_no or "").strip() or ("is", "not set")
	elif direction == OUTGOING:
		filters["company_bank_account"] = company_bank_account or ("is", "not set")
	if exclude:
		filters["name"] = ("!=", exclude)
	return frappe.db.get_value("Cheque", filters, "name")


def on_doctype_update():
	frappe.db.add_index("Cheque", ["company", "cheque_no"])
	frappe.db.add_index("Cheque", ["party_type", "party"])
