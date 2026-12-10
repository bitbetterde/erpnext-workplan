import frappe
from frappe.utils import today
from hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry import (
	expire_allocation,
	expire_carried_forward_allocation,
)


def process_expired_allocation():
	"""Replaces HRMS' `process_expired_allocation` (daily scheduler job and "Expire Leaves" action).

	HRMS only expires an allocation if it has exactly one ledger entry per kind (carry forwarded / new
	leaves), because it uses a second entry of the same kind as the marker that the expiry entry exists.
	Workplan books every change of an allocation (e.g. a changed workplan) as an additional ledger entry,
	so HRMS never expires those allocations and the "Employee Leave Balance" report shows no expired leaves.

	This implementation sums up all entries of one kind instead and treats an allocation as expired only
	if an expiry entry (is_expired = 1) of that kind exists. The expiry entries themselves are created by
	the HRMS functions, so they look exactly like the ones HRMS creates:

	- carry forwarded leaves of leave types with `expire_carry_forwarded_leaves_after_days` expire after
	  their own end date, separately from the new leaves
	- otherwise the whole remaining balance expires with the new leaves at the end of the allocation

	Like in HRMS the expiry entry is the marker: ledger entries added to an allocation after it expired do
	not expire anymore (not relevant for Workplan, which only recalculates the current and the next year).
	"""
	leave_types_with_cf_expiry = set(
		frappe.get_all(
			"Leave Type", filters={"expire_carry_forwarded_leaves_after_days": (">", 0)}, pluck="name"
		)
	)

	for allocation in get_allocations_to_expire():
		if allocation.is_carry_forward:
			if allocation.leave_type in leave_types_with_cf_expiry:
				expire_carried_forward_allocation(allocation)
		else:
			expire_allocation(allocation)


def get_allocations_to_expire() -> list[dict]:
	"""Not yet expired parts (carry forwarded / new leaves) of allocations whose end date has passed, one row
	per allocation and kind with the summed up leaves. Ordered by end date (carry forwarded first), because
	the remaining balance of an allocation is calculated from all older ledger entries.

	The carry forward is also considered expired if the new leaves are: their expiry entry covers the whole
	remaining balance including the carry forward (leave types without separate carry forward expiry). This
	prevents a second expiry if `expire_carry_forwarded_leaves_after_days` is set later."""
	return frappe.db.sql(
		"""
		SELECT
			l.transaction_name AS name, l.transaction_type, l.employee, l.leave_type, l.is_carry_forward,
			SUM(l.leaves) AS leaves, MIN(l.from_date) AS from_date, MAX(l.to_date) AS to_date
		FROM `tabLeave Ledger Entry` l
		WHERE
			l.docstatus = 1
			AND l.transaction_type = 'Leave Allocation'
			AND l.is_expired = 0
			AND NOT EXISTS (
				SELECT e.name
				FROM `tabLeave Ledger Entry` e
				WHERE
					e.transaction_name = l.transaction_name
					AND e.transaction_type = 'Leave Allocation'
					AND e.docstatus = 1
					AND e.is_expired = 1
					AND (e.is_carry_forward = l.is_carry_forward OR e.is_carry_forward = 0)
			)
		GROUP BY l.transaction_name, l.transaction_type, l.employee, l.leave_type, l.is_carry_forward
		HAVING MAX(l.to_date) < %(today)s
		ORDER BY MAX(l.to_date), l.is_carry_forward DESC
		""",
		{"today": today()},
		as_dict=True,
	)
