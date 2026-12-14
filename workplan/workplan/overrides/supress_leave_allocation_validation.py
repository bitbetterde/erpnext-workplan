import frappe
from frappe.utils import add_days, flt, getdate
from hrms.hr.doctype.leave_allocation.leave_allocation import LeaveAllocation
from hrms.hr.doctype.leave_ledger_entry.leave_ledger_entry import create_leave_ledger_entry


class CustomLeaveAllocation(LeaveAllocation):
	def validate_against_leave_applications(self):
		return

	def on_update_after_submit(self):
		return

	def create_leave_ledger_entry(self, submit=True):
		"""On submit of an allocation inserted by Workplan (insert_new_allocation), the carry forward
		(`custom_carried_forward`, part of new_leaves_allocated) is booked as carry forward like on update,
		HRMS would book it as new leaves. Everything else (cancel, HRMS' own carry forward, earned leaves) as in
		HRMS."""
		if not (submit and self.flags.workplan_book_carry_forward and flt(self.custom_carried_forward)):
			return super().create_leave_ledger_entry(submit)

		from workplan.workplan.overrides.leave_allocation_new import book_carry_forward

		carry_forward = book_carry_forward(self, submit)
		new_leaves = flt(
			flt(self.new_leaves_allocated) - carry_forward, self.precision("new_leaves_allocated")
		)
		if new_leaves:
			create_leave_ledger_entry(
				self,
				dict(leaves=new_leaves, from_date=self.from_date, to_date=self.to_date, is_carry_forward=0),
				submit,
			)

	def get_existing_leave_count(self):
		"""Like HRMS, but without the company filter: the company of a ledger entry is fetched from the
		employee when the entry is created. An allocation created while the employee is inserted (before_save)
		gets the default company instead, so later change entries of the same allocation would not be counted
		and the change would be booked again."""
		ledger_entries = frappe.get_all(
			"Leave Ledger Entry",
			filters={
				"transaction_type": "Leave Allocation",
				"transaction_name": self.name,
				"employee": self.employee,
				"leave_type": self.leave_type,
				"is_carry_forward": 0,
				"docstatus": 1,
			},
			fields=["SUM(leaves) as total_leaves"],
		)
		return ledger_entries[0].total_leaves if ledger_entries else 0
