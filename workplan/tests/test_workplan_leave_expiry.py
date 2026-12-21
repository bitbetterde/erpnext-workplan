import datetime

import frappe
import hrms.hr.doctype.leave_allocation.leave_allocation as hrms_leave_allocation
import hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry as hrms_leave_ledger_entry
from frappe.utils import add_days, getdate
from hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry import create_leave_ledger_entry
from hrms.hr.report.employee_leave_balance.employee_leave_balance import execute as employee_leave_balance

from workplan.tests.utils import (
	CARRY_LEAVE_TYPE,
	CARRY_MAX_DAYS,
	CARRY_POLICY,
	COMPANY,
	HALF_TIME,
	LEAVE_TYPE,
	MONDAY,
	WorkplanTestCase,
	first_day,
	frozen_today,
	get_allocation,
	last_day,
	ledger_entries,
	ledger_sum,
	make_approved_leave_application,
	make_employee,
	nth_weekday,
	sorted_workplans,
	workplan_row,
)
from workplan.utils import HRMS_LEAVE_LEDGER_ENTRY_MODULE, get_original_hrms_function
from workplan.workplan.overrides import leave_ledger_entry as workplan_leave_ledger_entry
from workplan.workplan.overrides.leave_allocation_new import (
	get_carry_forward_days,
	update_allocation_for_year,
)
from workplan.workplan.overrides.leave_ledger_entry import process_expired_allocation

SCHEDULER_PATH = f"{HRMS_LEAVE_LEDGER_ENTRY_MODULE}.process_expired_allocation"


def hrms_process_expired_allocation():
	return get_original_hrms_function("process_expired_allocation", HRMS_LEAVE_LEDGER_ENTRY_MODULE)()


def expiry_entries(allocation_name):
	return [
		(round(e.leaves, 3), e.from_date, e.is_carry_forward)
		for e in ledger_entries(allocation_name)
		if e.is_expired
	]


class TestExpiryPatch(WorkplanTestCase):
	def test_process_expired_allocation_is_patched(self):
		replacement = workplan_leave_ledger_entry.process_expired_allocation
		self.assertIs(hrms_leave_ledger_entry.process_expired_allocation, replacement)
		self.assertIs(hrms_leave_allocation.process_expired_allocation, replacement)
		# the scheduler resolves the job by its path when it runs it
		self.assertIs(frappe.get_attr(SCHEDULER_PATH), replacement)
		scheduled = [path for paths in frappe.get_hooks("scheduler_events").values() for path in paths]
		self.assertIn(SCHEDULER_PATH, scheduled)

	def test_original_is_kept(self):
		self.assertEqual(
			get_original_hrms_function("process_expired_allocation", HRMS_LEAVE_LEDGER_ENTRY_MODULE).__module__,
			HRMS_LEAVE_LEDGER_ENTRY_MODULE,
		)


class TestLeaveExpiry(WorkplanTestCase):
	def test_allocation_with_multiple_entries_expires(self):
		"""A workplan change books an additional ledger entry, HRMS then never expires the allocation."""
		employee = make_employee("Expiry Workplan Change", [workplan_row(first_day(self.year))])
		sorted_workplans(employee)[0].end = datetime.date(self.year, 6, 30)
		employee.append("custom_workplans", workplan_row(datetime.date(self.year, 7, 1), hours=HALF_TIME))
		employee.save()

		allocation = get_allocation(employee.name, LEAVE_TYPE, self.year)
		new_leave_entries = [e for e in ledger_entries(allocation.name) if not e.is_carry_forward]
		self.assertGreater(len(new_leave_entries), 1)

		monday = nth_weekday(self.year, 2, MONDAY)
		make_approved_leave_application(employee.name, LEAVE_TYPE, monday, add_days(monday, 2))
		remaining = ledger_sum(allocation.name) - 3

		with frozen_today(datetime.date(self.next_year, 1, 2)):
			hrms_process_expired_allocation()
			self.assertEqual(expiry_entries(allocation.name), [])

			process_expired_allocation()
			process_expired_allocation()

		self.assertEqual(expiry_entries(allocation.name), [(round(-remaining, 3), last_day(self.year), 0)])

		_columns, data, *_ = employee_leave_balance(
			frappe._dict(
				from_date=first_day(self.year),
				to_date=last_day(self.year),
				company=COMPANY,
				employee=employee.name,
				consolidate_leave_types=0,
			)
		)
		row = next(r for r in data if r.get("employee") == employee.name and r.leave_type == LEAVE_TYPE)
		self.assertFloatEqual(row.leaves_allocated, ledger_sum(allocation.name, is_expired=0))
		self.assertFloatEqual(row.leaves_taken, 3)
		self.assertFloatEqual(row.leaves_expired, remaining)
		self.assertFloatEqual(row.closing_balance, 0)

	def test_carry_forward_with_multiple_entries_expires(self):
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 90)
		employee = make_employee(
			"Expiry Carry Forward", [workplan_row(first_day(self.year), policy=CARRY_POLICY)]
		)
		allocation = get_allocation(employee.name, CARRY_LEAVE_TYPE, self.year)
		expiry = datetime.date(self.year, 3, 31)
		for leaves in (3, 2):
			create_leave_ledger_entry(
				allocation,
				dict(leaves=leaves, from_date=first_day(self.year), to_date=expiry, is_carry_forward=1),
			)
		monday = nth_weekday(self.year, 2, MONDAY)
		make_approved_leave_application(employee.name, CARRY_LEAVE_TYPE, monday, monday)

		with frozen_today(add_days(expiry, 1)):
			hrms_process_expired_allocation()
			self.assertEqual(expiry_entries(allocation.name), [])

			process_expired_allocation()
			process_expired_allocation()

		# 5 carried forward - 1 day taken until the expiry, the new leaves do not expire yet
		self.assertEqual(expiry_entries(allocation.name), [(-4, expiry, 1)])

	def test_same_result_as_hrms_for_single_entries(self):
		"""Allocations with one entry per kind are expired exactly like HRMS does."""
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 90)
		employee = make_employee("Expiry Single", [workplan_row(first_day(self.year), policy=CARRY_POLICY)])
		allocation = get_allocation(employee.name, CARRY_LEAVE_TYPE, self.year)
		expiry = datetime.date(self.year, 3, 31)
		create_leave_ledger_entry(
			allocation, dict(leaves=4, from_date=first_day(self.year), to_date=expiry, is_carry_forward=1)
		)
		monday = nth_weekday(self.year, 2, MONDAY)
		make_approved_leave_application(employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 1))
		monday = nth_weekday(self.year, 5, MONDAY)
		make_approved_leave_application(employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 4))

		# first the carry forward expires, at the end of the year the new leaves
		for today in (add_days(expiry, 1), datetime.date(self.next_year, 1, 2)):
			with frozen_today(today):
				frappe.db.savepoint("expiry")
				hrms_process_expired_allocation()
				expected = expiry_entries(allocation.name)
				frappe.db.rollback(save_point="expiry")

				process_expired_allocation()
				self.assertEqual(expiry_entries(allocation.name), expected)

		self.assertEqual(expiry_entries(allocation.name), [(-2, expiry, 1), (-15, last_day(self.year), 0)])

	def test_no_second_expiry_if_carry_forward_expiry_is_set_later(self):
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 0)
		employee = make_employee("Expiry Set Later", [workplan_row(first_day(self.year), policy=CARRY_POLICY)])
		allocation = get_allocation(employee.name, CARRY_LEAVE_TYPE, self.year)
		create_leave_ledger_entry(
			allocation,
			dict(leaves=4, from_date=first_day(self.year), to_date=last_day(self.year), is_carry_forward=1),
		)
		with frozen_today(datetime.date(self.next_year, 1, 2)):
			process_expired_allocation()
			# the whole remaining balance including the carry forward expires with the new leaves
			expired = expiry_entries(allocation.name)
			self.assertEqual(len(expired), 1)
			self.assertFloatEqual(-expired[0][0], ledger_sum(allocation.name, is_expired=0))

			frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 90)
			process_expired_allocation()
			self.assertEqual(expiry_entries(allocation.name), expired)

	def test_allocation_with_only_carry_forward_expires(self):
		"""Without separate carry forward expiry the carry forward expires with the new leaves: an allocation
		without new leaves (no workplan in that year) has to expire on its own, exactly once."""
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 0)
		employee = make_employee(
			"Expiry Only Carry Forward",
			[workplan_row(first_day(self.year), last_day(self.year), policy=CARRY_POLICY)],
		)
		with frozen_today(first_day(self.next_year)):
			update_allocation_for_year(
				frappe.get_doc("Employee", employee.name), first_day(self.next_year), getdate()
			)
		allocation = get_allocation(employee.name, CARRY_LEAVE_TYPE, self.next_year)
		self.assertEqual({e.is_carry_forward for e in ledger_entries(allocation.name)}, {1})
		self.assertFloatEqual(ledger_sum(allocation.name), CARRY_MAX_DAYS)

		with frozen_today(datetime.date(self.next_year + 1, 1, 2)):
			process_expired_allocation()
			process_expired_allocation()
		self.assertEqual(expiry_entries(allocation.name), [(-CARRY_MAX_DAYS, last_day(self.next_year), 0)])
		self.assertTrue(frappe.db.get_value("Leave Allocation", allocation.name, "expired"))
		# the expiry entry does not reduce the unused leaves: carried forward again
		self.assertFloatEqual(
			get_carry_forward_days(employee, CARRY_LEAVE_TYPE, last_day(self.next_year), self.next_year + 1),
			CARRY_MAX_DAYS,
		)


class TestSaveAfterCarryForwardExpiry(WorkplanTestCase):
	"""Saving an employee recalculates the allocations of the current year. Expired carry forwarded leaves
	must not be booked again (the expiry entry is a carry forward entry as well)."""

	def setUp(self):
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 90)
		self.employee = make_employee(
			f"Save After Expiry {self._testMethodName}",
			[workplan_row(first_day(self.year), policy=CARRY_POLICY)],
		)
		monday = nth_weekday(self.year, 3, MONDAY)
		make_approved_leave_application(self.employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 2))
		# yearly cronjob on January 1st: books the carry forward (valid until March 31st)
		with frozen_today(first_day(self.next_year)):
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(self.next_year), getdate()
			)
		self.allocation = get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year)
		self.carry_forward = ledger_sum(self.allocation.name, is_carry_forward=1)
		self.assertFloatEqual(self.carry_forward, CARRY_MAX_DAYS)
		self.expiry = datetime.date(self.next_year, 3, 31)

	def expire_and_save(self):
		with frozen_today(add_days(self.expiry, 2)):
			process_expired_allocation()
			entries_before = ledger_entries(self.allocation.name)

			frappe.get_doc("Employee", self.employee.name).save()
			frappe.get_doc("Employee", self.employee.name).save()

			self.assertEqual(ledger_entries(self.allocation.name), entries_before)
			self.assertFloatEqual(
				get_carry_forward_days(
					frappe.get_doc("Employee", self.employee.name),
					CARRY_LEAVE_TYPE,
					last_day(self.year),
					self.next_year,
				),
				self.carry_forward,
			)
		return entries_before

	def test_fully_expired_carry_forward_is_not_booked_again(self):
		self.expire_and_save()
		self.assertEqual(expiry_entries(self.allocation.name), [(-CARRY_MAX_DAYS, self.expiry, 1)])

	def test_partly_expired_carry_forward_is_not_booked_again(self):
		monday = nth_weekday(self.next_year, 2, MONDAY)
		make_approved_leave_application(self.employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 1))
		self.expire_and_save()
		self.assertEqual(expiry_entries(self.allocation.name), [(-(CARRY_MAX_DAYS - 2), self.expiry, 1)])
