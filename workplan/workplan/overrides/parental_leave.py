"""Parental leave (Elternzeit) in the vacation calculation, § 17 BEEG.

- § 17 Abs. 1: the annual vacation is reduced by 1/12 for every full calendar month of parental leave. Only
  the vacation (REDUCED_LEAVE_TYPES), other automatically calculated leave types are not reduced.
- § 17 Abs. 2: the remaining vacation the employee could not take before the parental leave is granted after
  it. Two checks:
  - Expiry (is_carry_forward_protected): carried forward vacation does not expire at the regular carry forward
    expiry if there is parental leave in the previous year or before that expiry. It stays valid until the
    end of the allocation.
  - Amount (is_carry_forward_amount_protected): the carry forward is not limited by the maximum carry forward
    and the protected carry forward of the previous year is carried forward again only if there is parental
    leave in the previous year. Leaves above the maximum, and a protected carry forward without parental leave
    in the previous year, have expired on December 31st, before parental leave that starts in the new year.
  The protected carry forward expires at the end of the last year it is protected in (December 31st of the
  year after the parental leave): only the new leaves of that year are carried forward regularly.

The amount of the carry forward is determined once, when it is booked on January 1st: the previous year is
closed from then on, so it only depends on parental leave in the previous year and not on when parental leave
of the new year is approved. Whether it is protected from expiry is stored on the allocation
(`custom_carry_forward_protected`), the expiry reads that flag. Parental leave approved or cancelled later
changes the allocations of the current and the next year (§ 17 Abs. 1) and, as long as the carry forward has
not expired, its protection: the flag and the end date of its ledger entries (see
refresh_carry_forward_protection), not its amount. Parental leave of the previous year approved only after
January 1st therefore does not raise the booked amount anymore (rare: § 16 BEEG requires notice 7 weeks ahead).

Parental leave is recorded as approved Leave Application of the leave type "Parental leave" (an LWP leave
type, so no allocation is needed). Part-time work during parental leave is a workplan with reduced hours and
no parental leave application, so it does not reduce the vacation.

`leave_allocation_new` imports this module, so its helpers are imported inside the functions here.
"""

import calendar
import datetime

import frappe
from frappe.utils import add_days, flt, getdate

PARENTAL_LEAVE_TYPE = "Parental leave"
# leave types reduced by parental leave (§ 17 Abs. 1 BEEG applies to the vacation only)
REDUCED_LEAVE_TYPES = ("Vacation",)


def is_parental_leave_type(leave_type) -> bool:
	# compared case-insensitively like the database does
	return (leave_type or "").strip().lower() == PARENTAL_LEAVE_TYPE.lower()


def is_reduced_by_parental_leave(leave_type) -> bool:
	# compared case-insensitively like the database does
	return (leave_type or "").strip().lower() in {name.lower() for name in REDUCED_LEAVE_TYPES}


def get_parental_leave_periods(employee, from_date, to_date) -> list[tuple[datetime.date, datetime.date]]:
	"""Approved parental leave overlapping the given period, adjoining and overlapping applications merged
	(e.g. 01.04.-15.04. and 16.04.-30.04. become 01.04.-30.04.)."""
	applications = frappe.get_all(
		"Leave Application",
		filters={
			"employee": employee,
			"leave_type": PARENTAL_LEAVE_TYPE,
			"docstatus": 1,
			"status": "Approved",
			"from_date": ("<=", getdate(to_date)),
			"to_date": (">=", getdate(from_date)),
		},
		fields=["from_date", "to_date"],
		order_by="from_date asc",
	)
	periods = []
	for application in applications:
		start, end = getdate(application.from_date), getdate(application.to_date)
		if periods and start <= add_days(periods[-1][1], 1):
			periods[-1] = (periods[-1][0], max(periods[-1][1], end))
		else:
			periods.append((start, end))
	return periods


def get_full_parental_leave_months(employee, year: int) -> list[tuple[datetime.date, datetime.date]]:
	"""Calendar months of the year that are completely covered by parental leave."""
	periods = get_parental_leave_periods(employee, datetime.date(year, 1, 1), datetime.date(year, 12, 31))
	months = []
	for month in range(1, 13):
		month_start = datetime.date(year, month, 1)
		month_end = datetime.date(year, month, calendar.monthrange(year, month)[1])
		if any(start <= month_start and month_end <= end for start, end in periods):
			months.append((month_start, month_end))
	return months


def calc_parental_leave_reduction(employee_doc, year: int, leave_type) -> float:
	"""1/12 of the annual allocation for every full month of parental leave. The annual allocation is the
	one of the workplan valid in that month (policy value * weekly hours / 40), weighted by days if the
	workplan changes within the month, and scaled like the allocation itself (fraction_of_year: 366/365 in
	leap years), so twelve months of parental leave remove the whole allocation. 0 for leave types other than
	REDUCED_LEAVE_TYPES."""
	if not is_reduced_by_parental_leave(leave_type):
		return 0.0

	from workplan.workplan.overrides.leave_allocation_new import (
		calc_workplan_sum,
		fraction_of_year,
		get_policy_value,
	)

	year_share = fraction_of_year(datetime.date(year, 1, 1), datetime.date(year, 12, 31))
	reduction = 0.0
	for month_start, month_end in get_full_parental_leave_months(employee_doc.name, year):
		days_in_month = (month_end - month_start).days + 1
		for workplan in employee_doc.custom_workplans:
			if not workplan.start or not workplan.policy:
				continue
			start = max(getdate(workplan.start), month_start)
			end = min(getdate(workplan.end), month_end) if workplan.end else month_end
			if end < start:
				continue
			share_of_month = ((end - start).days + 1) / days_in_month
			reduction += (
				year_share
				* share_of_month
				* flt(get_policy_value(workplan, leave_type))
				/ 12
				* calc_workplan_sum(workplan)
				/ 40
			)
	return reduction


def get_regular_carry_forward_expiry_date(leave_type, from_date, to_date) -> datetime.date:
	"""End date of carry forwarded leaves without parental leave: after `expire_carry_forwarded_leaves_after_days`
	or with the allocation."""
	expiry_days = frappe.db.get_value("Leave Type", leave_type, "expire_carry_forwarded_leaves_after_days")
	end_date = add_days(from_date, expiry_days - 1) if expiry_days else to_date
	return min(getdate(end_date), getdate(to_date))


def is_carry_forward_protected(employee, leave_type, year: int) -> bool:
	"""Carry forwarded leaves into `year` do not expire at the regular carry forward expiry (§ 17 Abs. 2 BEEG)
	if there is parental leave between January 1st of the previous year and the regular carry forward expiry
	date. Only the expiry: the amount is decided by is_carry_forward_amount_protected."""
	window_end = get_regular_carry_forward_expiry_date(
		leave_type, datetime.date(year, 1, 1), datetime.date(year, 12, 31)
	)
	return bool(get_parental_leave_periods(employee, datetime.date(year - 1, 1, 1), window_end))


def is_carry_forward_amount_protected(employee, year: int) -> bool:
	"""The amount carried forward into `year` is not limited by the maximum carry forward and keeps the protected
	carry forward of the previous year (§ 17 Abs. 2 BEEG) if there is parental leave in the previous year.
	Parental leave starting in `year` does not count: what exceeds the regular carry forward has expired on
	December 31st, before it. Only the closed previous year counts, so the amount booked on January 1st does
	not depend on when parental leave of the new year is approved."""
	return bool(
		get_parental_leave_periods(employee, datetime.date(year - 1, 1, 1), datetime.date(year - 1, 12, 31))
	)


def is_allocation_carry_forward_protected(allocation) -> bool:
	"""Whether the carry forward into the year of the allocation is protected, as of now (see
	is_carry_forward_protected). Only evaluated when the carry forward is booked."""
	return is_carry_forward_protected(
		allocation.employee, allocation.leave_type, getdate(allocation.from_date).year
	)


def get_carry_forward_expiry_date(allocation, protected: bool) -> datetime.date:
	"""End date of the carry forward ledger entries of an allocation, set once when the carry forward is
	booked: protected carry forward runs until the end of the allocation."""
	if protected:
		return getdate(allocation.to_date)
	return get_regular_carry_forward_expiry_date(
		allocation.leave_type, allocation.from_date, allocation.to_date
	)


def on_leave_application_change(leave_application, method):
	"""doc_event of Leave Application (on_submit, on_cancel): recalculates the vacation of the current and the
	next year."""
	if not is_parental_leave_type(leave_application.leave_type):
		return
	if getattr(frappe.local, "workplan_patch_running", False):
		return

	from workplan.workplan.overrides.leave_allocation_new import update_all_allocations

	employee_doc = frappe.get_doc("Employee", leave_application.employee)
	# the allocations follow from the parental leave: whoever may submit or cancel the leave application
	# (e.g. a Leave Approver without permission on Leave Allocation) recalculates them
	update_all_allocations(employee_doc, method, ignore_permissions=True)
	refresh_carry_forward_protection(employee_doc.name)


def refresh_carry_forward_protection(employee):
	"""Decides again whether the booked carry forward of the running allocations is protected, after parental
	leave was approved or cancelled. E.g. parental leave from February 15th approved on January 20th protects
	the carry forward that was booked as regular on January 1st, because it starts before the regular expiry.

	Only the protection changes (flag and end date of the carry forward ledger entries), not the booked amount:
	the previous year is closed on January 1st. A carry forward that has already expired (expiry entry exists)
	is not changed anymore. A carry forward that loses its protection and whose regular end date has already
	passed expires with the next run of process_expired_allocation.

	Only allocations whose carry forward was booked by Workplan (`custom_carried_forward`, see
	book_carry_forward): HRMS' own carry forward of manually created allocations is left as it is."""
	today = getdate()
	allocation_names = frappe.get_all(
		"Leave Ledger Entry",
		filters={
			"employee": employee,
			"transaction_type": "Leave Allocation",
			"is_carry_forward": 1,
			"is_expired": 0,
			"docstatus": 1,
		},
		pluck="transaction_name",
		distinct=True,
	)
	for allocation_name in allocation_names:
		allocation = frappe.get_doc("Leave Allocation", allocation_name)
		if (
			allocation.docstatus != 1
			or not flt(allocation.custom_carried_forward)
			or getdate(allocation.to_date) < today
			or has_expiry_entry(allocation_name)
		):
			continue
		protected = is_allocation_carry_forward_protected(allocation)
		if protected == bool(allocation.custom_carry_forward_protected):
			continue
		frappe.db.set_value(
			"Leave Ledger Entry",
			{
				"transaction_type": "Leave Allocation",
				"transaction_name": allocation_name,
				"is_carry_forward": 1,
				"is_expired": 0,
				"docstatus": 1,
			},
			"to_date",
			get_carry_forward_expiry_date(allocation, protected),
			update_modified=False,
		)
		allocation.db_set("custom_carry_forward_protected", int(protected), update_modified=False)


def has_expiry_entry(allocation_name) -> bool:
	"""Whether the carry forward of the allocation has expired: on its own (is_carry_forward = 1) or with the
	new leaves (is_carry_forward = 0, covers the whole remaining balance), see process_expired_allocation."""
	return bool(
		frappe.db.exists(
			"Leave Ledger Entry",
			{
				"transaction_type": "Leave Allocation",
				"transaction_name": allocation_name,
				"is_expired": 1,
				"docstatus": 1,
			},
		)
	)
