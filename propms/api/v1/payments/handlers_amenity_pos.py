# -*- coding: utf-8 -*-
"""Settle Selcom success for amenity booking (Paid POS SI + confirm request)."""

from __future__ import unicode_literals

import json

import frappe
from frappe.utils import cint, flt, now_datetime, today

from propms.api.v1.amenities.doctypes import AMENITY_BOOKING_REQUEST
from propms.api.v1.amenities.payment import get_amenity_payment_item_code
from propms.api.v1.payments.handlers_sales_order_pos import _allocate_pos_payment_amount
from propms.api.v1.imbank.checkout import paid_via_label
from propms.api.v1.payments.settle_claim import (
	CLAIM_ALREADY_SETTLED,
	CLAIM_IN_PROGRESS,
	CLAIM_RESUME_INVOICE,
	SettlementLockBusy,
	bind_invoice_to_txn,
	claim_payment_settlement,
	find_invoice_for_order,
	mark_txn_success,
	settlement_in_progress_response,
	settlement_lock,
)
from propms.api.v1.payments.workflows import (
	WORKFLOW_AMENITY_POS,
	get_mobile_cart_pos_profile_name,
)


def settle_amenity_pos(txn, order_id, selcom_ref=None, amount=None, raw_payload=None):
	if not txn:
		return {"status": "error", "message": "Payment transaction is required"}

	original_user = frappe.session.user
	frappe.set_user("Administrator")
	order_key = order_id or txn.order_id

	try:
		try:
			lock_cm = settlement_lock(order_key, txn.name, timeout=60)
			lock_cm.__enter__()
		except SettlementLockBusy:
			return settlement_in_progress_response(txn, order_key, WORKFLOW_AMENITY_POS)

		try:
			return _settle_locked(
				txn, order_key, selcom_ref=selcom_ref, amount=amount, raw_payload=raw_payload
			)
		finally:
			lock_cm.__exit__(None, None, None)
	except Exception as e:
		frappe.db.rollback()
		try:
			if txn and txn.name:
				frappe.db.set_value(
					txn.doctype, txn.name, "status", "Pending"
				)
				frappe.db.commit()
		except Exception:
			pass
		frappe.log_error(frappe.get_traceback(), "Selcom Amenity POS Error")
		return {"status": "error", "message": str(e)}
	finally:
		frappe.set_user(original_user)


def _already_settled_response(txn, order_id):
	return {
		"status": "success",
		"result": "SUCCESS",
		"message": "Transaction already processed successfully",
		"order_id": order_id or (txn.order_id if txn else None),
		"invoice": txn.sales_invoice,
		"payment_workflow": WORKFLOW_AMENITY_POS,
		"amount": flt(txn.amount) if txn else None,
		"currency": (txn.currency if txn else None) or "TZS",
		"payment_entry": None,
		"idempotent": True,
		"request_id": (txn.reference_name if txn else None),
	}


def _settle_locked(txn, order_id, selcom_ref=None, amount=None, raw_payload=None):
	outcome, txn = claim_payment_settlement(txn)

	if outcome == CLAIM_ALREADY_SETTLED:
		return _already_settled_response(txn, order_id)

	if outcome == CLAIM_IN_PROGRESS:
		existing = find_invoice_for_order(order_id)
		if existing:
			bind_invoice_to_txn(txn, existing)
			invoice = frappe.get_doc("Sales Invoice", existing)
			mark_txn_success(txn.name, invoice.name, selcom_ref, order_id, raw_payload)
			_finalize_request(txn, invoice, order_id, selcom_ref)
			_notify(invoice, order_id, selcom_ref, flt(invoice.grand_total), txn.reference_name)
			return _already_settled_response(txn, order_id)
		return settlement_in_progress_response(txn, order_id, WORKFLOW_AMENITY_POS)

	if outcome == CLAIM_RESUME_INVOICE:
		invoice = frappe.get_doc("Sales Invoice", txn.sales_invoice)
		if cint(invoice.docstatus) == 0:
			pos_profile_name = get_mobile_cart_pos_profile_name()
			pos_profile = frappe.get_doc("POS Profile", pos_profile_name)
			paid_amt = flt(amount) if amount and flt(amount) > 0 else flt(txn.amount)
			allocate_to = flt(invoice.grand_total) if flt(invoice.grand_total) > 0 else paid_amt
			_allocate_pos_payment_amount(invoice, allocate_to, pos_profile)
			invoice.flags.ignore_permissions = True
			invoice.save(ignore_permissions=True)
			invoice.submit()
		mark_txn_success(txn.name, invoice.name, selcom_ref, order_id, raw_payload)
		txn.reload()
		_finalize_request(txn, invoice, order_id, selcom_ref)
		_notify(invoice, order_id, selcom_ref, flt(invoice.grand_total), txn.reference_name)
		return _already_settled_response(txn, order_id)

	existing = find_invoice_for_order(order_id)
	if existing:
		bind_invoice_to_txn(txn, existing)
		invoice = frappe.get_doc("Sales Invoice", existing)
		mark_txn_success(txn.name, invoice.name, selcom_ref, order_id, raw_payload)
		_finalize_request(txn, invoice, order_id, selcom_ref)
		_notify(invoice, order_id, selcom_ref, flt(invoice.grand_total), txn.reference_name)
		return _already_settled_response(txn, order_id)

	intent = _load_intent(txn)
	if not intent:
		_release_claim_to_pending(txn, "Missing amenity purchase intent")
		return {
			"status": "error",
			"message": "Amenity purchase intent not found on transaction",
		}

	req_id = (intent.get("amenity_booking_request") or txn.reference_name or "").strip()
	if not req_id or not frappe.db.exists(AMENITY_BOOKING_REQUEST, req_id):
		_release_claim_to_pending(txn, "Amenity Booking Request missing")
		return {"status": "error", "message": "Amenity Booking Request not found for payment"}

	pos_profile_name = get_mobile_cart_pos_profile_name()
	pos_profile = frappe.get_doc("POS Profile", pos_profile_name)

	customer = intent.get("customer") or (txn.customer if txn else None)
	if not customer:
		_release_claim_to_pending(txn, "Customer missing")
		return {"status": "error", "message": "Customer missing on amenity payment intent"}

	company = intent.get("company") or pos_profile.company
	lease = intent.get("lease")
	cost_center = intent.get("cost_center")
	lines = intent.get("lines") or []
	if not lines:
		item_code = intent.get("fee_item") or get_amenity_payment_item_code()
		rate = flt(intent.get("fee_amount") or txn.amount)
		lines = [{"item_code": item_code, "qty": 1, "rate": rate, "amount": rate}]

	fee_item_code = intent.get("fee_item") or get_amenity_payment_item_code()

	invoice = frappe.new_doc("Sales Invoice")
	invoice.flags.ignore_permissions = True
	invoice.flags.ignore_mandatory = True
	invoice.flags.ignore_push_and_realtime = True
	invoice.customer = customer
	invoice.company = company
	invoice.is_pos = 1
	invoice.pos_profile = pos_profile_name
	invoice.posting_date = today()
	invoice.due_date = today()
	invoice.update_stock = 0
	if cost_center:
		invoice.cost_center = cost_center
	if lease and invoice.meta.has_field("lease"):
		invoice.lease = lease
	if invoice.meta.has_field("lease_item"):
		invoice.lease_item = fee_item_code

	invoice.set_pos_fields()

	if lease and invoice.meta.has_field("lease"):
		invoice.lease = lease
	if cost_center:
		invoice.cost_center = cost_center

	invoice.items = []
	for line in lines:
		invoice.append(
			"items",
			{
				"item_code": line["item_code"],
				"qty": flt(line.get("qty") or 1),
				"rate": flt(line.get("rate")),
				"cost_center": cost_center,
			},
		)

	order_key = (order_id or txn.order_id or "").strip()
	invoice.remarks = (
		"Mobile amenity booking {0}. Paid via Selcom ({1}). Order: {2}.".format(
			req_id, selcom_ref or order_key, order_key
		)
	)
	if order_key and invoice.meta.has_field("selcom_order_id"):
		invoice.selcom_order_id = order_key

	invoice.set_missing_values()
	invoice.calculate_taxes_and_totals()
	try:
		invoice.insert(ignore_permissions=True)
	except (frappe.UniqueValidationError, frappe.DuplicateEntryError):
		existing = find_invoice_for_order(order_key)
		if not existing:
			raise
		bind_invoice_to_txn(txn, existing)
		invoice = frappe.get_doc("Sales Invoice", existing)
		mark_txn_success(txn.name, invoice.name, selcom_ref, order_id, raw_payload)
		_finalize_request(txn, invoice, order_id, selcom_ref)
		_notify(invoice, order_id, selcom_ref, flt(invoice.grand_total), req_id)
		return _already_settled_response(txn, order_id)

	bind_invoice_to_txn(txn, invoice.name)

	paid_amt = flt(amount) if amount and flt(amount) > 0 else flt(txn.amount)
	allocate_to = flt(invoice.grand_total) if flt(invoice.grand_total) > 0 else paid_amt
	_allocate_pos_payment_amount(invoice, allocate_to, pos_profile)
	invoice.flags.ignore_permissions = True
	invoice.save(ignore_permissions=True)
	invoice.submit()

	mark_txn_success(txn.name, invoice.name, selcom_ref, order_id, raw_payload)
	txn.reload()
	_finalize_request(txn, invoice, order_id, selcom_ref)
	_notify(invoice, order_id, selcom_ref, flt(invoice.grand_total), req_id)
	return _already_settled_response(txn, order_id)


def _finalize_request(txn, invoice, order_id, selcom_ref):
	req_id = (txn.reference_name or "").strip()
	if not req_id or not frappe.db.exists(AMENITY_BOOKING_REQUEST, req_id):
		return

	from propms.api.v1.amenities.hold import (
		audit_transition,
		flag_reconciliation,
		lock_amenity_row,
	)
	from propms.api.v1.amenities.overlap import find_conflicting_booking

	req = frappe.get_doc(AMENITY_BOOKING_REQUEST, req_id, for_update=True)
	paid_amt = flt(invoice.grand_total) if invoice else flt(txn.amount)
	expected = flt(req.amount)
	txn_currency = (txn.currency or "TZS").strip().upper()
	req_currency = (req.currency or "TZS").strip().upper()

	if expected > 0 and abs(paid_amt - expected) > 0.05:
		req.db_set(
			{
				"payment_status": "Paid",
				"sales_invoice": invoice.name if invoice else None,
				"paid_on": now_datetime(),
				"selcom_order_id": order_id or txn.order_id,
			},
			update_modified=True,
		)
		req.reload()
		flag_reconciliation(
			req,
			"Paid amount {0} does not match reservation amount {1}.".format(
				paid_amt, expected
			),
		)
		frappe.db.commit()
		return

	if txn_currency and req_currency and txn_currency != req_currency:
		req.db_set(
			{
				"payment_status": "Paid",
				"sales_invoice": invoice.name if invoice else None,
				"paid_on": now_datetime(),
				"selcom_order_id": order_id or txn.order_id,
			},
			update_modified=True,
		)
		req.reload()
		flag_reconciliation(
			req,
			"Paid currency {0} does not match reservation currency {1}.".format(
				txn_currency, req_currency
			),
		)
		frappe.db.commit()
		return

	paid_values = {
		"payment_status": "Paid",
		"sales_invoice": invoice.name if invoice else None,
		"amount": expected or paid_amt,
		"paid_on": now_datetime(),
		"selcom_order_id": order_id or txn.order_id,
	}
	req.db_set(paid_values, update_modified=True)
	req.reload()
	audit_transition(
		req.name,
		"Payment verified for order {0}.".format(order_id or txn.order_id),
	)

	try:
		lock_amenity_row(req.amenity)
		if req.status in ("Expired", "Cancelled", "Rejected"):
			_restore_or_reconcile_late_payment(req)
			return

		amenity_auto = cint(frappe.db.get_value("Amenity", req.amenity, "auto_approval"))
		if req.status == "Open" and amenity_auto:
			from propms.api.v1.amenities.request import fulfill_request_to_series_and_bookings

			fulfill_request_to_series_and_bookings(req, notify=True, commit=True)
		else:
			frappe.db.commit()
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Amenity fulfill after payment")
		frappe.db.commit()


def _restore_or_reconcile_late_payment(req):
	"""Confirm a late payment only when the original slot is still free."""
	from frappe.utils import get_datetime, now_datetime

	from propms.api.v1.amenities.hold import audit_transition, flag_reconciliation
	from propms.api.v1.amenities.overlap import find_conflicting_booking

	start_dt = None
	try:
		start_dt = get_datetime("{0} {1}".format(req.booking_date, req.start_time))
	except Exception:
		start_dt = None
	if start_dt and start_dt < now_datetime():
		flag_reconciliation(
			req,
			"Payment arrived after the reservation start time. Slot was not rebooked.",
		)
		frappe.db.commit()
		return

	conflict = find_conflicting_booking(
		req.amenity,
		req.booking_date,
		req.start_time,
		req.end_time,
		0,
		exclude_request=req.name,
	)
	if conflict:
		flag_reconciliation(
			req,
			"Payment arrived after the slot was released and taken by {0}.".format(
				conflict.name
			),
		)
		frappe.db.commit()
		return

	frappe.db.set_value(
		AMENITY_BOOKING_REQUEST,
		req.name,
		"status",
		"Open",
		update_modified=True,
	)
	if frappe.db.exists("DocType", "Amenity Booking Request Item"):
		frappe.db.sql(
			"""
			UPDATE `tabAmenity Booking Request Item`
			SET status = 'Pending'
			WHERE parent = %s AND parenttype = %s
			""",
			(req.name, AMENITY_BOOKING_REQUEST),
		)
	audit_transition(req.name, "Late payment restored the original reservation.")
	req.reload()
	amenity_auto = cint(frappe.db.get_value("Amenity", req.amenity, "auto_approval"))
	if amenity_auto:
		from propms.api.v1.amenities.request import fulfill_request_to_series_and_bookings

		fulfill_request_to_series_and_bookings(req, notify=True, commit=True)
	else:
		frappe.db.commit()



def _load_intent(txn):
	raw = getattr(txn, "raw_request", None) or ""
	try:
		data = json.loads(raw) if isinstance(raw, str) else (raw or {})
	except Exception:
		data = {}
	if data.get("amenity_purchase") or data.get("payment_workflow") == WORKFLOW_AMENITY_POS:
		return data
	extra = data.get("extra_raw_request") or data.get("extra") or {}
	if isinstance(extra, str):
		try:
			extra = json.loads(extra)
		except Exception:
			extra = {}
	if extra.get("amenity_purchase") or extra.get("payment_workflow") == WORKFLOW_AMENITY_POS:
		return extra
	if data.get("amenity_booking_request") and data.get("lines"):
		return data
	return None


def _release_claim_to_pending(txn, reason):
	try:
		frappe.db.set_value(
			txn.doctype,
			txn.name,
			{"status": "Pending", "error_message": reason},
		)
		frappe.db.commit()
	except Exception:
		pass


def _notify(invoice, order_id, selcom_ref, amount, request_id):
	try:
		frappe.publish_realtime(
			event="payment_success",
			message={
				"invoice": invoice.name if invoice else None,
				"order_id": order_id,
				"selcom_ref": selcom_ref,
				"amount": amount,
				"payment_workflow": WORKFLOW_AMENITY_POS,
				"type": "amenity_paid",
				"request_id": request_id,
			},
			after_commit=True,
		)
	except Exception:
		pass
