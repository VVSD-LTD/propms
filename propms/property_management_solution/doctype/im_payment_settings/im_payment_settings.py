# Copyright (c) 2026, VVSD and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class IMPaymentSettings(Document):
	def onload(self):
		self.set_callback_url()

	def validate(self):
		self.set_callback_url()

	def set_callback_url(self):
		self.callback_url = frappe.utils.get_url(
			"/api/method/propms.api.v1.imbank.webhook.imbank_collection_callback"
		)
