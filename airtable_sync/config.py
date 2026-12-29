"""Declarative field mappings between Django models and Airtable tables.

Each mapping defines:
- table_id: The Airtable table ID
- to_airtable(instance): Convert a Django model instance to AT writable fields
- from_airtable(fields): Convert AT fields to Django field kwargs
"""

from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from membership.models import Member, MembershipPlan

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Table IDs (PLM Members & Studios 2026 base)
# ---------------------------------------------------------------------------

MEMBERS_TABLE_ID = "tbllpqGB2XXuRt6lg"
PLANS_TABLE_ID = "tblx3Mre9zM3asZxW"
SPACES_TABLE_ID = "tblzUObU6ENi4md3H"
LEASES_TABLE_ID = "tblFmX4O4ZoEbFINB"
GUILD_VOTES_TABLE_ID = "tblpefgQUIMdwbLZX"
VOTING_SESSIONS_TABLE_ID = "tblGW2Bo1Mb09qT2y"

# ---------------------------------------------------------------------------
# Enum mappings
# ---------------------------------------------------------------------------

MEMBER_STATUS_TO_AT: dict[str, str] = {
    "invited": "Pending",
    "active": "Active",
    "former": "Former",
    "suspended": "Paused",
}
MEMBER_STATUS_FROM_AT: dict[str, str] = {v: k for k, v in MEMBER_STATUS_TO_AT.items()}

MEMBER_TYPE_TO_AT: dict[str, str] = {
    "standard": "Standard Member",
    "guild_lead": "Guild Lead",
    "work_trade": "Work Trade",
    "employee": "Employee",
    "contractor": "Contractor",
    "volunteer": "Volunteer",
}
MEMBER_TYPE_FROM_AT: dict[str, str] = {v: k for k, v in MEMBER_TYPE_TO_AT.items()}

SPACE_STATUS_TO_AT: dict[str, str] = {
    "available": "Available",
    "occupied": "Occupied",
    "maintenance": "Facility/PLM",
}
SPACE_STATUS_FROM_AT: dict[str, str] = {v: k for k, v in SPACE_STATUS_TO_AT.items()}

LEASE_TYPE_TO_AT: dict[str, str] = {
    "month_to_month": "Month-to-month",
    "annual": "Annual",
}
LEASE_TYPE_FROM_AT: dict[str, str] = {v: k for k, v in LEASE_TYPE_TO_AT.items()}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _decimal_to_float(d: Decimal | None) -> float | None:
    """Convert Decimal to float for Airtable JSON, or None."""
    if d is None:
        return None
    return float(d)


#: One more than the largest amount a price column holds (8 digits, 2 of them cents).
_MONEY_LIMIT = Decimal(1_000_000)


def _money(fields: dict[str, Any], column: str, name: str, record_id: str) -> dict[str, Decimal | None]:
    """``{name: amount}`` for an Airtable currency column, None for an empty one.

    An amount no price column can hold is left out with a warning naming the record, so one mistyped price
    keeps its old value here and never stops the pull for everybody else.
    """
    value = fields.get(column)
    if value is None:
        return {name: None}
    amount = Decimal(str(value))
    if not amount.is_finite() or abs(amount) >= _MONEY_LIMIT - Decimal("0.005"):
        logger.warning("Airtable record %s has a %s out of range; it was left unchanged.", record_id, column)
        return {}
    return {name: amount.quantize(Decimal("0.01"))}


def _str_to_date(s: str | None) -> date | None:
    """Parse an ISO date string from Airtable, or None."""
    if not s:
        return None
    return date.fromisoformat(s)


# ---------------------------------------------------------------------------
# Member mapping
# ---------------------------------------------------------------------------


def member_from_airtable(fields: dict[str, Any], record_id: str = "") -> dict[str, Any]:
    """Convert Airtable Member fields to Django field kwargs.

    Note: Does NOT set membership_plan (requires lookup). Caller must handle that.

    An Airtable Status the map does not know leaves ``status`` out, so the member keeps the
    status they had, and logs a warning naming the record and the value (#409): a silently
    stale status is how a cancelled member keeps signing in.

    Args:
        fields: The Airtable record's fields.
        record_id: The Airtable record id, used only to name the member in a warning.
    """
    display_name = fields.get("Member Name", "")
    legal_name = fields.get("Legal name (if different)", "")

    result: dict[str, Any] = {
        "_pre_signup_email": fields.get("Email", ""),
        "phone": fields.get("Phone", ""),
        "notes": fields.get("Notes", ""),
        "emergency_contact_name": fields.get("Emergency Contact", ""),
        "emergency_contact_phone": fields.get("Emergency Contact Phone", ""),
        "emergency_contact_relationship": fields.get("Emergency Contact Relationship", ""),
        "join_date": _str_to_date(fields.get("Join Date")),
        "cancellation_date": _str_to_date(fields.get("Cancellation Date")),
        # Airtable leaves an empty field out of the record, so a missing one means none (#1894).
        **_money(fields, "Custom Monthly Price", "own_monthly_price", record_id),
        "leaving_reason": fields.get("Reason for leaving", ""),
        # Shown beside the plan only: member_type stays as "Role" below has it (guild voting counts by it).
        "airtable_type": fields.get("Type", ""),
    }

    # If legal name is set, display name is preferred_name; otherwise display name is legal name
    if legal_name:
        result["full_legal_name"] = legal_name
        result["preferred_name"] = display_name
    else:
        result["full_legal_name"] = display_name
        result["preferred_name"] = ""

    at_status = fields.get("Status", "")
    if at_status and at_status in MEMBER_STATUS_FROM_AT:
        result["status"] = MEMBER_STATUS_FROM_AT[at_status]
    elif at_status:
        logger.warning(
            "Airtable member %s (%s) has an unmapped Status %r; their status was left unchanged.",
            record_id or "<no record id>",
            display_name or "<no name>",
            at_status,
        )

    at_role = fields.get("Role", "")
    if at_role and at_role in MEMBER_TYPE_FROM_AT:
        result["member_type"] = MEMBER_TYPE_FROM_AT[at_role]

    return result


#: The fields Manage Memberships may write to a member's Airtable record (#1894), by Member attribute.
MEMBERSHIP_FIELDS: dict[str, str] = {
    "status": "Status",
    "join_date": "Join Date",
    "cancellation_date": "Cancellation Date",
    "membership_plan": "PLAN",
    "own_monthly_price": "Custom Monthly Price",
    "notes": "Notes",
    "leaving_reason": "Reason for leaving",
}


def plan_record_id_from_airtable(fields: dict[str, Any]) -> str:
    """The record id of the plan an Airtable member links to, or "" when they have none."""
    linked = fields.get("PLAN") or [""]
    return str(linked[0])


def membership_to_airtable(member: Member, names: Iterable[str]) -> dict[str, Any]:
    """The Airtable fields holding ``member``'s current values of the attributes in ``names``.

    A guest has no Airtable status, and a plan with no record there cannot be linked, so those are left out.

    Raises:
        KeyError: A name is not in :data:`MEMBERSHIP_FIELDS`, the only fields the portal writes.
    """
    values: dict[str, Any] = {}
    for name in names:
        column = MEMBERSHIP_FIELDS[name]
        if name == "status":
            if member.status in MEMBER_STATUS_TO_AT:
                values[column] = MEMBER_STATUS_TO_AT[member.status]
        elif name == "membership_plan":
            if member.plan is None:
                values[column] = []
            elif member.plan.airtable_record_id:
                values[column] = [member.plan.airtable_record_id]
        elif name == "own_monthly_price":
            values[column] = _decimal_to_float(member.own_monthly_price)
        elif name in ("join_date", "cancellation_date"):
            day = getattr(member, name)
            values[column] = day.isoformat() if day is not None else None
        else:
            values[column] = getattr(member, name)
    return values


def new_member_to_airtable(member: Member) -> dict[str, Any]:
    """Everything a new Airtable record needs: who they are, then every membership field that holds something.

    The names mirror :func:`member_from_airtable`: Member Name is what they go by, and the legal name
    is its own field only when it differs.
    """
    who = {"Member Name": member.preferred_name or member.full_legal_name, "Email": member.primary_email}
    if member.preferred_name:
        who["Legal name (if different)"] = member.full_legal_name
    terms = membership_to_airtable(member, MEMBERSHIP_FIELDS)
    return {**who, **{column: value for column, value in terms.items() if value not in (None, "", [])}}


# ---------------------------------------------------------------------------
# Plan mapping (PLANS table, #1894)
# ---------------------------------------------------------------------------

#: The fields the Plans tab may write to a plan's Airtable record, by MembershipPlan attribute. Never its Stripe
#: Price ID, its deposit or its Members link.
PLAN_FIELDS: dict[str, str] = {"name": "Plan Name", "monthly_price": "Monthly Price"}


def plan_from_airtable(fields: dict[str, Any], record_id: str) -> dict[str, Any]:
    """Convert Airtable plan fields to MembershipPlan field kwargs; ``name`` is "" for the table's blank rows.

    ``record_id`` only names the plan in a warning about an amount that is out of range.
    """
    wants_deposit = bool(fields.get("Deposit Required"))
    return {
        "name": fields.get("Plan Name", "").strip(),
        **_money(fields, "Monthly Price", "monthly_price", record_id),
        **_money(fields if wants_deposit else {}, "Deposit Amount", "deposit_required", record_id),
    }


def plan_to_airtable(plan: MembershipPlan, names: Iterable[str]) -> dict[str, Any]:
    """The Airtable fields holding ``plan``'s current values of the attributes in ``names``."""
    values = {"name": plan.name, "monthly_price": _decimal_to_float(plan.monthly_price)}
    return {PLAN_FIELDS[name]: values[name] for name in names}


# ---------------------------------------------------------------------------
# Space mapping
# ---------------------------------------------------------------------------


def space_to_airtable(space: Any) -> dict[str, Any]:
    """Convert a Space instance to Airtable writable fields."""
    return {
        "Space Code": space.space_id,
        "Designation": space.name,
        "Size (sq ft)": _decimal_to_float(space.size_sqft),
        "Manual Price": _decimal_to_float(space.manual_price),
        "Status": SPACE_STATUS_TO_AT[space.status],
        "Notes": space.notes,
    }


def space_from_airtable(fields: dict[str, Any]) -> dict[str, Any]:
    """Convert Airtable Space fields to Django field kwargs."""
    result: dict[str, Any] = {
        "space_id": fields.get("Space Code", ""),
        "name": fields.get("Designation", ""),
        "notes": fields.get("Notes", ""),
    }

    sqft = fields.get("Size (sq ft)")
    if sqft is not None:
        result["size_sqft"] = Decimal(str(sqft))

    manual_price = fields.get("Manual Price")
    if manual_price is not None:
        result["manual_price"] = Decimal(str(manual_price))

    at_status = fields.get("Status", "")
    if at_status and at_status in SPACE_STATUS_FROM_AT:
        result["status"] = SPACE_STATUS_FROM_AT[at_status]

    return result


# ---------------------------------------------------------------------------
# Lease mapping
# ---------------------------------------------------------------------------


def lease_from_airtable(fields: dict[str, Any]) -> dict[str, Any]:
    """Convert Airtable Lease fields to Django field kwargs.

    Note: Does NOT resolve linked records (Member, Space). Caller must handle FK resolution.
    """
    result: dict[str, Any] = {
        "notes": fields.get("Notes", ""),
        "start_date": _str_to_date(fields.get("Start Date")),
        "end_date": _str_to_date(fields.get("End Date")),
        "deposit_paid_date": _str_to_date(fields.get("Deposit Paid Date")),
    }

    rent = fields.get("Monthly Rent")
    if rent is not None:
        result["monthly_rent"] = Decimal(str(rent))

    deposit = fields.get("Deposit Required")
    if deposit is not None:
        result["deposit_required"] = Decimal(str(deposit))

    at_type = fields.get("Lease Type", "")
    if at_type and at_type in LEASE_TYPE_FROM_AT:
        result["lease_type"] = LEASE_TYPE_FROM_AT[at_type]

    # Store raw linked record IDs for caller to resolve
    result["_member_record_ids"] = fields.get("Member", [])
    result["_space_record_ids"] = fields.get("Space", [])

    return result


# ---------------------------------------------------------------------------
# VotePreference -> Guild Votes mapping (Django -> AT only)
# ---------------------------------------------------------------------------


def vote_preference_to_airtable(vote: Any) -> dict[str, Any]:
    """Convert a VotePreference instance to Airtable Guild Votes fields."""
    return {
        "Member Name": vote.member.greeting_name,
        "Member Airtable ID": vote.member.airtable_record_id or "",
        "Guild 1st": vote.guild_1st.name,
        "Guild 2nd": vote.guild_2nd.name if vote.guild_2nd else "",
        "Guild 3rd": vote.guild_3rd.name if vote.guild_3rd else "",
        "Voted At": vote.updated_at.isoformat() if vote.updated_at else None,
    }


# ---------------------------------------------------------------------------
# FundingSnapshot -> Voting Sessions mapping (Django -> AT only)
# ---------------------------------------------------------------------------


def funding_snapshot_to_airtable(snapshot: Any) -> dict[str, Any]:
    """Convert a FundingSnapshot to Airtable Voting Sessions fields."""
    # Build a summary from the results JSON
    results_summary = ""
    if snapshot.results:
        guilds = snapshot.results.get("guilds", [])
        lines = [f"Pool: ${snapshot.funding_pool}"]
        for g in guilds:
            name = g.get("name", "?")
            amount = g.get("amount", 0)
            pct = g.get("percentage", 0)
            lines.append(f"  {name}: ${amount} ({pct}%)")
        results_summary = "\n".join(lines)

    return {
        "Name": snapshot.cycle_label,
        "Close Date": snapshot.snapshot_at.date().isoformat() if snapshot.snapshot_at else None,
        "Status": "Calculated",
        "Eligible Member Count": snapshot.contributor_count,
        "Votes Cast": snapshot.contributor_count,
        "Results Summary": results_summary,
    }
