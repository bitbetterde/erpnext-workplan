import frappe
from frappe.utils import add_days, flt, getdate
from hrms.hr.doctype.leave_allocation.leave_allocation import (
	LeaveAllocation,
	get_unused_leaves,
	validate_carry_forward,
)
from hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry import create_leave_ledger_entry

from workplan.workplan.overrides.parental_leave import (
	calc_parental_leave_reduction,
	get_carry_forward_expiry_date,
	is_allocation_carry_forward_protected,
	is_carry_forward_amount_protected,
)


def update_all_allocations(employee_doc, method, *, ignore_permissions=False):
	"""Recalculates the allocations of the current and the next year. `ignore_permissions` only for callers
	that already checked the permission of the user for the triggering action (see parental_leave)."""
	if getattr(frappe.local, "workplan_patch_running", False):
		return
	today = getdate()
	next_year = today.year + 1
	first_day_next_year = getdate(f"{next_year}-01-01")
	first_day_this_year = getdate(f"{today.year}-01-01")
	for first_day_of_year in (first_day_this_year, first_day_next_year):
		update_allocation_for_year(
			employee_doc, first_day_of_year, today, ignore_permissions=ignore_permissions
		)


def update_allocation_for_year(employee_doc, first_day_of_year_date, today, *, ignore_permissions=False):
	last_day_of_year_date = getdate(f"{first_day_of_year_date.year}-12-31")
	last_day_last_year_date = getdate(f"{first_day_of_year_date.year - 1}-12-31")
	leave_types = frappe.get_all("Leave Type")
	for lt in leave_types:
		leave_type_doc = frappe.get_doc("Leave Type", lt.name)
		if leave_type_doc.custom_automatic_allocation and leave_type_doc.is_lwp != 1:
			allocation_name = get_allocation_name(
				employee_doc.name, leave_type_doc.name, last_day_of_year_date
			)
			if leave_type_doc.custom_automatic_allocation_calculation_:
				new_allocation_value, carry_forward_days = calc_allocation_value(
					employee_doc, first_day_of_year_date, leave_type_doc.name
				)
				if new_allocation_value:
					update_allocation(
						allocation_name,
						new_allocation_value,
						carry_forward_days,
						employee_doc.name,
						leave_type_doc.name,
						first_day_of_year_date.year,
						ignore_permissions=ignore_permissions,
					)
				elif allocation_name:
					# no allocation leads to deletion
					remove_allocation(allocation_name, ignore_permissions=ignore_permissions)
			else:
				if leave_type_doc.is_carry_forward and first_day_of_year_date.year == today.year:
					carry_forward_days = get_carry_forward_days(
						employee_doc,
						leave_type_doc.name,
						last_day_last_year_date,
						first_day_of_year_date.year,
					)
					update_allocation(
						allocation_name,
						carry_forward_days,
						carry_forward_days,
						employee_doc.name,
						leave_type_doc.name,
						first_day_of_year_date.year,
						ignore_permissions=ignore_permissions,
					)
				else:
					update_allocation(
						allocation_name,
						0,
						0,
						employee_doc.name,
						leave_type_doc.name,
						first_day_of_year_date.year,
						ignore_permissions=ignore_permissions,
					)


def get_carry_forward_days(employee_doc, leave_type, from_year_date, to_year):
	"""Carry forwarded leaves into `to_year` (int): the already booked carry forward or, if there is none yet,
	the unused leaves of the allocation that covers `from_year_date`. The maximum carry forward does not apply
	if there is parental leave in the previous year (§ 17 Abs. 2 BEEG, see is_carry_forward_amount_protected).
	If the carry forward into the previous year was protected and there is no parental leave in the previous
	year, the unused protected carry forward expires (December 31st of the year after the parental leave): only
	the new leaves of the previous year are carried forward. Parental leave in `to_year` only protects the
	booked carry forward from expiry, not its amount."""
	to_year_first_day = getdate(f"{to_year}-01-01")
	to_year_last_day = getdate(f"{to_year}-12-31")
	# expiry entries (is_expired = 1) are carry forward entries as well, but must not reduce the booked value
	carry_forward = frappe.get_all(
		"Leave Ledger Entry",
		["leaves"],
		filters={
			"employee": employee_doc.name,
			"leave_type": leave_type,
			"from_date": ("<=", to_year_last_day),
			"to_date": (">=", to_year_first_day),
			"is_carry_forward": 1,
			"is_expired": 0,
			"docstatus": 1,
		},
	)
	if carry_forward:
		return sum(flt(entry.leaves) for entry in carry_forward)
	unused_leaves = 0.0
	from_allocation_name = get_allocation_name(employee_doc.name, leave_type, from_year_date)
	if from_allocation_name:
		from_allocation_doc = frappe.get_doc("Leave Allocation", from_allocation_name)
		unused_leaves = get_unused_leaves(
			employee_doc.name, leave_type, from_allocation_doc.from_date, from_allocation_doc.to_date
		)
		amount_protected = is_carry_forward_amount_protected(employee_doc.name, to_year)
		if (
			unused_leaves
			and from_allocation_doc.get("custom_carry_forward_protected")
			and not amount_protected
		):
			# § 17 Abs. 2 BEEG: the protected carry forward expires at the end of its year, only the new leaves
			# of that year are carried forward regularly; leaves taken count against the carry forward first
			unused_leaves = min(unused_leaves, max(get_booked_new_leaves(from_allocation_doc), 0))
		if unused_leaves:
			max_carry_forwarded_leaves = frappe.db.get_value(
				"Leave Type", leave_type, "maximum_carry_forwarded_leaves"
			)
			if (
				max_carry_forwarded_leaves
				and unused_leaves > flt(max_carry_forwarded_leaves)
				and not amount_protected
			):
				unused_leaves = flt(max_carry_forwarded_leaves)
	return unused_leaves


def get_booked_new_leaves(allocation_doc) -> float:
	"""New leaves of the allocation without its carry forward (`new_leaves_allocated` - `custom_carried_forward`),
	summed up from its ledger entries. Not read from the allocation: HRMS (>= 15.64) sets `new_leaves_allocated`
	and `total_leaves_allocated` to 0 when the allocation expires (expire_allocation), the ledger entries are kept.
	The expiry entries (is_expired = 1) are not part of the new leaves."""
	entries = frappe.get_all(
		"Leave Ledger Entry",
		fields=["leaves"],
		filters={
			"transaction_type": "Leave Allocation",
			"transaction_name": allocation_doc.name,
			"employee": allocation_doc.employee,
			"leave_type": allocation_doc.leave_type,
			"is_carry_forward": 0,
			"is_expired": 0,
			"docstatus": 1,
		},
	)
	return sum(flt(entry.leaves) for entry in entries)


def insert_new_allocation(
	employee_name, leave_type, allocation_value, year, carry_forward_days=0, *, ignore_permissions=False
):
	"""`carry_forward_days` are part of `allocation_value` (like on update) and are booked as carry forward on
	submit (see CustomLeaveAllocation.create_leave_ledger_entry), not as new leaves."""
	end = getdate(f"{year}-12-31")
	start = getdate(f"{year}-01-01")
	allocation_doc = frappe.get_doc(
		{
			"doctype": "Leave Allocation",
			"employee": employee_name,
			"leave_type": leave_type,
			"from_date": start,
			"to_date": end,
			"total_leaves_allocated": allocation_value,
			"new_leaves_allocated": allocation_value,
			"custom_carried_forward": carry_forward_days,
			"docstatus": 1,
		}
	)
	allocation_doc.flags.workplan_book_carry_forward = True
	allocation_doc.insert(ignore_permissions=ignore_permissions)


def remove_allocation(allocation_name, *, ignore_permissions=False):
	"""Removes a submitted allocation whose value dropped to 0.

	HRMS does not allow allocations with 0 leaves (except for earned/compensatory leave types) and
	submitted documents cannot be deleted directly, so the allocation is cancelled first (which removes
	its Leave Ledger Entries via HRMS) and deleted afterwards."""
	allocation_doc = frappe.get_doc("Leave Allocation", allocation_name)
	allocation_doc.flags.ignore_permissions = ignore_permissions
	if allocation_doc.docstatus == 1:
		allocation_doc.cancel()
	frappe.delete_doc("Leave Allocation", allocation_doc.name, ignore_permissions=ignore_permissions)


def update_allocation(
	allocation_name,
	new_allocated_value,
	carry_forward_days,
	employee_name,
	leave_type,
	year,
	*,
	ignore_permissions=False,
):
	if allocation_name:
		allocation_doc = frappe.get_doc("Leave Allocation", allocation_name)
		allocation_doc.new_leaves_allocated = new_allocated_value
		if not flt(allocation_doc.custom_carried_forward) > 0:
			allocation_doc.custom_carried_forward = carry_forward_days
		allocation_doc.save(ignore_permissions=ignore_permissions)
	else:
		insert_new_allocation(
			employee_name,
			leave_type,
			new_allocated_value,
			year,
			carry_forward_days,
			ignore_permissions=ignore_permissions,
		)


def get_allocation_name(employee_name, leave_type, date):
	allocations = frappe.get_all(
		"Leave Allocation",
		filters={
			"employee": employee_name,
			"leave_type": leave_type,
			"docstatus": 1,
			"from_date": ("<=", date),
			"to_date": (">=", date),
		},
	)
	if allocations:
		return allocations[0].name
	return None


def fraction_of_year(start, end):
	end = getdate(end)
	start = getdate(start)
	days = (end - start).days + 1
	return days / 365


def get_current_workplan(employee_doc, date):
	workplans = employee_doc.custom_workplans
	for w in workplans:
		start = getdate(w.start) if w.start else None
		end = getdate(w.end) if w.end else None
		date = getdate(date)
		if end and start <= date <= end:
			return w
		if start <= date and not end:
			return w
	return None


def get_next_workplan(employee_doc, date):
	date = getdate(date)
	workplans = employee_doc.custom_workplans

	valid_workplans = []
	for w in workplans:
		start = getdate(w.start)
		if start >= date:
			valid_workplans.append((start, w))

	if not valid_workplans:
		return None

	next_workplan = min(valid_workplans, key=lambda x: x[0])[1]
	return next_workplan


def get_policy_value(workplan, leave_type):
	policy = frappe.get_doc("Leave Policy", workplan.policy)
	details = frappe.get_all(
		"Leave Policy Detail",
		filters={
			"parent": policy.name,
			"parenttype": "Leave Policy",
			"parentfield": "leave_policy_details",
			"leave_type": leave_type,
		},
		fields=["annual_allocation"],
	)
	if details:
		return details[0].annual_allocation
	return 0


def resolve_end(end, year):
	if end:
		return end
	return getdate(f"{year}-12-31")


def calc_allocation_value(employee_doc, from_date, leave_type):
	days_allocated = 0
	today = getdate()
	last_day = getdate(f"{from_date.year}-12-31")
	workplan = get_current_workplan(employee_doc, from_date)
	leave_type_doc = frappe.get_doc("Leave Type", leave_type)
	if not workplan:
		workplan = get_next_workplan(employee_doc, from_date)
	if workplan:
		end = resolve_end(workplan.end, from_date.year)
		while workplan and getdate(workplan.start) <= last_day:
			start = getdate(workplan.start)
			if start < from_date:
				start = from_date
			end = resolve_end(workplan.end, from_date.year)
			work_hours = calc_workplan_sum(workplan)
			if add_days(getdate(end), 1).year != from_date.year:
				time_share = fraction_of_year(start, last_day)
			else:
				time_share = fraction_of_year(start, end)

			days_allocated_in_workplan = (
				time_share * get_policy_value(workplan, leave_type) * (work_hours / 40)
			)
			days_allocated += days_allocated_in_workplan
			workplan = get_next_workplan(employee_doc, end)

	# § 17 Abs. 1 BEEG: 1/12 less for every full month of parental leave (rounded against float noise)
	reduction = calc_parental_leave_reduction(employee_doc, from_date.year, leave_type)
	if reduction:
		days_allocated = max(flt(days_allocated - reduction, 9), 0)

	allocation_doc = get_allocation_doc(employee_doc.name, leave_type_doc.name, last_day)

	# if the allocation has carry_forward already set (only human created allocations) no additional carry forward is set
	carry_forward_days = 0
	if (
		leave_type_doc.is_carry_forward
		and from_date.year == today.year
		and not (allocation_doc and allocation_doc.carry_forward == 1)
	):
		last_day_last_year = getdate(f"{from_date.year - 1}-12-31")
		carry_forward_days = get_carry_forward_days(
			employee_doc, leave_type, last_day_last_year, from_date.year
		)
		days_allocated += carry_forward_days

	if days_allocated:
		return days_allocated, carry_forward_days
	return 0, 0


def calc_workplan_sum(workplan) -> float:
	return sum([workplan.monday, workplan.tuesday, workplan.wednesday, workplan.thursday, workplan.friday])


def get_allocation_doc(employee_name, leave_type, date):
	allocation_name = get_allocation_name(employee_name, leave_type, date)

	allocation_doc = None
	if allocation_name:
		allocation_doc = frappe.get_doc("Leave Allocation", allocation_name)

	return allocation_doc


def on_update_after_submit(leave_allocation: LeaveAllocation, method):
	custom_update_leave_ledger_entries(leave_allocation, True)


def custom_update_leave_ledger_entries(leave_allocation: LeaveAllocation, submit=True):
	leave_allocation.validate_earned_leave_update()
	leave_allocation.validate_against_leave_applications()

	# recalculate total leaves allocated
	leave_allocation.total_leaves_allocated = flt(leave_allocation.unused_leaves) + flt(
		leave_allocation.new_leaves_allocated
	)

	leaves_to_be_added = flt(
		(leave_allocation.new_leaves_allocated - leave_allocation.get_existing_leave_count()),
		leave_allocation.precision("new_leaves_allocated"),
	)

	if flt(leave_allocation.custom_carried_forward):
		# without the expiry entries (is_expired = 1): expired carry forwarded leaves are booked, not missing
		entries = frappe.get_all(
			"Leave Ledger Entry",
			fields=["leaves"],
			filters={
				"transaction_type": "Leave Allocation",
				"leave_type": leave_allocation.leave_type,
				"transaction_name": leave_allocation.name,
				"is_carry_forward": 1,
				"is_expired": 0,
				"docstatus": 1,
				"employee": leave_allocation.employee,
			},
		)
		existing_carried_forward = sum(entry.leaves for entry in entries)
		if not existing_carried_forward:
			leaves_to_be_added = leaves_to_be_added - book_carry_forward(leave_allocation, submit)
		else:
			leaves_to_be_added = leaves_to_be_added - flt(existing_carried_forward)

	if leaves_to_be_added:
		args = dict(
			leaves=leaves_to_be_added,
			from_date=leave_allocation.from_date,
			to_date=leave_allocation.to_date,
			is_carry_forward=0,
		)
		create_leave_ledger_entry(leave_allocation, args, submit)
		leave_allocation.db_update()


def book_carry_forward(leave_allocation: LeaveAllocation, submit=True) -> float:
	"""Books `custom_carried_forward` (part of new_leaves_allocated) as carry forward ledger entry, used on update
	(custom_update_leave_ledger_entries) and on insert (CustomLeaveAllocation.create_leave_ledger_entry).
	Whether it is protected by parental leave is decided now and stored: the expiry reads the flag. Parental
	leave approved or cancelled later decides it again (see parental_leave.refresh_carry_forward_protection).
	Returns the booked leaves."""
	carry_forward = flt(leave_allocation.custom_carried_forward)
	protected = is_allocation_carry_forward_protected(leave_allocation)
	args = dict(
		leaves=carry_forward,
		from_date=leave_allocation.from_date,
		to_date=get_carry_forward_expiry_date(leave_allocation, protected),
		is_carry_forward=1,
	)
	create_leave_ledger_entry(leave_allocation, args, submit)
	leave_allocation.db_set("custom_carry_forward_protected", int(protected), update_modified=False)
	return carry_forward
