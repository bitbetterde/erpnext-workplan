import datetime

import frappe
from frappe.utils import add_days

from hrms.hr.doctype.leave_application.leave_application import get_leave_balance_on
from hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry import create_leave_ledger_entry

from workplan.tests.utils import (
	COMPANY,
	LEAVE_TYPE,
	MONDAY,
	WEDNESDAY,
	WorkplanTestCase,
	first_day,
	get_allocation,
	ledger_sum,
	make_approved_leave_application,
	make_employee,
	nth_weekday,
	workplan_row,
)
from workplan.workplan.report.leave_balance_overview.leave_balance_overview import (
	calculate_balance,
	execute,
)


def entry(leaves, from_date, to_date=None, is_carry_forward=0):
	return frappe._dict(
		leaves=leaves, from_date=from_date, to_date=to_date or from_date, is_carry_forward=is_carry_forward
	)


class TestCalculateBalance(WorkplanTestCase):
	"""Pure calculation, independent of any records."""

	def setUp(self):
		self.start = datetime.date(2026, 1, 1)
		self.end = datetime.date(2026, 12, 31)
		self.expiry = datetime.date(2026, 3, 31)
		self.allocation = [
			entry(5, self.start, self.expiry, is_carry_forward=1),
			entry(30, self.start, self.end),
		]

	def test_nothing_expires_before_expiry_date(self):
		balance = calculate_balance(self.allocation, [entry(-2, datetime.date(2026, 2, 2))], self.expiry)
		self.assertFloatEqual(balance.opening_balance, 5)
		self.assertFloatEqual(balance.leaves_allocated, 30)
		self.assertFloatEqual(balance.leaves_taken, 2)
		self.assertFloatEqual(balance.leaves_expired, 0)
		self.assertFloatEqual(balance.closing_balance, 33)
		self.assertEqual(balance.carry_forward_expiry, self.expiry)

	def test_unused_carry_forward_expires_after_expiry_date(self):
		usage = [entry(-2, datetime.date(2026, 2, 2)), entry(-4, datetime.date(2026, 5, 4))]
		balance = calculate_balance(self.allocation, usage, add_days(self.expiry, 1))
		self.assertFloatEqual(balance.leaves_taken, 6)
		# only the 2 days taken before the expiry consume the carry forward
		self.assertFloatEqual(balance.leaves_expired, 3)
		self.assertFloatEqual(balance.closing_balance, 5 + 30 - 6 - 3)

	def test_used_up_carry_forward_does_not_expire(self):
		balance = calculate_balance(
			self.allocation, [entry(-7, datetime.date(2026, 3, 2))], add_days(self.expiry, 1)
		)
		self.assertFloatEqual(balance.leaves_expired, 0)
		self.assertFloatEqual(balance.closing_balance, 28)

	def test_multiple_allocation_entries_are_summed(self):
		# Workplan books every allocation change as an additional ledger entry
		allocation = [*self.allocation, entry(-3, self.start, self.end), entry(1.5, self.start, self.end)]
		balance = calculate_balance(allocation, [], add_days(self.expiry, 1))
		self.assertFloatEqual(balance.leaves_allocated, 28.5)
		self.assertFloatEqual(balance.leaves_expired, 5)
		self.assertFloatEqual(balance.closing_balance, 28.5)

	def test_without_carry_forward(self):
		balance = calculate_balance([entry(30, self.start, self.end)], [entry(-1, self.start)], self.end)
		self.assertFloatEqual(balance.opening_balance, 0)
		self.assertFloatEqual(balance.leaves_expired, 0)
		self.assertFloatEqual(balance.closing_balance, 29)
		self.assertIsNone(balance.carry_forward_expiry)


class TestLeaveBalanceOverviewReport(WorkplanTestCase):
	"""Runs the report on real allocations and leave applications."""

	def test_report_with_expiring_carry_forward(self):
		employee = make_employee("Leave Balance Overview", [workplan_row(first_day(self.year))])
		allocation = get_allocation(employee.name, LEAVE_TYPE, self.year)
		allocated = ledger_sum(allocation.name, is_carry_forward=0)

		# 8 carried forward days, valid until the second Wednesday of March
		expiry = nth_weekday(self.year, 3, WEDNESDAY, 2)
		create_leave_ledger_entry(
			allocation,
			dict(leaves=8, from_date=allocation.from_date, to_date=expiry, is_carry_forward=1),
		)

		# 2 days in February, completely before the expiry
		february = nth_weekday(self.year, 2, MONDAY)
		make_approved_leave_application(employee.name, LEAVE_TYPE, february, add_days(february, 1))
		# Monday to Friday of the expiry week: 3 days until the expiry, 2 days afterwards
		expiry_monday = add_days(expiry, -2)
		make_approved_leave_application(employee.name, LEAVE_TYPE, expiry_monday, add_days(expiry_monday, 4))

		def run(date):
			_columns, data = execute(
				{"date": date, "company": COMPANY, "employee": employee.name, "leave_type": LEAVE_TYPE}
			)
			self.assertEqual(len(data), 1)
			return data[0]

		on_expiry = run(expiry)
		self.assertFloatEqual(on_expiry.opening_balance, 8)
		self.assertFloatEqual(on_expiry.leaves_allocated, allocated)
		self.assertFloatEqual(on_expiry.leaves_taken, 7)
		self.assertFloatEqual(on_expiry.leaves_expired, 0)
		self.assertFloatEqual(on_expiry.closing_balance, 8 + allocated - 7)

		after_expiry = run(add_days(expiry, 1))
		self.assertFloatEqual(after_expiry.leaves_taken, 7)
		# 8 carried forward - 5 days taken until the expiry
		self.assertFloatEqual(after_expiry.leaves_expired, 3)
		self.assertFloatEqual(after_expiry.closing_balance, allocated - 2)
		self.assertEqual(after_expiry.carry_forward_expiry, expiry)

		# the closing balance matches the balance HRMS uses for leave applications
		for row, date in ((on_expiry, expiry), (after_expiry, add_days(expiry, 1))):
			hrms_balance = get_leave_balance_on(
				employee.name, LEAVE_TYPE, date, consider_all_leaves_in_the_allocation_period=True
			)
			self.assertFloatEqual(row.closing_balance, hrms_balance)
