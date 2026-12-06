"""Convenience facade for the post-suspension waitlist feature.

The implementation lives in :mod:`domain.waitlist_parsing` (utterance intake)
and :mod:`domain.boarding` (optimization, recommendation and confirmation);
this module re-exports the entry points under the names the desk flow uses.
"""

from domain.boarding import (
    POLICIES,
    Capacity,
    Selection,
    build_plan,
    canonical_request_hash,
    confirm_groups,
    fifo_selection,
    get_confirmation_by_key,
    optimize_selection,
    remaining_capacity,
    resolve_sailing,
    used_capacity,
)
from domain.waitlist_parsing import (
    GroupNeeds,
    extract_needs,
    register_group,
    resolve_route,
)

# Descriptive aliases for the two main operations.
recommend_boarding = build_plan
recommend = build_plan
plan_for_sailing = build_plan
confirm_boarding = confirm_groups
confirm = confirm_groups
create_waitlist_group = register_group
register_waitlist_group = register_group

__all__ = [
    "POLICIES",
    "Capacity",
    "Selection",
    "GroupNeeds",
    "build_plan",
    "recommend_boarding",
    "recommend",
    "plan_for_sailing",
    "confirm_groups",
    "confirm_boarding",
    "confirm",
    "register_group",
    "create_waitlist_group",
    "register_waitlist_group",
    "extract_needs",
    "resolve_route",
    "resolve_sailing",
    "optimize_selection",
    "fifo_selection",
    "used_capacity",
    "remaining_capacity",
    "get_confirmation_by_key",
    "canonical_request_hash",
]
