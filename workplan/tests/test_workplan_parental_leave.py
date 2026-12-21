import datetime
from contextlib import contextmanager
from unittest import mock

import frappe
from frappe.utils import add_days, flt, getdate
from hrms.hr.doctype.leave_allocation.leave_allocation import get_unused_leaves

from workplan.tests.utils import (
	CARRY_ANNUAL,
	CARRY_LEAVE_TYPE,
	CARRY_MAX_DAYS,
	CARRY_POLICY,
	FULL_TIME,
	HALF_TIME,
	LEAVE_TYPE,
	MONDAY,
	PART_TIME_24,
	WorkplanTestCase,
	_ensure_leave_type,
	approve,
	days_in_year,
	expected_allocation,
	expected_reduction,
	first_day,
	frozen_today,
	get_allocation,
	last_day,
	ledger_entries,
	ledger_sum,
	make_approved_leave_application,
	make_employee,
	make_leave_application,
	nth_weekday,
	sorted_workplans,
	workplan_row,
)
from workplan.workplan.overrides.leave_allocation_new import (
	get_booked_new_leaves,
	get_carry_forward_days,
	update_all_allocations,
	remove_allocation,
	update_allocation_for_year,
)
from workplan.workplan.overrides.leave_ledger_entry import process_expired_allocation
from workplan.workplan.overrides.parental_leave import (
	PARENTAL_LEAVE_TYPE,
	get_full_parental_leave_months,
	get_parental_leave_periods,
	is_carry_forward_amount_protected,
	is_carry_forward_protected,
	is_parental_leave_type,
	is_reduced_by_parental_leave,
)

REDUCED_LEAVE_TYPES_PATH = "workplan.workplan.overrides.parental_leave.REDUCED_LEAVE_TYPES"


def date(year, month, day):
	return datetime.date(year, month, day)


@contextmanager
def frozen_now_for_submit(day):
	"""Like frozen_today, with microseconds: submitting a leave application submits Attendance records, whose
	check_if_latest compares `modified` as text ("00:30:00" from the database vs. "00:30:00.000000")."""
	fake_now = datetime.datetime.combine(getdate(day), datetime.time(0, 30, 0, 1))
	with mock.patch("frappe.utils.data.now_datetime", return_value=fake_now):
		yield


class ParentalLeaveTestCase(WorkplanTestCase):
	def assertFloatEqual(self, first, second, places=None, msg=None):
		# the allocation and its parental leave reduction (and the carry forward) are separate ledger entries,
		# each rounded to 3 decimals: their differences add up beyond 3 places, e.g. with 366/365 in leap years
		self.assertAlmostEqual(flt(first), flt(second), delta=0.002, msg=msg)

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		_ensure_leave_type(
			PARENTAL_LEAVE_TYPE,
			is_lwp=1,
			custom_automatic_allocation=0,
			custom_automatic_allocation_calculation_=0,
			is_carry_forward=0,
			include_holiday=0,
		)
		# the test leave types stand in for the "Vacation" leave type, the only one reduced by parental leave
		reduced_leave_types = mock.patch(REDUCED_LEAVE_TYPES_PATH, (LEAVE_TYPE, CARRY_LEAVE_TYPE))
		reduced_leave_types.start()
		cls.addClassCleanup(reduced_leave_types.stop)

	def parental_leave(self, employee, from_date, to_date):
		return make_approved_leave_application(employee, PARENTAL_LEAVE_TYPE, from_date, to_date)

	def make_user(self, email, roles):
		if frappe.db.exists("User", email):
			return email
		# no automatic contact: other apps may forbid contacts created together with a user
		with mock.patch("frappe.core.doctype.user.user.create_contact"):
			frappe.get_doc(
				{
					"doctype": "User",
					"email": email,
					"first_name": email.split("@")[0],
					"send_welcome_email": 0,
					"roles": [{"role": role} for role in roles],
				}
			).insert(ignore_permissions=True)
		return email

	def assertAllocationValue(self, employee, leave_type, year, expected):
		allocation = get_allocation(employee, leave_type, year)
		if flt(expected, 6) <= 0:
			self.assertIsNone(allocation)
			return None
		self.assertIsNotNone(allocation, f"no {leave_type} allocation for {year}")
		self.assertFloatEqual(allocation.new_leaves_allocated, expected)
		self.assertFloatEqual(allocation.total_leaves_allocated, expected)
		# the ledger always matches the allocated value
		self.assertFloatEqual(ledger_sum(allocation.name), expected)
		return allocation


class TestParentalLeaveHelpers(ParentalLeaveTestCase):
	def test_parental_leave_type_is_matched_case_insensitively(self):
		self.assertTrue(is_parental_leave_type("Parental Leave"))
		self.assertTrue(is_parental_leave_type("Parental leave"))
		self.assertFalse(is_parental_leave_type(LEAVE_TYPE))
		self.assertFalse(is_parental_leave_type(None))

	def test_only_vacation_is_reduced_by_parental_leave(self):
		with mock.patch(REDUCED_LEAVE_TYPES_PATH, ("Vacation",)):
			self.assertTrue(is_reduced_by_parental_leave("Vacation"))
			self.assertTrue(is_reduced_by_parental_leave("vacation"))
			self.assertFalse(is_reduced_by_parental_leave(LEAVE_TYPE))
			self.assertFalse(is_reduced_by_parental_leave(None))

	def test_adjoining_applications_are_merged(self):
		employee = make_employee("Parental Helpers", [workplan_row(first_day(self.year))])
		self.parental_leave(employee.name, date(self.year, 4, 1), date(self.year, 4, 15))
		self.parental_leave(employee.name, date(self.year, 4, 16), date(self.year, 5, 10))
		self.parental_leave(employee.name, date(self.year, 9, 1), date(self.year, 9, 30))

		self.assertEqual(
			get_parental_leave_periods(employee.name, first_day(self.year), last_day(self.year)),
			[
				(date(self.year, 4, 1), date(self.year, 5, 10)),
				(date(self.year, 9, 1), date(self.year, 9, 30)),
			],
		)
		self.assertEqual(
			[start.month for start, _end in get_full_parental_leave_months(employee.name, self.year)], [4, 9]
		)


class TestParentalLeaveReduction(ParentalLeaveTestCase):
	"""§ 17 Abs. 1 BEEG: 1/12 of the annual vacation less for every full calendar month of parental leave."""

	def setUp(self):
		self.employee = make_employee(
			f"Parental {self._testMethodName}", [workplan_row(first_day(self.year))]
		)
		self.base = expected_allocation([(first_day(self.year), None, 40, 30)], self.year)

	def test_only_full_months_reduce_the_allocation(self):
		# March and June are partial months, April and May count
		self.parental_leave(self.employee.name, date(self.year, 3, 15), date(self.year, 6, 14))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 2))
		# the next year is not affected
		self.assertAllocationValue(
			self.employee.name,
			LEAVE_TYPE,
			self.next_year,
			expected_allocation([(first_day(self.year), None, 40, 30)], self.next_year),
		)

	def test_partial_months_do_not_reduce_the_allocation(self):
		# March is full, April (30 days) is not
		self.parental_leave(self.employee.name, date(self.year, 3, 1), date(self.year, 4, 29))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 1))

		self.parental_leave(self.employee.name, date(self.year, 9, 15), date(self.year, 10, 14))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 1))

	def test_adjoining_applications_make_a_full_month(self):
		self.parental_leave(self.employee.name, date(self.year, 4, 1), date(self.year, 4, 15))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)

		self.parental_leave(self.employee.name, date(self.year, 4, 16), date(self.year, 4, 30))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 1))

	def test_cancelled_parental_leave_restores_the_allocation(self):
		application = self.parental_leave(self.employee.name, date(self.year, 2, 1), date(self.year, 3, 31))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 2))

		application.reload()
		application.cancel()
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)

	def test_parental_leave_in_the_next_year(self):
		end_of_february = add_days(date(self.next_year, 3, 1), -1)
		self.parental_leave(self.employee.name, date(self.next_year, 1, 1), end_of_february)
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)
		self.assertAllocationValue(
			self.employee.name,
			LEAVE_TYPE,
			self.next_year,
			expected_allocation([(first_day(self.year), None, 40, 30)], self.next_year) - expected_reduction(self.next_year, 2),
		)

	def test_other_leave_types_are_not_reduced(self):
		# § 17 Abs. 1 BEEG applies to the vacation only: other calculated leave types keep their allocation
		with mock.patch(REDUCED_LEAVE_TYPES_PATH, ("Vacation",)):
			self.parental_leave(self.employee.name, date(self.year, 4, 1), date(self.year, 5, 31))
			self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)

	def test_whole_year_parental_leave(self):
		self.parental_leave(self.employee.name, first_day(self.year), last_day(self.year))
		# without carry forward nothing is left, also in leap years: the allocation is removed
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, 0)


class TestParentalLeavePermissions(ParentalLeaveTestCase):
	"""A Leave Approver may submit and cancel leave applications, but has no permission on Leave Allocation.
	The allocations recalculated because of parental leave are still updated, inserted and removed."""

	def setUp(self):
		self.approver = self.make_user("_test_workplan_approver@example.com", ["Employee", "Leave Approver"])
		self.addCleanup(frappe.set_user, "Administrator")
		self.employee = make_employee(
			f"Parental {self._testMethodName}", [workplan_row(first_day(self.year))]
		)
		# HRMS grants the leave approver of the employee access to the leave balance
		self.employee.db_set("leave_approver", self.approver)
		self.base = expected_allocation([(first_day(self.year), None, 40, 30)], self.year)

	def submit_as_approver(self, from_date, to_date):
		application = make_leave_application(self.employee.name, PARENTAL_LEAVE_TYPE, from_date, to_date)
		application.leave_approver = self.approver
		application.insert(ignore_permissions=True)

		frappe.set_user(self.approver)
		self.assertFalse(frappe.has_permission("Leave Allocation", "write"))
		approve(application)
		frappe.set_user("Administrator")
		return application

	def cancel_as_approver(self, application):
		frappe.set_user(self.approver)
		application.reload()
		application.cancel()
		frappe.set_user("Administrator")

	def test_approver_submits_and_cancels_parental_leave(self):
		# allocation updated
		application = self.submit_as_approver(date(self.year, 2, 1), date(self.year, 3, 31))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base - expected_reduction(self.year, 2))

		self.cancel_as_approver(application)
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)

	def test_approver_removes_and_restores_the_allocation(self):
		# whole year: the allocation is removed, on cancel it is inserted again
		application = self.submit_as_approver(first_day(self.year), last_day(self.year))
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, 0)

		self.cancel_as_approver(application)
		self.assertAllocationValue(self.employee.name, LEAVE_TYPE, self.year, self.base)

	def test_employee_save_still_requires_permission_on_leave_allocation(self):
		# only the parental leave hook ignores the permissions: saving the employee is not affected
		user = self.make_user("_test_workplan_no_allocation@example.com", ["Employee"])
		frappe.set_user(user)
		with self.assertRaises(frappe.PermissionError):
			employee_doc = frappe.get_doc("Employee", self.employee.name)
			employee_doc.custom_workplans[0].monday = 4
			update_all_allocations(employee_doc, "before_save")


class TestParentalLeaveReductionWorkplans(ParentalLeaveTestCase):
	def test_part_time(self):
		employee = make_employee(
			"Parental Part Time", [workplan_row(first_day(self.year), hours=PART_TIME_24)]
		)
		self.parental_leave(employee.name, date(self.year, 5, 1), date(self.year, 5, 31))
		self.assertAllocationValue(
			employee.name,
			LEAVE_TYPE,
			self.year,
			expected_allocation([(first_day(self.year), None, 24, 30)], self.year) - expected_reduction(self.year, 1, weekly_hours=24),
		)

	def test_workplan_change_within_a_month_is_weighted_by_days(self):
		change = date(self.year, 4, 15)
		employee = make_employee(
			"Parental Workplan Change",
			[
				workplan_row(first_day(self.year), change, hours=FULL_TIME),
				workplan_row(add_days(change, 1), hours=HALF_TIME),
			],
		)
		self.parental_leave(employee.name, date(self.year, 4, 1), date(self.year, 4, 30))
		base = expected_allocation(
			[(first_day(self.year), change, 40, 30), (add_days(change, 1), None, 20, 30)], self.year
		)
		reduction = expected_reduction(self.year, 15 / 30) + expected_reduction(self.year, 15 / 30, weekly_hours=20)
		self.assertAllocationValue(employee.name, LEAVE_TYPE, self.year, base - reduction)

	def test_other_leave_types_do_not_reduce_the_allocation(self):
		employee = make_employee("Parental Other Leave", [workplan_row(first_day(self.year))])
		_ensure_leave_type("_Test Workplan LWP", is_lwp=1, include_holiday=0)
		make_approved_leave_application(
			employee.name, "_Test Workplan LWP", date(self.year, 5, 1), date(self.year, 5, 31)
		)
		self.assertAllocationValue(
			employee.name,
			LEAVE_TYPE,
			self.year,
			expected_allocation([(first_day(self.year), None, 40, 30)], self.year),
		)


class TestParentalLeaveCarryForward(ParentalLeaveTestCase):
	"""§ 17 Abs. 2 BEEG: carried forward vacation does not expire if there is parental leave in the previous year
	or before the regular expiry; it is not limited by the maximum carry forward only if there is parental leave
	in the previous year."""

	def setUp(self):
		original_expiry = frappe.db.get_value(
			"Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days"
		)
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", 90)
		self.addCleanup(
			frappe.db.set_value,
			"Leave Type",
			CARRY_LEAVE_TYPE,
			"expire_carry_forwarded_leaves_after_days",
			original_expiry,
		)
		self.employee = make_employee(
			f"Parental CF {self._testMethodName}", [workplan_row(first_day(self.year), policy=CARRY_POLICY)]
		)
		monday = nth_weekday(self.year, 3, MONDAY)
		make_approved_leave_application(self.employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 2))
		self.segments = [(first_day(self.year), None, 40, CARRY_ANNUAL)]
		self.regular_expiry = add_days(first_day(self.next_year), 89)

	def book_carry_forward(self):
		"""yearly cronjob on January 1st"""
		with frozen_today(first_day(self.next_year)):
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(self.next_year), getdate()
			)
		return get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year)

	def carry_forward_entries(self, allocation_name):
		return [e for e in ledger_entries(allocation_name) if e.is_carry_forward and not e.is_expired]

	def assertProtectedFlag(self, allocation, expected: bool):
		allocation.reload()
		self.assertEqual(bool(allocation.custom_carry_forward_protected), expected)

	def set_carry_forward_expiry_days(self, days):
		# restored by the cleanup registered in setUp
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "expire_carry_forwarded_leaves_after_days", days)

	def set_carry_forward_expiry_of_a_year(self):
		# the length of the year of the carry forward: 365 days end on December 30th in leap years
		self.set_carry_forward_expiry_days(days_in_year(first_day(self.next_year), last_day(self.next_year)))

	def test_regular_carry_forward_without_parental_leave(self):
		self.assertFalse(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))
		allocation = self.book_carry_forward()
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), CARRY_MAX_DAYS)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {self.regular_expiry}
		)
		self.assertProtectedFlag(allocation, False)

	def test_parental_leave_after_the_regular_expiry_does_not_protect(self):
		self.parental_leave(self.employee.name, date(self.next_year, 5, 1), date(self.next_year, 5, 31))
		self.assertFalse(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))

	def test_parental_leave_in_the_previous_year_protects_the_carry_forward(self):
		self.parental_leave(self.employee.name, date(self.year, 7, 1), date(self.year, 8, 31))
		allocated = expected_allocation(self.segments, self.year) - expected_reduction(self.year, 2, CARRY_ANNUAL)
		unused = allocated - 3
		self.assertGreater(unused, CARRY_MAX_DAYS)
		self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))

		# not limited by the maximum, valid until the end of the year
		allocation = self.book_carry_forward()
		self.assertFloatEqual(flt(allocation.custom_carried_forward), unused)
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), unused)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {last_day(self.next_year)}
		)
		self.assertProtectedFlag(allocation, True)

		# nothing expires after the regular expiry date
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()
		self.assertFalse(any(e.is_expired for e in ledger_entries(allocation.name)))

	def test_protected_carry_forward_is_carried_forward_again(self):
		self.assert_protected_carry_forward_is_carried_forward_again()

	def test_protected_carry_forward_is_carried_forward_again_with_expiry_of_a_year(self):
		# the regular carry forward ends with the allocation as well: only the flag tells them apart
		self.set_carry_forward_expiry_of_a_year()
		self.assert_protected_carry_forward_is_carried_forward_again()

	def test_regular_carry_forward_with_expiry_of_a_year_expires_separately(self):
		self.set_carry_forward_expiry_of_a_year()
		allocation = self.book_carry_forward()
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {last_day(self.next_year)}
		)
		self.assertProtectedFlag(allocation, False)

		with frozen_today(date(self.next_year + 1, 1, 2)):
			process_expired_allocation()
		expired = [e for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertIn((1, -CARRY_MAX_DAYS), [(e.is_carry_forward, round(e.leaves, 3)) for e in expired])

	def assert_protected_carry_forward_is_carried_forward_again(self):
		# parental leave in both years: the carry forward into the year after next is protected as well
		self.parental_leave(self.employee.name, date(self.year, 7, 1), date(self.year, 8, 31))
		self.parental_leave(self.employee.name, date(self.next_year, 1, 1), date(self.next_year, 1, 31))
		allocation = self.book_carry_forward()
		remaining = ledger_sum(allocation.name)
		self.assertGreater(remaining, CARRY_MAX_DAYS)
		self.assertProtectedFlag(allocation, True)

		year_after_next = self.next_year + 1
		with frozen_today(date(year_after_next, 1, 2)):
			process_expired_allocation()
			# the whole remaining balance expires with the new leaves: that entry does not reduce the unused leaves
			expired = [e for e in ledger_entries(allocation.name) if e.is_expired]
			self.assertEqual(
				[(e.is_carry_forward, round(e.leaves, 3)) for e in expired], [(0, round(-remaining, 3))]
			)

			self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, year_after_next))
			self.assertFloatEqual(
				get_carry_forward_days(
					frappe.get_doc("Employee", self.employee.name),
					CARRY_LEAVE_TYPE,
					last_day(self.next_year),
					year_after_next,
				),
				remaining,
			)

	def book_protected_carry_forward_without_maximum(self):
		"""Parental leave only in this year: the carry forward into the next year is protected. The maximum is
		raised so that it does not hide the expiry of the protected carry forward. Returns the allocation of the
		next year, its carried forward and its new leaves."""
		original_max = frappe.db.get_value("Leave Type", CARRY_LEAVE_TYPE, "maximum_carry_forwarded_leaves")
		frappe.db.set_value("Leave Type", CARRY_LEAVE_TYPE, "maximum_carry_forwarded_leaves", 100)
		self.addCleanup(
			frappe.db.set_value, "Leave Type", CARRY_LEAVE_TYPE, "maximum_carry_forwarded_leaves", original_max
		)
		self.parental_leave(self.employee.name, date(self.year, 7, 1), date(self.year, 8, 31))
		allocation = self.book_carry_forward()
		self.assertProtectedFlag(allocation, True)
		carried_forward = flt(allocation.custom_carried_forward)
		return allocation, carried_forward, flt(allocation.new_leaves_allocated) - carried_forward

	def take_leaves_in_the_next_year(self, weeks):
		"""Full weeks (Monday to Friday) from the first Monday of September. Returns the days taken."""
		for n in range(1, weeks + 1):
			monday = nth_weekday(self.next_year, 9, MONDAY, n)
			make_approved_leave_application(self.employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 4))
		return 5 * weeks

	def carry_forward_into_the_year_after_next(self):
		"""Carry forward into the year after next, after the expiry on January 2nd."""
		year_after_next = self.next_year + 1
		with frozen_today(date(year_after_next, 1, 2)):
			process_expired_allocation()
			return get_carry_forward_days(
				frappe.get_doc("Employee", self.employee.name),
				CARRY_LEAVE_TYPE,
				last_day(self.next_year),
				year_after_next,
			)

	def test_protected_carry_forward_expires_at_the_end_of_the_year_after_the_parental_leave(self):
		# the carry forward into the year after next is not protected; the unused protected days expire on
		# December 31st of the next year, only the new leaves of the next year are carried forward regularly
		allocation, carried_forward, new_leaves = self.book_protected_carry_forward_without_maximum()
		self.assertGreater(carried_forward, 3)

		# 3 days taken in the next year count against the protected carry forward first
		monday = nth_weekday(self.next_year, 6, MONDAY)
		make_approved_leave_application(self.employee.name, CARRY_LEAVE_TYPE, monday, add_days(monday, 2))
		self.assertFloatEqual(
			get_unused_leaves(self.employee.name, CARRY_LEAVE_TYPE, allocation.from_date, allocation.to_date),
			carried_forward - 3 + new_leaves,
		)

		self.assertFalse(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year + 1))
		self.assertFloatEqual(self.carry_forward_into_the_year_after_next(), new_leaves)

	def test_leaves_taken_beyond_the_protected_carry_forward_reduce_the_new_leaves_carried_forward(self):
		allocation, carried_forward, new_leaves = self.book_protected_carry_forward_without_maximum()
		taken = self.take_leaves_in_the_next_year(weeks=4)
		self.assertGreater(taken, carried_forward)
		self.assertGreater(new_leaves, taken - carried_forward)
		self.assertFloatEqual(
			get_unused_leaves(self.employee.name, CARRY_LEAVE_TYPE, allocation.from_date, allocation.to_date),
			carried_forward + new_leaves - taken,
		)

		# the protected carry forward is used up, the rest was taken from the new leaves
		self.assertFloatEqual(
			self.carry_forward_into_the_year_after_next(), new_leaves - (taken - carried_forward)
		)

	def test_parental_leave_before_the_next_regular_expiry_does_not_keep_the_expired_carry_forward(self):
		# a second parental leave in the year after next, before its regular expiry and approved before
		# January 1st: it protects the carry forward into that year from expiry, but the protected carry forward
		# of the first parental leave has expired on December 31st of the next year all the same, whenever the
		# second parental leave is approved
		allocation, carried_forward, new_leaves = self.book_protected_carry_forward_without_maximum()
		year_after_next = self.next_year + 1
		with frozen_now_for_submit(date(self.next_year, 12, 1)):
			self.parental_leave(self.employee.name, date(year_after_next, 2, 1), date(year_after_next, 3, 31))

		self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, year_after_next))
		self.assertFalse(is_carry_forward_amount_protected(self.employee.name, year_after_next))
		self.assertFloatEqual(self.carry_forward_into_the_year_after_next(), new_leaves)

	def test_new_leaves_of_the_protected_allocation_are_read_from_the_ledger_after_its_expiry(self):
		# HRMS (>= 15.64) sets new_leaves_allocated and total_leaves_allocated to 0 when the allocation expires,
		# the new leaves carried forward are summed up from the ledger: before the expiry they equal
		# new_leaves_allocated - custom_carried_forward, also with additional entries of a changed workplan
		allocation, carried_forward, _new_leaves = self.book_protected_carry_forward_without_maximum()
		# half time from March of the next year, changed in that year (the carry forward is only recalculated
		# in the year of the allocation)
		with frozen_today(date(self.next_year, 2, 15)):
			employee = frappe.get_doc("Employee", self.employee.name)
			sorted_workplans(employee)[0].end = date(self.next_year, 2, 28)
			employee.append(
				"custom_workplans",
				workplan_row(date(self.next_year, 3, 1), hours=HALF_TIME, policy=CARRY_POLICY),
			)
			employee.save()

		allocation.reload()
		self.assertFloatEqual(flt(allocation.custom_carried_forward), carried_forward)
		self.assertGreater(len([e for e in ledger_entries(allocation.name) if not e.is_carry_forward]), 1)
		new_leaves = flt(allocation.new_leaves_allocated) - carried_forward
		self.assertGreater(new_leaves, 0)
		self.assertFloatEqual(get_booked_new_leaves(allocation), new_leaves)

		carry_forward = self.carry_forward_into_the_year_after_next()
		allocation.reload()
		self.assertTrue(allocation.expired)
		self.assertFloatEqual(get_booked_new_leaves(allocation), new_leaves)
		self.assertFloatEqual(carry_forward, new_leaves)

	def assertCarryForwardBooked(self, allocation, carry_forward, to_date, protected):
		"""The carry forward is booked as carry forward (not as new leaves), whatever path created the allocation."""
		self.assertFloatEqual(flt(allocation.custom_carried_forward), carry_forward)
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), carry_forward)
		self.assertEqual({e.to_date for e in self.carry_forward_entries(allocation.name)}, {to_date})
		self.assertFloatEqual(
			ledger_sum(allocation.name, is_carry_forward=0), flt(allocation.new_leaves_allocated) - carry_forward
		)
		self.assertProtectedFlag(allocation, protected)

	def test_whole_year_parental_leave_in_the_next_year_keeps_the_limited_carry_forward(self):
		# no new leaves in the next year: its allocation is removed and inserted again by the yearly cronjob
		self.parental_leave(self.employee.name, first_day(self.next_year), last_day(self.next_year))
		self.assertIsNone(get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))
		self.assertGreater(expected_allocation(self.segments, self.year) - 3, CARRY_MAX_DAYS)

		# no parental leave in this year: limited by the maximum (the rest expired on December 31st, before the
		# parental leave), but valid until the end of the next year
		allocation = self.book_carry_forward()
		self.assertIsNotNone(allocation)
		self.assertFloatEqual(allocation.new_leaves_allocated, CARRY_MAX_DAYS)
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, last_day(self.next_year), protected=True)

	def test_parental_leave_before_the_regular_expiry_protects_only_the_expiry(self):
		# approved before January 1st: booked like parental leave approved later (see
		# test_parental_leave_approved_later_protects_the_booked_carry_forward)
		self.parental_leave(self.employee.name, date(self.next_year, 2, 1), date(self.next_year, 3, 31))
		self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))
		self.assertFalse(is_carry_forward_amount_protected(self.employee.name, self.next_year))

		allocation = self.book_carry_forward()
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, last_day(self.next_year), protected=True)
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()
		self.assertFalse(any(e.is_expired for e in ledger_entries(allocation.name)))

	def test_carry_forward_without_new_leaves_expires_once_and_is_carried_forward_again(self):
		# whole year parental leave: the allocation has no new leaves whose expiry would cover the protected
		# carry forward, it must expire on its own; otherwise it stays open and the next year expires it again
		self.parental_leave(self.employee.name, first_day(self.next_year), last_day(self.next_year))
		allocation = self.book_carry_forward()
		unused = ledger_sum(allocation.name)
		year_after_next = self.next_year + 1

		with frozen_today(first_day(year_after_next)):
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(year_after_next), getdate()
			)
		with frozen_today(date(year_after_next, 1, 2)):
			process_expired_allocation()
			process_expired_allocation()
		expired = [(e.is_carry_forward, round(e.leaves, 3)) for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertEqual(expired, [(0, round(-unused, 3))])
		self.assertTrue(frappe.db.get_value("Leave Allocation", allocation.name, "expired"))

		# carried forward again (parental leave in the previous year), the next expiry covers only its own year
		next_allocation = get_allocation(self.employee.name, CARRY_LEAVE_TYPE, year_after_next)
		self.assertFloatEqual(ledger_sum(next_allocation.name, is_carry_forward=1), unused)
		self.assertProtectedFlag(next_allocation, True)
		remaining = ledger_sum(next_allocation.name)
		with frozen_today(date(year_after_next + 1, 1, 2)):
			process_expired_allocation()
		expired = [(e.is_carry_forward, round(e.leaves, 3)) for e in ledger_entries(next_allocation.name) if e.is_expired]
		self.assertEqual(expired, [(0, round(-remaining, 3))])
		self.assertFloatEqual(ledger_sum(next_allocation.name), 0)

	def remove_next_year_allocation(self):
		"""The allocation of the next year is missing on January 1st: the recalculation inserts it (insert path,
		carry forward booked on submit via the flag workplan_book_carry_forward)."""
		remove_allocation(get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year).name)

	def test_inserted_allocation_books_the_regular_carry_forward(self):
		# without parental leave
		self.remove_next_year_allocation()
		allocation = self.book_carry_forward()
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, self.regular_expiry, protected=False)

		# and it expires separately at the regular expiry date
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()
		expired = [e for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertEqual([(e.is_carry_forward, round(e.leaves, 3)) for e in expired], [(1, -CARRY_MAX_DAYS)])

		# a later recalculation (e.g. employee saved) books nothing again
		with frozen_today(add_days(self.regular_expiry, 3)):
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(self.next_year), getdate()
			)
		allocation.reload()
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1, is_expired=0), CARRY_MAX_DAYS)
		self.assertFloatEqual(
			ledger_sum(allocation.name, is_carry_forward=0), flt(allocation.new_leaves_allocated) - CARRY_MAX_DAYS
		)

	def test_inserted_allocation_books_the_protected_carry_forward_besides_new_leaves(self):
		self.parental_leave(self.employee.name, date(self.year, 7, 1), date(self.year, 8, 31))
		unused = expected_allocation(self.segments, self.year) - expected_reduction(self.year, 2, CARRY_ANNUAL) - 3
		self.assertGreater(unused, CARRY_MAX_DAYS)
		self.remove_next_year_allocation()

		allocation = self.book_carry_forward()
		self.assertFloatEqual(
			allocation.new_leaves_allocated, expected_allocation(self.segments, self.next_year) + unused
		)
		self.assertCarryForwardBooked(allocation, unused, last_day(self.next_year), protected=True)

	def test_cronjob_inserts_the_missing_allocation_with_the_carry_forward(self):
		# entry point of the cron job (allocate_all_next_year): recalculates the current and the next year
		self.remove_next_year_allocation()
		with frozen_today(first_day(self.next_year)):
			update_all_allocations(frappe.get_doc("Employee", self.employee.name), None)

		allocation = get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year)
		self.assertIsNotNone(allocation)
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, self.regular_expiry, protected=False)

		# the new next year is inserted without carry forward: that year has not started
		following = get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year + 1)
		self.assertIsNotNone(following)
		self.assertFloatEqual(flt(following.custom_carried_forward), 0)
		self.assertFalse(any(e.is_carry_forward for e in ledger_entries(following.name)))
		self.assertFloatEqual(ledger_sum(following.name), following.new_leaves_allocated)

	def test_cancelled_inserted_allocation_removes_its_carry_forward(self):
		self.remove_next_year_allocation()
		allocation = self.book_carry_forward()
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), CARRY_MAX_DAYS)

		# cancel is left to HRMS: it deletes all ledger entries of the allocation, the carry forward as well
		allocation.cancel()
		self.assertEqual(ledger_entries(allocation.name), [])

		# the next recalculation inserts the allocation again and books the carry forward exactly once
		allocation = self.book_carry_forward()
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, self.regular_expiry, protected=False)

	def test_allocation_inserted_after_the_regular_expiry_expires_its_carry_forward_once(self):
		# e.g. an employee who was inactive on January 1st (skipped by the cron job) and is saved in May
		self.remove_next_year_allocation()
		late = date(self.next_year, 5, 4)
		with frozen_today(late):
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(self.next_year), getdate()
			)
		allocation = get_allocation(self.employee.name, CARRY_LEAVE_TYPE, self.next_year)
		self.assertIsNotNone(allocation)
		# booked with its regular end date, which has already passed
		self.assertCarryForwardBooked(allocation, CARRY_MAX_DAYS, self.regular_expiry, protected=False)

		with frozen_today(add_days(late, 1)):
			process_expired_allocation()
			process_expired_allocation()
			# a recalculation afterwards does not book the expired carry forward again
			update_allocation_for_year(
				frappe.get_doc("Employee", self.employee.name), first_day(self.next_year), getdate()
			)
		expired = [(e.is_carry_forward, round(e.leaves, 3)) for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertEqual(expired, [(1, -CARRY_MAX_DAYS)])
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1, is_expired=0), CARRY_MAX_DAYS)
		allocation.reload()
		self.assertFloatEqual(
			ledger_sum(allocation.name, is_carry_forward=0), flt(allocation.new_leaves_allocated) - CARRY_MAX_DAYS
		)

	def approve_parental_leave_before_the_regular_expiry(self):
		"""Parental leave from February 1st, approved after the carry forward was booked on January 1st."""
		with frozen_now_for_submit(date(self.next_year, 1, 15)):
			application = self.parental_leave(
				self.employee.name, date(self.next_year, 2, 1), date(self.next_year, 3, 31)
			)
		self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))
		return application

	def test_parental_leave_approved_later_protects_the_booked_carry_forward(self):
		allocation = self.book_carry_forward()
		self.assertProtectedFlag(allocation, False)
		next_year_base = expected_allocation(self.segments, self.next_year)

		self.approve_parental_leave_before_the_regular_expiry()

		# protected from now on: valid until the end of the year; the amount stays as booked on January 1st
		allocation.reload()
		self.assertFloatEqual(flt(allocation.custom_carried_forward), CARRY_MAX_DAYS)
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), CARRY_MAX_DAYS)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {last_day(self.next_year)}
		)
		self.assertProtectedFlag(allocation, True)
		# the new leaves are reduced (§ 17 Abs. 1)
		self.assertAllocationValue(
			self.employee.name,
			CARRY_LEAVE_TYPE,
			self.next_year,
			next_year_base - expected_reduction(self.next_year, 2, CARRY_ANNUAL) + CARRY_MAX_DAYS,
		)

		# nothing expires after the regular expiry date
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()
		self.assertFalse(any(e.is_expired for e in ledger_entries(allocation.name)))

	def test_parental_leave_cancelled_later_removes_the_protection_it_gave(self):
		allocation = self.book_carry_forward()
		application = self.approve_parental_leave_before_the_regular_expiry()
		self.assertProtectedFlag(allocation, True)

		with frozen_now_for_submit(date(self.next_year, 1, 20)):
			application.reload()
			application.cancel()

		# regular again: ends and expires at the regular expiry date
		self.assertProtectedFlag(allocation, False)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {self.regular_expiry}
		)
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), CARRY_MAX_DAYS)
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()
		expired = [e for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertEqual([(e.is_carry_forward, round(e.leaves, 3)) for e in expired], [(1, -CARRY_MAX_DAYS)])

	def test_parental_leave_approved_after_the_expiry_does_not_change_the_expired_carry_forward(self):
		allocation = self.book_carry_forward()
		with frozen_today(add_days(self.regular_expiry, 2)):
			process_expired_allocation()

		# retroactively approved parental leave that starts before the regular expiry
		with frozen_now_for_submit(add_days(self.regular_expiry, 5)):
			self.parental_leave(self.employee.name, date(self.next_year, 3, 1), date(self.next_year, 3, 31))
		self.assertTrue(is_carry_forward_protected(self.employee.name, CARRY_LEAVE_TYPE, self.next_year))

		self.assertProtectedFlag(allocation, False)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {self.regular_expiry}
		)
		expired = [e for e in ledger_entries(allocation.name) if e.is_expired]
		self.assertEqual([(e.is_carry_forward, round(e.leaves, 3)) for e in expired], [(1, -CARRY_MAX_DAYS)])

	def test_parental_leave_cancelled_later_does_not_change_the_booked_carry_forward(self):
		self.parental_leave(self.employee.name, date(self.year, 7, 1), date(self.year, 8, 31))
		unused = expected_allocation(self.segments, self.year) - expected_reduction(self.year, 2, CARRY_ANNUAL) - 3
		allocation = self.book_carry_forward()
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), unused)

		with frozen_now_for_submit(date(self.next_year, 1, 15)):
			application = self.parental_leave(
				self.employee.name, date(self.next_year, 2, 1), date(self.next_year, 3, 31)
			)
			application.reload()
			application.cancel()

		# the protected carry forward stays unlimited and valid until the end of the year
		allocation.reload()
		self.assertFloatEqual(flt(allocation.custom_carried_forward), unused)
		self.assertFloatEqual(ledger_sum(allocation.name, is_carry_forward=1), unused)
		self.assertEqual(
			{e.to_date for e in self.carry_forward_entries(allocation.name)}, {last_day(self.next_year)}
		)
		self.assertProtectedFlag(allocation, True)
		self.assertAllocationValue(
			self.employee.name,
			CARRY_LEAVE_TYPE,
			self.next_year,
			expected_allocation(self.segments, self.next_year) + unused,
		)
