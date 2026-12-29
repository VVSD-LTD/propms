# -*- coding: utf-8 -*-
"""Inbound I&M CONTROL_NUMBER_CALLBACK. Settles an IM Payment Transaction when the bill is paid."""

from __future__ import unicode_literals

import json

import frappe
from frappe import _


@frappe.whitelist(allow_guest=True, methods=["POST"])
def imbank_collection_callback():
	"""Accept the bank callback. Any HTTP 200 is enough for I&M; we still record the body."""
	raw = ""
	try:
		raw = frappe.request.get_data(as_text=True) or ""
	except Exception:
		raw = ""
	try:
		payload = json.loads(raw) if raw else {}
	except Exception:
		payload = {}

	body = payload.get("body") if isinstance(payload, dict) else None
	if not isinstance(body, dict):
		body = payload if isinstance(payload, dict) else {}

	control_number = (body.get("controlNumber") or "").strip()
	frappe.logger("imbank").info(
		"I&M callback control={0} status={1}".format(
			control_number or "-",
			(body.get("billStatus") or "-"),
		)
	)

	if control_number and frappe.db.exists("DocType", "IM Payment Transaction"):
		from propms.api.v1.imbank.checkout import is_imbank_txn, settle_imbank_payment

		txn_name = frappe.db.get_value(
			"IM Payment Transaction", {"order_id": control_number}, "name"
		)
		if txn_name:
			txn = frappe.get_doc("IM Payment Transaction", txn_name)
			if is_imbank_txn(txn):
				bill_status = (body.get("billStatus") or "").upper()
				txn.ipn_payload = raw[:65000]
				if bill_status == "PAID" and txn.status != "Success":
					transaction = body.get("transaction") if isinstance(body.get("transaction"), dict) else {}
					txn.bill_status = bill_status
					txn.save(ignore_permissions=True)
					frappe.db.commit()
					settled = settle_imbank_payment(
						txn,
						raw_payload=payload,
						selcom_ref=transaction.get("transactionReference") or control_number,
						amount=transaction.get("transactionAmount") or body.get("billPaidAmount"),
					)
					if isinstance(settled, dict) and settled.get("status") == "error":
						frappe.throw(settled.get("message") or _("I&M payment could not be settled."))
				else:
					if bill_status == "PAID":
						txn.bill_status = "PAID"
					elif bill_status in ("EXPIRED", "CANCELLED") and txn.status == "Pending":
						txn.bill_status = bill_status
						txn.status = "Cancelled" if bill_status == "CANCELLED" else "Expired"
					txn.save(ignore_permissions=True)
					frappe.db.commit()

	header = payload.get("header") if isinstance(payload, dict) else {}
	if not isinstance(header, dict):
		header = {}
	sender = (header.get("receiver") or "").strip()
	try:
		if frappe.db.exists("DocType", "IM Payment Settings"):
			sender = frappe.db.get_single_value("IM Payment Settings", "sender_code") or sender
	except Exception:
		pass
	return {
		"header": {
			"sender": sender,
			"receiver": "I&M BANK",
			"channel": header.get("channel") or "API",
			"messageType": "CONTROL_NUMBER_CALLBACK",
			"timestamp": frappe.utils.now_datetime().strftime("%Y-%m-%d %H:%M:%S"),
			"messageId": header.get("messageId") or "",
		},
		"body": {"responseCode": "000", "responseMessage": "Success"},
		"signature": "",
	}
