# Copyright (c) Phase 0 feasibility probe. Throwaway - not the reserve_governance deliverable.
import frappe
from frappe.model.document import Document


class ProbeRelease(Document):
	def validate(self):
		if self.qty_kg is not None and self.qty_kg <= 0:
			frappe.throw("Quantity must be positive")
