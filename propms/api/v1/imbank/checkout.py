# -*- coding: utf-8 -*-
"""I&M checkout for the same payment workflows Selcom already settles.

payment_method IMBANK creates a control number under the collector account
in IM Payment Settings. The ERPNext customer (the tenant) is stored on the
payment log. Selcom is unchanged for every other payment method.
"""

from __future__ import unicode_literals

import json

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from propms.api.v1.imbank.client import create_collection_bill, get_settings
from propms.api.v1.payments.workflows import WORKFLOW_SALES_INVOICE_PAYMENT

IMBANK_METHODS = {"IMBANK", "I&M", "IANDM"}


def is_imbank_method(payment_method):
	return (payment_method or "").strip().upper() in IMBANK_METHODS


def is_imbank_txn(txn):
	if not txn:
		return False
	if getattr(txn, "doctype", None) == "IM Payment Transaction":
		return True
	if (getattr(txn, "payment_channel", None) or "").strip().upper() == "IMBANK":
		return True
	raw = getattr(txn, "raw_request", None) or ""
	return '"payment_provider": "IMBANK"' in raw or '"payment_provider":"IMBANK"' in raw


def settle_imbank_payment(txn, raw_payload=None, selcom_ref=None, amount=None):
	"""Settle an I&M payment with the same workflow handler Selcom uses. The record stays an IM Payment Transaction."""
	if frappe.session.user == "Guest":
		frappe.set_user("Administrator")
	from propms.api.v1.payments.workflows import get_success_handler

	handler = get_success_handler(txn.payment_workflow)
	return handler(
		txn=txn,
		order_id=txn.order_id,
		selcom_ref=selcom_ref or txn.selcom_reference or txn.order_id,
		amount=amount if amount not in (None, "") else txn.amount,
		raw_payload=raw_payload,
	)


def paid_via_label(txn):
	return "I&M" if is_imbank_txn(txn) else "Selcom"


def tanqr_reference(body):
	for channel in (body or {}).get("paymentChannel") or []:
		if (channel.get("paymentChannel") or "").upper() == "TANQR":
			return (channel.get("paymentReference") or "").strip()
	return ""


def imbank_bill_expiry(txn):
	"""When this control number stops being payable. Falls back to 24 hours after creation."""
	body = {}
	try:
		body = json.loads(getattr(txn, "raw_response", None) or "{}")
	except Exception:
		body = {}
	if not isinstance(body, dict):
		body = {}
	text = (body.get("billExpiryDate") or "").strip()
	if text:
		try:
			return get_datetime(text)
		except Exception:
			pass
	created = get_datetime(txn.creation) if getattr(txn, "creation", None) else now_datetime()
	return add_to_date(created, hours=24, as_datetime=True)


def _open_imbank_names(reference_doctype=None, reference_name=None, sales_invoice=None):
	if not frappe.db.exists("DocType", "IM Payment Transaction"):
		return []
	filters = {"status": "Pending"}
	if sales_invoice:
		filters["sales_invoice"] = sales_invoice
	elif reference_doctype and reference_name:
		filters["reference_doctype"] = reference_doctype
		filters["reference_name"] = reference_name
	else:
		return []
	return frappe.get_all(
		"IM Payment Transaction",
		filters=filters,
		pluck="name",
		order_by="creation desc",
		limit=20,
		ignore_permissions=True,
	)


def _mark_imbank_closed(txn, bill_status):
	bill_status = (bill_status or "EXPIRED").upper()
	txn.bill_status = "CANCELLED" if bill_status == "CANCELLED" else "EXPIRED"
	txn.status = "Cancelled" if bill_status == "CANCELLED" else "Expired"
	txn.save(ignore_permissions=True)
	frappe.db.commit()


def sync_imbank_txn(txn):
	"""Ask I&M about a pending bill. Paid bills settle. Expired bills stop reserving the amount."""
	if not txn or txn.status != "Pending":
		return txn.status if txn else None
	past_expiry = now_datetime() >= imbank_bill_expiry(txn)
	inquired = None
	try:
		from propms.api.v1.imbank.client import inquire_control

		inquired = inquire_control(txn.order_id)
	except Exception:
		if past_expiry:
			_mark_imbank_closed(txn, "EXPIRED")
		return txn.status
	code = str((inquired or {}).get("responseCode") or "").strip()
	bill_status = ((inquired or {}).get("billStatus") or "").upper()
	if bill_status == "PAID":
		transaction = inquired.get("transaction") if isinstance(inquired.get("transaction"), dict) else {}
		txn.bill_status = "PAID"
		txn.save(ignore_permissions=True)
		frappe.db.commit()
		settle_imbank_payment(
			txn,
			raw_payload=inquired.get("_payload") or inquired,
			selcom_ref=transaction.get("transactionReference") or txn.selcom_reference or txn.order_id,
			amount=transaction.get("transactionAmount") or inquired.get("billPaidAmount") or txn.amount,
		)
		txn.reload()
		return txn.status
	if code == "002" or bill_status in ("EXPIRED", "CANCELLED") or (past_expiry and bill_status != "PARTIALLY_PAID"):
		_mark_imbank_closed(txn, bill_status if bill_status == "CANCELLED" else "EXPIRED")
		return txn.status
	if bill_status and txn.bill_status != bill_status:
		txn.bill_status = bill_status
		txn.save(ignore_permissions=True)
		frappe.db.commit()
	return txn.status


def display_tanqr(txn, resumed=False):
	result = {
		"status": "success",
		"message": "TanQR {0} is still waiting for payment. Control number {1}.".format(
			txn.selcom_reference or "-", txn.order_id
		)
		if resumed
		else "Control number {0} created. Pay TanQR {1}.".format(
			txn.order_id, txn.selcom_reference or "-"
		),
		"action": "DISPLAY_TANQR",
		"payment_method": "TANQR",
		"payment_provider": "IMBANK",
		"order_id": txn.order_id,
		"control_number": txn.order_id,
		"tanqr_reference": txn.selcom_reference,
		"transaction_id": txn.name,
		"reference_doctype": txn.reference_doctype,
		"reference_name": txn.reference_name,
		"payment_workflow": txn.payment_workflow,
		"customer": txn.customer,
		"amount": flt(txn.amount),
		"currency": txn.currency or "TZS",
		"bill_status": txn.bill_status or "NOT_PAID",
		"resumed": 1 if resumed else 0,
	}
	if txn.sales_invoice:
		result["invoice_name"] = txn.sales_invoice
	if txn.sales_order:
		result["sales_order"] = txn.sales_order
	return result


def release_imbank_hold(sales_invoice=None, reference_doctype=None, reference_name=None):
	"""Drop a pending TanQR so another provider can take this payment.

	I&M has no cancel-order call. The control number can still be paid until it
	expires. A later paid callback still settles, and does not create a second
	Payment Entry when the invoice is already settled.
	"""
	names = _open_imbank_names(reference_doctype, reference_name, sales_invoice=sales_invoice)
	released = []
	for name in names:
		txn = frappe.get_doc("IM Payment Transaction", name)
		if txn.status != "Pending":
			continue
		txn.status = "Cancelled"
		txn.error_message = "Cancelled because another payment method was started."
		txn.save(ignore_permissions=True)
		released.append(txn.name)
	if released:
		frappe.db.commit()
	return released


def resume_open_imbank_payment(reference_doctype=None, reference_name=None, sales_invoice=None):
	"""Return the open TanQR for this document. Close it first when the bank bill has expired."""
	names = _open_imbank_names(reference_doctype, reference_name, sales_invoice)
	still_open = None
	for name in names:
		txn = frappe.get_doc("IM Payment Transaction", name)
		if now_datetime() >= imbank_bill_expiry(txn):
			sync_imbank_txn(txn)
			continue
		if still_open is None:
			still_open = txn
	if not still_open:
		return None
	still_open.reload()
	if still_open.status != "Pending":
		return None
	return display_tanqr(still_open, resumed=True)


def expire_imbank_transactions():
	"""Release invoices whose TanQR bill has passed its expiry."""
	if not frappe.db.exists("DocType", "IM Payment Transaction"):
		return {"status": "skipped"}
	names = frappe.get_all(
		"IM Payment Transaction",
		filters={"status": "Pending"},
		pluck="name",
		limit=100,
		order_by="creation asc",
		ignore_permissions=True,
	)
	closed = 0
	now = now_datetime()
	for name in names:
		try:
			txn = frappe.get_doc("IM Payment Transaction", name)
			if now < imbank_bill_expiry(txn):
				continue
			before = txn.status
			sync_imbank_txn(txn)
			txn.reload()
			if before == "Pending" and txn.status != "Pending":
				closed += 1
		except Exception:
			frappe.log_error(frappe.get_traceback(), "expire_imbank_transactions")
	return {"status": "success", "closed": closed}


def start_imbank_checkout(
	*,
	reference_doctype,
	reference_name,
	customer,
	amount,
	currency="TZS",
	payment_workflow=WORKFLOW_SALES_INVOICE_PAYMENT,
	payment_method="IMBANK",
	phone_number=None,
	buyer_remarks=None,
	merchant_remarks=None,
	sales_invoice=None,
	sales_order=None,
	extra_raw_request=None,
):
	"""Create an I&M control number and a payment log for this tenant payment."""
	if frappe.session.user == "Guest":
		frappe.throw(_("Authentication required"), frappe.AuthenticationError)

	pay_amount = flt(amount)
	if pay_amount <= 0:
		return {"status": "error", "message": "Payment amount must be greater than 0"}

	settings = get_settings()
	if not cint(getattr(settings, "enabled", 0)):
		return {"status": "error", "message": "I&M payments are turned off in IM Payment Settings."}
	sender = (settings.sender_code or "").strip()
	registered_customer = (settings.customer_name or "").strip()
	if not sender or not registered_customer:
		return {
			"status": "error",
			"message": "Set Sender Short Code and Registered Customer Name on IM Payment Settings.",
		}

	resumed = resume_open_imbank_payment(
		reference_doctype=reference_doctype,
		reference_name=reference_name,
		sales_invoice=sales_invoice,
	)
	if resumed:
		if sales_invoice:
			from propms.api.v1.payments.invoice_amount import _cancel_pending_selcom

			_cancel_pending_selcom(sales_invoice)
			frappe.db.commit()
		return resumed

	if sales_invoice:
		from propms.api.v1.payments.invoice_amount import replace_pending_invoice_checkouts

		replace_pending_invoice_checkouts(sales_invoice)

	tenant_name = ""
	if customer and frappe.db.exists("Customer", customer):
		tenant_name = frappe.db.get_value("Customer", customer, "customer_name") or customer
	description = buyer_remarks or "{0} {1}".format(reference_doctype, reference_name)
	if tenant_name:
		description = "{0} for {1}".format(description, tenant_name)

	expiry = add_to_date(now_datetime(), hours=24, as_datetime=True)
	body = {
		"customerName": registered_customer,
		"currency": currency or "TZS",
		"billDescription": (description or "Viva Towers payment")[:500],
		"billAmount": "{0:.2f}".format(float(pay_amount)),
		"billType": "FULL",
		"billExpiryDate": get_datetime(expiry).strftime("%Y-%m-%d %H:%M:%S"),
		"metadata": [
			{"reference": "{0}:{1}".format(reference_doctype or "", reference_name or "")},
			{"customer": customer or ""},
		],
	}

	try:
		response_body = create_collection_bill(body)
	except Exception as exc:
		return {"status": "error", "message": str(exc)}

	control_number = (response_body.get("controlNumber") or "").strip()
	if not control_number:
		return {"status": "error", "message": "I&M did not return a control number."}

	qr_ref = tanqr_reference(response_body)
	raw_request = {
		"payment_provider": "IMBANK",
		"order_id": control_number,
		"reference_doctype": reference_doctype,
		"reference_name": reference_name,
		"payment_workflow": payment_workflow,
		"customer": customer,
		"amount": pay_amount,
		"method": "IMBANK",
		"sender": sender,
		"registered_customer": registered_customer,
	}
	if extra_raw_request and isinstance(extra_raw_request, dict):
		raw_request.update(extra_raw_request)
		raw_request["payment_provider"] = "IMBANK"

	txn = frappe.get_doc(
		{
			"doctype": "IM Payment Transaction",
			"order_id": control_number,
			"payment_workflow": payment_workflow,
			"reference_doctype": reference_doctype,
			"reference_name": reference_name,
			"sales_invoice": sales_invoice,
			"sales_order": sales_order,
			"customer": customer,
			"amount": pay_amount,
			"currency": currency or "TZS",
			"phone_number": phone_number or "",
			"bill_status": response_body.get("billStatus") or "NOT_PAID",
			"status": "Pending",
			"selcom_reference": qr_ref,
			"qr_data": qr_ref,
			"raw_request": json.dumps(raw_request),
			"raw_response": json.dumps(response_body)[:65000],
		}
	)
	txn.insert(ignore_permissions=True)
	frappe.db.commit()

	return display_tanqr(txn, resumed=False)
