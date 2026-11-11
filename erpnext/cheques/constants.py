# Copyright (c) 2026, AL Baron Systems and contributors
# For license information, please see license.txt

"""Shared constants of the Cheques module.

Every other file of the module imports names from here instead of repeating
string literals, so a status or role can never be misspelt in one place only.
"""

MODULE = "Cheques"

# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------
ROLE_CHEQUE_USER = "Cheque User"
ROLE_CHEQUE_MANAGER = "Cheque Manager"
ROLE_ACCOUNTS_MANAGER = "Accounts Manager"

CHEQUE_ROLES = (ROLE_CHEQUE_USER, ROLE_CHEQUE_MANAGER)

# ---------------------------------------------------------------------------
# Accounting dimension / Journal Entry link fields
# ---------------------------------------------------------------------------
CHEQUE_DIMENSION_DOCTYPE = "Cheque"
CHEQUE_DIMENSION_FIELD = "cheque"  # fieldname created on every accounting doctype

# Custom fields on Journal Entry that point to the cheque document which created it
JE_REFERENCE_TYPE_FIELD = "cheque_reference_type"
JE_REFERENCE_NAME_FIELD = "cheque_reference_name"

# Flag that every engine-created document carries; anything without it is a manual change
ENGINE_FLAG = "from_cheque_engine"

# ---------------------------------------------------------------------------
# Directions
# ---------------------------------------------------------------------------
INCOMING = "Incoming"
OUTGOING = "Outgoing"
DIRECTIONS = (INCOMING, OUTGOING)

# ---------------------------------------------------------------------------
# Endorsement types
# ---------------------------------------------------------------------------
WITH_RECOURSE = "With Recourse"
WITHOUT_RECOURSE = "Without Recourse"
ENDORSEMENT_TYPES = (WITH_RECOURSE, WITHOUT_RECOURSE)

# ---------------------------------------------------------------------------
# Statuses
# ---------------------------------------------------------------------------
IN_SAFE = "In Safe"
DEPOSITED = "Deposited"
COLLECTED = "Collected"
RETURNED = "Returned"
PARTIALLY_SETTLED = "Partially Settled"
SETTLED = "Settled"
UNDER_INSTALLMENT = "Under Installment"
REPLACED = "Replaced"
SETTLED_BY_ASSET = "Settled by Asset"
WRITTEN_OFF = "Written Off"
ENDORSED_WR = "Endorsed (With Recourse)"
ENDORSED_WOR = "Endorsed (Without Recourse)"
ENDORSEMENT_CLEARED = "Endorsement Cleared"
ENDORSED_RETURNED = "Endorsed Returned"
# Endorsed without recourse and dishonoured by the drawer while the endorsee
# holds it: information only, the cheque stays derecognised.
ENDORSED_DISHONOURED = "Endorsed Dishonoured"
CANCELLED = "Cancelled"
ISSUED = "Issued"
CLEARED = "Cleared"

INCOMING_STATUSES = (
	IN_SAFE,
	DEPOSITED,
	COLLECTED,
	RETURNED,
	PARTIALLY_SETTLED,
	SETTLED,
	UNDER_INSTALLMENT,
	REPLACED,
	SETTLED_BY_ASSET,
	WRITTEN_OFF,
	ENDORSED_WR,
	ENDORSED_WOR,
	ENDORSEMENT_CLEARED,
	ENDORSED_RETURNED,
	ENDORSED_DISHONOURED,
	CANCELLED,
)

OUTGOING_STATUSES = (
	ISSUED,
	CLEARED,
	RETURNED,
	PARTIALLY_SETTLED,
	SETTLED,
	REPLACED,
	CANCELLED,
)

ALL_STATUSES = tuple(dict.fromkeys(INCOMING_STATUSES + OUTGOING_STATUSES))

# Statuses after which the company holds no balance and no follow-up is required.
# "Endorsed (Without Recourse)" is final in accounting terms (asset derecognised),
# although informational / exceptional operations are still allowed on it.
FINAL_STATUSES = frozenset(
	{
		COLLECTED,
		SETTLED,
		REPLACED,
		SETTLED_BY_ASSET,
		WRITTEN_OFF,
		ENDORSED_WOR,
		ENDORSED_DISHONOURED,
		ENDORSEMENT_CLEARED,
		CANCELLED,
		CLEARED,
	}
)

# ---------------------------------------------------------------------------
# Locations (where the physical paper is)
# ---------------------------------------------------------------------------
LOC_SAFE = "Safe"
LOC_BANK = "Bank"
LOC_ENDORSEE = "Endorsee"
LOC_PARTY = "Party"
LOC_NONE = "None"
LOCATIONS = (LOC_SAFE, LOC_BANK, LOC_ENDORSEE, LOC_PARTY, LOC_NONE)

# ---------------------------------------------------------------------------
# Account roles held in Cheque Settings (codes match the approved plan)
# ---------------------------------------------------------------------------
# Per currency (child table "Cheque Settings Currency Account")
ACC_IN_SAFE = "cheques_in_safe_account"  # A1
ACC_SETTLEMENT_ASSETS = "settlement_assets_account"  # A5
ACC_INSTALLMENTS_RECEIVABLE = "installments_receivable_account"  # A6
ACC_ENDORSED_WR_ASSET = "endorsed_with_recourse_account"  # A7
ACC_ENDORSED_WR_LIABILITY = "endorsed_liability_account"  # L2

# Per company bank account (child table "Cheque Settings Bank Account")
ACC_UNDER_COLLECTION = "under_collection_account"  # A2
ACC_NOTES_PAYABLE = "notes_payable_account"  # L1

# Company level (P&L accounts, booked in company currency)
ACC_BANK_CHARGES = "bank_charges_account"  # E1
ACC_WRITE_OFF = "write_off_account"  # E2
ACC_RETURNED_FEE_INCOME = "returned_fee_income_account"  # I1
ACC_SETTLEMENT_GAIN = "settlement_gain_account"  # G1

CURRENCY_ACCOUNT_ROLES = (
	ACC_IN_SAFE,
	ACC_SETTLEMENT_ASSETS,
	ACC_INSTALLMENTS_RECEIVABLE,
	ACC_ENDORSED_WR_ASSET,
	ACC_ENDORSED_WR_LIABILITY,
)
BANK_ACCOUNT_ROLES = (ACC_UNDER_COLLECTION, ACC_NOTES_PAYABLE)
COMPANY_ACCOUNT_ROLES = (
	ACC_BANK_CHARGES,
	ACC_WRITE_OFF,
	ACC_RETURNED_FEE_INCOME,
	ACC_SETTLEMENT_GAIN,
)

# Balance-sheet accounts that carry cheque balances. They must be pairwise distinct
# across roles, otherwise the GL/status invariant of a cheque cannot be verified.
CLEARING_ACCOUNT_ROLES = CURRENCY_ACCOUNT_ROLES + BANK_ACCOUNT_ROLES

# Deposit-before-due-date policy
DEPOSIT_POLICY_ALLOW = "Allow"
DEPOSIT_POLICY_WARN = "Warn"
DEPOSIT_POLICY_BLOCK = "Block"

# Action when a customer exceeds the returned cheques limit
LIMIT_ACTION_WARN = "Warn"
LIMIT_ACTION_BLOCK = "Block"
