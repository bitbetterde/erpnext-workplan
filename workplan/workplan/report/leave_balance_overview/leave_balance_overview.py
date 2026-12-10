# Copyright (c) 2026, bitbetter GmbH and contributors
# For license information, please see license.txt

"""Leave balance per employee and leave type as of a given date (default: today).

For every employee and leave type the Leave Allocation that covers the selected date is evaluated:

- Opening Balance: carry forwarded leaves of the allocation
- Leaves Allocated: newly allocated leaves of the allocation
- Leaves Taken: approved leaves (and encashments) within the allocation period
- Leaves Expired: carry forwarded leaves that were not used up until the carry forward expiry date,
  if that date lies before the selected date
- Closing Balance: Opening Balance + Leaves Allocated - Leaves Taken - Leaves Expired

Expired leaves are calculated directly from the leave ledger instead of relying on the expiry ledger
entries of the HRMS scheduler (`process_expired_allocation`). Those are created one day after the expiry
at the earliest and not at all for allocations with more than one ledger entry per kind (Workplan books
every allocation change as an additional ledger entry). Existing expiry entries are therefore ignored.
"""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

# transaction types that consume leaves of an allocation
USAGE_TRANSACTION_TYPES = ("Leave Application", "Leave Encashment")


def execute(filters=None):
	filters = frappe._dict(filters or {})
	filters.date = getdate(filters.get("date"))
	return get_columns(), get_data(filters)


def get_columns():
	return [
		{
			"label": _("Employee"),
			"fieldname": "employee",
			"fieldtype": "Link",
			"options": "Employee",
			"width": 140,
		},
		{"label": _("Employee Name"), "fieldname": "employee_name", "fieldtype": "Data", "width": 180},
		{
			"label": _("Leave Type"),
			"fieldname": "leave_type",
			"fieldtype": "Link",
			"options": "Leave Type",
			"width": 140,
		},
		{"label": _("Opening Balance"), "fieldname": "opening_balance", "fieldtype": "Float", "width": 130},
		{
			"label": _("Leaves Allocated"),
			"fieldname": "leaves_allocated",
			"fieldtype": "Float",
			"width": 130,
		},
		{"label": _("Leaves Taken"), "fieldname": "leaves_taken", "fieldtype": "Float", "width": 120},
		{"label": _("Leaves Expired"), "fieldname": "leaves_expired", "fieldtype": "Float", "width": 120},
		{"label": _("Closing Balance"), "fieldname": "closing_balance", "fieldtype": "Float", "width": 130},
		{
			"label": _("Carry Forward Expiry"),
			"fieldname": "carry_forward_expiry",
			"fieldtype": "Date",
			"width": 140,
		},
	]


def get_data(filters):
	employees = get_employees(filters)
	if not employees:
		return []

	allocations = get_allocations(filters, list(employees))
	if not allocations:
		return []

	allocation_entries = get_allocation_ledger_entries([a.name for a in allocations])
	usage_entries = get_usage_ledger_entries(allocations)
	precision = cint(frappe.db.get_single_value("System Settings", "float_precision")) or 3

	data = []
	for allocation in allocations:
		key = (allocation.employee, allocation.leave_type)
		balance = calculate_balance(
			allocation_entries.get(allocation.name, []),
			[e for e in usage_entries.get(key, []) if allocation.from_date <= e.from_date <= allocation.to_date],
			filters.date,
		)
		if not any(flt(value, precision) for value in balance.values() if isinstance(value, float | int)):
			# e.g. allocations with 0 leaves that Workplan creates for not calculated leave types
			continue
		row = frappe._dict(
			employee=allocation.employee,
			employee_name=employees[allocation.employee].employee_name,
			leave_type=allocation.leave_type,
			carry_forward_expiry=balance.pop("carry_forward_expiry"),
		)
		row.update({field: flt(value, precision) for field, value in balance.items()})
		data.append(row)

	return sorted(data, key=lambda r: (r.employee_name or "", r.leave_type))


def calculate_balance(allocation_entries, usage_entries, date):
	"""Calculates the balance of one allocation as of `date`.

	allocation_entries: non expired ledger entries of the allocation (is_carry_forward, leaves, to_date)
	usage_entries: ledger entries that consume leaves in the allocation period (leaves < 0, from_date)

	Leaves taken until the carry forward expiry date are consumed from the carry forwarded leaves first
	(same as HRMS, which splits leave applications at the expiry date)."""
	carry_forward_entries = [e for e in allocation_entries if e.is_carry_forward]
	carried_forward = sum(flt(e.leaves) for e in carry_forward_entries)
	allocated = sum(flt(e.leaves) for e in allocation_entries if not e.is_carry_forward)
	taken = -sum(flt(e.leaves) for e in usage_entries)

	carry_forward_expiry = None
	expired = 0.0
	if carry_forward_entries:
		carry_forward_expiry = max(getdate(e.to_date) for e in carry_forward_entries)
		if carry_forward_expiry < getdate(date):
			taken_until_expiry = -sum(
				flt(e.leaves) for e in usage_entries if getdate(e.from_date) <= carry_forward_expiry
			)
			expired = max(carried_forward - taken_until_expiry, 0.0)

	return frappe._dict(
		opening_balance=carried_forward,
		leaves_allocated=allocated,
		leaves_taken=taken,
		leaves_expired=expired,
		closing_balance=carried_forward + allocated - taken - expired,
		carry_forward_expiry=carry_forward_expiry,
	)


def get_employees(filters):
	conditions = {}
	for field in ("company", "department"):
		if filters.get(field):
			conditions[field] = filters.get(field)
	if filters.get("employee"):
		conditions["name"] = filters.employee
	if filters.get("employee_status"):
		conditions["status"] = filters.employee_status

	employees = frappe.get_list("Employee", filters=conditions, fields=["name", "employee_name"])
	return {e.name: e for e in employees}


def get_allocations(filters, employees):
	conditions = {
		"docstatus": 1,
		"employee": ("in", employees),
		"from_date": ("<=", filters.date),
		"to_date": (">=", filters.date),
	}
	if filters.get("leave_type"):
		conditions["leave_type"] = filters.leave_type

	return frappe.get_all(
		"Leave Allocation",
		filters=conditions,
		fields=["name", "employee", "leave_type", "from_date", "to_date"],
	)


def get_allocation_ledger_entries(allocation_names):
	entries = frappe.get_all(
		"Leave Ledger Entry",
		filters={
			"docstatus": 1,
			"transaction_type": "Leave Allocation",
			"transaction_name": ("in", allocation_names),
			"is_expired": 0,
		},
		fields=["transaction_name", "leaves", "from_date", "to_date", "is_carry_forward"],
	)
	result = defaultdict(list)
	for entry in entries:
		result[entry.transaction_name].append(entry)
	return result


def get_usage_ledger_entries(allocations):
	entries = frappe.get_all(
		"Leave Ledger Entry",
		filters={
			"docstatus": 1,
			"transaction_type": ("in", USAGE_TRANSACTION_TYPES),
			"employee": ("in", list({a.employee for a in allocations})),
			"leave_type": ("in", list({a.leave_type for a in allocations})),
			"from_date": ("<=", max(a.to_date for a in allocations)),
			"to_date": (">=", min(a.from_date for a in allocations)),
		},
		fields=["employee", "leave_type", "leaves", "from_date", "to_date"],
	)
	result = defaultdict(list)
	for entry in entries:
		result[(entry.employee, entry.leave_type)].append(entry)
	return result
