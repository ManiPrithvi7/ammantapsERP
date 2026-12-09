# Copyright (c) Phase 0 feasibility probe. Throwaway - not the reserve_governance deliverable.
import frappe
from frappe.model.document import Document


class ProbePool(Document):
	def validate(self):
		if self.baseline_kg <= 0:
			frappe.throw("Baseline must be positive")
