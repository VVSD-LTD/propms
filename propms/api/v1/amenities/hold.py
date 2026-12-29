# -*- coding: utf-8 -*-
"""Paid amenity hold, processing protection, and payment-state helpers.

Reservation status and payment_status keep the existing DocType values:
Open / Approved / Rejected / Cancelled / Expired
Not Required / Unpaid / Pending / Paid / Failed

``Pending`` is the processing state: checkout has started and the slot stays
protected until the payment is resolved or the bounded reconciliation window ends.
"""

from __future__ import unicode_literals

import hashlib
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime

from propms.api.v1.amenities.doctypes import AMENITY_BOOKING_REQUEST

ACTIVE_UNPAID_PAYMENT = ("Unpaid", "Pending", "Failed")
PROCESSING_PAYMENT = ("Pending",)
UNPAID_HOLD_PAYMENT = ("Unpaid", "Failed")

DEFAULT_SELCOM_PROCESSING_MINUTES = 15
DEFAULT_IMBANK_PROCESSING_MINUTES = 60
DEFAULT_RECONCILIATION_MINUTES = 15

SELCOM_TXN = "Selcom Payment Transaction Log"
IMBANK_TXN = "IM Payment Transaction"
AMENITY_POS = "amenity_pos"


def isoformat_site(value):
	"""Timezone-aware ISO timestamp in the site timezone."""
	if not value:
		return None
	dt = get_datetime(value)
	tzname = "Africa/Dar_es_Salaam"
	try:
		tzname = frappe.utils.get_system_timezone() or tzname
	except Exception:
		pass
	try:
		from zoneinfo import ZoneInfo

		tz = ZoneInfo(tzname)
		if dt.tzinfo is None:
			dt = dt.replace(tzinfo=tz)
		else:
			dt = dt.astimezone(tz)
	except Exception:
		try:
			import pytz

			tz = pytz.timezone(tzname)
			if dt.tzinfo is None:
				dt = tz.localize(dt)
			else:
				dt = dt.astimezone(tz)
		except Exception:
			pass
	return dt.isoformat()


def server_time():
	return isoformat_site(now_datetime())


def _lock_key(prefix, *parts):
	raw = "|".join(str(p or "") for p in parts)
	digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
	return "propms_{0}_{1}".format(prefix, digest)[:64]


@contextmanager
def advisory_lock(prefix, *parts, timeout=15):
	"""GET_LOCK that survives commits during checkout and settlement."""
	key = _lock_key(prefix, *parts)
	got = frappe.db.sql("SELECT GET_LOCK(%s, %s)", (key, int(timeout)))[0][0]
	if not int(got or 0):
		raise AmenityLockBusy(key)
	try:
		yield key
	finally:
		try:
			frappe.db.sql("SELECT RELEASE_LOCK(%s)", (key,))
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Amenity RELEASE_LOCK")


class AmenityLockBusy(Exception):
	def __init__(self, key):
		self.key = key
		super(AmenityLockBusy, self).__init__("Amenity lock busy: {0}".format(key))


def lock_amenity_row(amenity_name):
	"""Serialize slot checks for one amenity."""
	if not amenity_name:
		return
	frappe.db.sql("SELECT name FROM `tabAmenity` WHERE name = %s FOR UPDATE", (amenity_name,))


def hold_minutes_for(amenity_name):
	mins = cint(frappe.db.get_value("Amenity", amenity_name, "payment_hold_minutes"))
	if mins < 0:
		mins = 0
	return mins


def processing_minutes_for(amenity_name, payment_provider=None, payment_method=None):
	provider = (payment_provider or "").strip().upper()
	method = (payment_method or "").strip().upper()
	imbank = provider in ("IMBANK", "I&M", "IANDM") or method in (
		"TANQR",
		"IMBANK",
		"I&M",
		"IANDM",
	)
	field = "imbank_processing_minutes" if imbank else "selcom_processing_minutes"
	default = (
		DEFAULT_IMBANK_PROCESSING_MINUTES if imbank else DEFAULT_SELCOM_PROCESSING_MINUTES
	)
	meta = frappe.get_meta("Amenity")
	if meta.has_field(field):
		mins = cint(frappe.db.get_value("Amenity", amenity_name, field))
		if mins > 0:
			return mins
	return default


def reconciliation_minutes_for(amenity_name):
	meta = frappe.get_meta("Amenity")
	if meta.has_field("payment_reconciliation_minutes"):
		mins = cint(
			frappe.db.get_value("Amenity", amenity_name, "payment_reconciliation_minutes")
		)
		if mins > 0:
			return mins
	return DEFAULT_RECONCILIATION_MINUTES


def computed_hold_expires_at(req):
	existing = getattr(req, "hold_expires_at", None)
	if existing:
		return get_datetime(existing)
	mins = hold_minutes_for(req.amenity)
	if mins <= 0 or not getattr(req, "creation", None):
		return None
	return add_to_date(req.creation, minutes=mins)


def hold_is_valid(req, now=None):
	now = now or now_datetime()
	deadline = computed_hold_expires_at(req)
	if not deadline:
		return True
	return deadline > now


def processing_deadline(req):
	value = getattr(req, "processing_expires_at", None)
	if not value:
		return None
	return get_datetime(value)


def reconciliation_deadline(req):
	deadline = processing_deadline(req)
	if not deadline:
		return None
	return add_to_date(deadline, minutes=reconciliation_minutes_for(req.amenity))


def is_processing(req):
	return (
		(getattr(req, "status", None) or "") == "Open"
		and cint(getattr(req, "require_payment", 0))
		and (getattr(req, "payment_status", None) or "") in PROCESSING_PAYMENT
	)


def processing_protects_slot(req, now=None):
	"""Slot stays protected while payment is unresolved inside the bounded window."""
	if not is_processing(req):
		return False
	now = now or now_datetime()
	recon = reconciliation_deadline(req)
	if recon:
		return recon > now
	# Legacy Pending rows with no processing deadline: keep the original hold,
	# then the reconciliation grace measured from hold expiry.
	hold_end = computed_hold_expires_at(req)
	if not hold_end:
		return True
	grace_end = add_to_date(hold_end, minutes=reconciliation_minutes_for(req.amenity))
	return grace_end > now


def slot_protected(req, now=None):
	now = now or now_datetime()
	status = getattr(req, "status", None) or ""
	pay = getattr(req, "payment_status", None) or ""
	if status in ("Cancelled", "Expired", "Rejected"):
		return False
	if status == "Approved":
		return pay == "Paid" or not cint(getattr(req, "require_payment", 0))
	if status != "Open":
		return False
	if not cint(getattr(req, "require_payment", 0)):
		return True
	if pay == "Paid":
		return True
	if pay == "Pending":
		return processing_protects_slot(req, now=now)
	if pay in UNPAID_HOLD_PAYMENT:
		return hold_is_valid(req, now=now)
	return False


def audit_transition(req_name, message):
	try:
		doc = frappe.get_doc(AMENITY_BOOKING_REQUEST, req_name)
		doc.add_comment("Info", message)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "amenity hold audit")


def find_active_unpaid_hold(tenant, amenity, now=None):
	"""Open unpaid/processing/failed-but-still-held request for this tenant + amenity."""
	now = now or now_datetime()
	if not tenant or not amenity:
		return None
	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	fields = [
		"name",
		"status",
		"payment_status",
		"require_payment",
		"amenity",
		"tenant",
		"creation",
		"booking_date",
		"start_time",
		"end_time",
		"amount",
		"currency",
		"selcom_order_id",
	]
	for extra in (
		"hold_expires_at",
		"processing_expires_at",
		"payment_provider",
		"payment_method",
		"requires_reconciliation",
	):
		if meta.has_field(extra):
			fields.append(extra)
	rows = frappe.get_all(
		AMENITY_BOOKING_REQUEST,
		filters={
			"tenant": tenant,
			"amenity": amenity,
			"status": "Open",
			"require_payment": 1,
			"payment_status": ["in", list(ACTIVE_UNPAID_PAYMENT)],
		},
		fields=fields,
		order_by="creation desc",
		ignore_permissions=True,
	)
	for row in rows:
		if slot_protected(row, now=now):
			return row
	return None


def ensure_hold_expires_at(req):
	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	if not meta.has_field("hold_expires_at"):
		return computed_hold_expires_at(req)
	if getattr(req, "hold_expires_at", None):
		return get_datetime(req.hold_expires_at)
	deadline = computed_hold_expires_at(req)
	if deadline:
		frappe.db.set_value(
			AMENITY_BOOKING_REQUEST,
			req.name,
			"hold_expires_at",
			deadline,
			update_modified=False,
		)
		req.hold_expires_at = deadline
	return deadline


def find_request_transactions(request_id):
	rows = []
	if frappe.db.exists("DocType", SELCOM_TXN):
		for row in frappe.get_all(
			SELCOM_TXN,
			filters={
				"reference_doctype": AMENITY_BOOKING_REQUEST,
				"reference_name": request_id,
			},
			fields=[
				"name",
				"order_id",
				"status",
				"payment_channel",
				"amount",
				"currency",
				"creation",
				"gateway_url",
				"qr_data",
				"phone_number",
				"selcom_reference",
			],
			order_by="creation desc",
			ignore_permissions=True,
		):
			row["doctype"] = SELCOM_TXN
			row["payment_provider"] = "SELCOM"
			rows.append(row)
	if frappe.db.exists("DocType", IMBANK_TXN):
		im_fields = [
			"name",
			"order_id",
			"status",
			"amount",
			"currency",
			"creation",
			"selcom_reference",
		]
		im_meta = frappe.get_meta(IMBANK_TXN)
		if im_meta.has_field("payment_channel"):
			im_fields.append("payment_channel")
		if im_meta.has_field("bill_status"):
			im_fields.append("bill_status")
		for row in frappe.get_all(
			IMBANK_TXN,
			filters={
				"reference_doctype": AMENITY_BOOKING_REQUEST,
				"reference_name": request_id,
			},
			fields=im_fields,
			order_by="creation desc",
			ignore_permissions=True,
		):
			row["doctype"] = IMBANK_TXN
			row["payment_provider"] = "IMBANK"
			row["payment_channel"] = row.get("payment_channel") or "TANQR"
			rows.append(row)
	rows.sort(key=lambda r: str(r.get("creation") or ""), reverse=True)
	return rows


def latest_open_transaction(request_id):
	for row in find_request_transactions(request_id):
		if (row.get("status") or "") in ("Pending", "Processing"):
			return row
	return None


def latest_transaction(request_id):
	rows = find_request_transactions(request_id)
	return rows[0] if rows else None


def imbank_still_payable(txn_row):
	"""Local I&M cancel does not close the bank control number."""
	if not txn_row or txn_row.get("doctype") != IMBANK_TXN:
		return False
	if (txn_row.get("status") or "") == "Success":
		return False
	try:
		from propms.api.v1.imbank.checkout import imbank_bill_expiry

		txn = frappe.get_doc(IMBANK_TXN, txn_row["name"])
		return now_datetime() < imbank_bill_expiry(txn) and (txn.status or "") != "Success"
	except Exception:
		return (txn_row.get("status") or "") in ("Pending", "Processing", "Cancelled")


def payment_outcome_unresolved(req):
	if (getattr(req, "payment_status", None) or "") == "Paid":
		return False
	open_txn = latest_open_transaction(req.name)
	if open_txn:
		return True
	if is_processing(req) and processing_protects_slot(req):
		return True
	for row in find_request_transactions(req.name):
		if imbank_still_payable(row) and (row.get("status") or "") != "Failed":
			# Cancelled locally, bank reference may still accept payment.
			if (row.get("status") or "") == "Cancelled":
				return True
	return False


def resume_checkout_response(txn_row):
	"""Rebuild the original checkout payload for an in-flight order."""
	if not txn_row:
		return None
	if txn_row.get("doctype") == IMBANK_TXN:
		from propms.api.v1.imbank.checkout import display_tanqr

		txn = frappe.get_doc(IMBANK_TXN, txn_row["name"])
		return display_tanqr(txn, resumed=True)

	txn = frappe.get_doc(SELCOM_TXN, txn_row["name"])
	method = (txn.payment_channel or "MOBILE_MONEY").upper()
	out = {
		"status": "success",
		"order_id": txn.order_id,
		"transaction_id": txn.name,
		"reference_doctype": txn.reference_doctype,
		"reference_name": txn.reference_name,
		"payment_workflow": txn.payment_workflow,
		"amount": flt(txn.amount),
		"currency": txn.currency or "TZS",
		"payment_method": method,
		"payment_provider": "SELCOM",
		"resumed": 1,
	}
	if method == "MOBILE_MONEY":
		out["message"] = (
			"A mobile-money payment is already in progress for this reservation."
		)
		out["phone_number"] = txn.phone_number
		out["action"] = "WAIT_FOR_USSD_PIN"
	elif method == "QR_CODE":
		out["message"] = "A QR payment is already in progress for this reservation."
		out["qr_data"] = txn.qr_data
		out["gateway_url"] = txn.gateway_url
		out["action"] = "DISPLAY_QR"
	else:
		out["message"] = "A card payment session is already in progress for this reservation."
		out["gateway_url"] = txn.gateway_url
		out["action"] = "OPEN_WEBVIEW"
	return out


def mark_processing(req, payment_provider, payment_method):
	now = now_datetime()
	mins = processing_minutes_for(req.amenity, payment_provider, payment_method)
	deadline = add_to_date(now, minutes=mins)
	values = {"payment_status": "Pending"}
	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	if meta.has_field("processing_expires_at"):
		values["processing_expires_at"] = deadline
	if meta.has_field("payment_provider"):
		values["payment_provider"] = payment_provider
	if meta.has_field("payment_method"):
		values["payment_method"] = payment_method
	if meta.has_field("hold_expires_at") and not getattr(req, "hold_expires_at", None):
		values["hold_expires_at"] = computed_hold_expires_at(req)
	frappe.db.set_value(AMENITY_BOOKING_REQUEST, req.name, values, update_modified=True)
	req.payment_status = "Pending"
	req.processing_expires_at = deadline
	req.payment_provider = payment_provider
	req.payment_method = payment_method
	audit_transition(
		req.name,
		"Payment processing started ({0} {1}). Slot protected until {2}.".format(
			payment_provider or "-", payment_method or "-", deadline
		),
	)
	return deadline


def apply_amenity_payment_cancel(txn):
	"""Update the amenity reservation after a local payment cancel.

	Selcom cancel-order is treated as a definitive cancel after a status check.
	I&M has no cancel-order: the bank reference can still be paid, so the
	reservation stays in processing until the provider result or the bounded window.
	"""
	if not txn:
		return
	if (getattr(txn, "reference_doctype", None) or "") != AMENITY_BOOKING_REQUEST:
		return
	req_name = (getattr(txn, "reference_name", None) or "").strip()
	if not req_name or not frappe.db.exists(AMENITY_BOOKING_REQUEST, req_name):
		return

	from propms.api.v1.imbank.checkout import is_imbank_txn

	req = frappe.get_doc(AMENITY_BOOKING_REQUEST, req_name)
	if (req.payment_status or "") == "Paid":
		return

	row = {
		"name": txn.name,
		"doctype": txn.doctype,
		"status": txn.status,
		"order_id": txn.order_id,
	}
	synced = sync_transaction_with_provider(row)
	if synced and getattr(synced, "status", None) == "Success":
		return

	if is_imbank_txn(txn):
		audit_transition(
			req_name,
			"I&M payment cancelled locally. The control number may still be payable.",
		)
		if (req.payment_status or "") != "Pending":
			frappe.db.set_value(
				AMENITY_BOOKING_REQUEST,
				req_name,
				"payment_status",
				"Pending",
				update_modified=True,
			)
		frappe.db.commit()
		return

	req.reload()
	apply_definitive_payment_failure(req, reason="Payment cancelled")
	frappe.db.commit()


def apply_definitive_payment_failure(req, reason=None):
	"""Retry on the original countdown, or expire once that countdown has ended."""
	req.reload()
	if (req.payment_status or "") == "Paid":
		return req
	if hold_is_valid(req):
		values = {"payment_status": "Failed"}
		meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
		if meta.has_field("processing_expires_at"):
			values["processing_expires_at"] = None
		frappe.db.set_value(AMENITY_BOOKING_REQUEST, req.name, values, update_modified=True)
		audit_transition(
			req.name,
			"Payment failed while the original hold is still valid. Retry allowed. {0}".format(
				reason or ""
			).strip(),
		)
	else:
		from propms.api.v1.amenities.lifecycle import expire_open_request

		expire_open_request(req.name, reason=reason or "Payment failed after hold expiry")
	req.reload()
	return req


def can_resume_payment(req):
	if (getattr(req, "status", None) or "") != "Open":
		return False
	if not cint(getattr(req, "require_payment", 0)):
		return False
	pay = getattr(req, "payment_status", None) or ""
	if pay == "Paid":
		return False
	if cint(getattr(req, "requires_reconciliation", 0)):
		return False
	if pay == "Pending":
		return True
	if pay in UNPAID_HOLD_PAYMENT:
		return hold_is_valid(req)
	return False


def can_cancel_request(req):
	if (getattr(req, "status", None) or "") != "Open":
		return False
	if payment_outcome_unresolved(req):
		return False
	return True


def can_retry_payment(req):
	if (getattr(req, "status", None) or "") != "Open":
		return False
	if not cint(getattr(req, "require_payment", 0)):
		return False
	if cint(getattr(req, "requires_reconciliation", 0)):
		return False
	if (getattr(req, "payment_status", None) or "") not in ("Failed", "Unpaid"):
		return False
	return hold_is_valid(req)


def booking_payment_payload(req, booking_id=None):
	"""Additive booking/payment fields for create, checkout, and list rows."""
	if isinstance(req, str):
		req = frappe.get_doc(AMENITY_BOOKING_REQUEST, req)
	txn = latest_transaction(req.name) if getattr(req, "name", None) else None
	open_txn = latest_open_transaction(req.name) if getattr(req, "name", None) else None
	provider = getattr(req, "payment_provider", None) or (
		(txn or {}).get("payment_provider")
	)
	method = getattr(req, "payment_method", None) or (txn or {}).get("payment_channel")
	order_id = getattr(req, "selcom_order_id", None) or (txn or {}).get("order_id")
	hold_mins = 0
	if cint(getattr(req, "require_payment", 0)):
		hold_mins = hold_minutes_for(req.amenity)
	booking_status = getattr(req, "status", None)
	linked = booking_id or getattr(req, "booking", None)
	if booking_status == "Approved" and linked:
		booking_status = (
			frappe.db.get_value("Amenity Booking", linked, "status") or booking_status
		)
	payload = {
		"success": True,
		"request_id": getattr(req, "name", None),
		"booking_id": linked or None,
		"amenity": getattr(req, "amenity", None),
		"booking_date": str(getattr(req, "booking_date", "") or ""),
		"start_time": str(getattr(req, "start_time", "") or ""),
		"end_time": str(getattr(req, "end_time", "") or ""),
		"booking_status": booking_status,
		"payment_status": getattr(req, "payment_status", None) or "Not Required",
		"payment_required": 1 if cint(getattr(req, "require_payment", 0)) else 0,
		"payment_provider": provider,
		"payment_method": method,
		"order_id": order_id,
		"transaction_status": (open_txn or txn or {}).get("status"),
		"amount": flt(getattr(req, "amount", 0) or 0),
		"currency": getattr(req, "currency", None) or "TZS",
		"payment_hold_minutes": hold_mins,
		"hold_expires_at": isoformat_site(computed_hold_expires_at(req)),
		"processing_expires_at": isoformat_site(getattr(req, "processing_expires_at", None)),
		"server_time": server_time(),
		"slot_protected": 1 if slot_protected(req) else 0,
		"can_resume_payment": 1 if can_resume_payment(req) else 0,
		"can_cancel": 1 if can_cancel_request(req) else 0,
		"can_retry_payment": 1 if can_retry_payment(req) else 0,
		"requires_reconciliation": 1
		if cint(getattr(req, "requires_reconciliation", 0))
		else 0,
	}
	return payload


def enrich_list_row(row):
	"""Add hold/payment fields onto a get_my_amenity_bookings row."""
	kind = row.get("kind")
	if kind == "request" and row.get("request_id"):
		try:
			req = frappe.get_doc(AMENITY_BOOKING_REQUEST, row.get("request_id"))
			ensure_hold_expires_at(req)
			payload = booking_payment_payload(req, booking_id=row.get("booking_id"))
			row.update(payload)
			row["status"] = req.status
			row["request_status"] = req.status
		except Exception:
			frappe.log_error(frappe.get_traceback(), "enrich amenity request row")
		return row
	if kind == "booking":
		row["success"] = True
		row["booking_status"] = row.get("status")
		row["server_time"] = server_time()
		req_name = row.get("request") or row.get("request_id")
		if req_name and frappe.db.exists(AMENITY_BOOKING_REQUEST, req_name):
			try:
				req = frappe.get_doc(AMENITY_BOOKING_REQUEST, req_name)
				payload = booking_payment_payload(req, booking_id=row.get("booking_id"))
				payload["booking_status"] = row.get("status")
				payload["booking_id"] = row.get("booking_id")
				row.update(payload)
			except Exception:
				pass
		else:
			row.setdefault("payment_required", 0)
			row.setdefault("slot_protected", 1 if row.get("status") == "Confirmed" else 0)
			row.setdefault("can_resume_payment", 0)
			row.setdefault("can_cancel", 1 if row.get("status") == "Confirmed" else 0)
			row.setdefault("can_retry_payment", 0)
			row.setdefault("requires_reconciliation", 0)
	return row


def resolve_provider_name(payment_provider=None, payment_method=None):
	from propms.api.v1.payments.providers import PROVIDER_IMBANK, resolve_provider

	provider = resolve_provider(payment_provider, payment_method)
	if provider == PROVIDER_IMBANK:
		return "IMBANK", "TANQR"
	method = (payment_method or "MOBILE_MONEY").strip().upper() or "MOBILE_MONEY"
	return "SELCOM", method


def sync_transaction_with_provider(txn_row):
	"""Ask the provider for the current result. A timeout leaves the txn Pending."""
	if not txn_row:
		return None
	try:
		if txn_row.get("doctype") == IMBANK_TXN:
			from propms.api.v1.imbank.checkout import sync_imbank_txn

			txn = frappe.get_doc(IMBANK_TXN, txn_row["name"])
			sync_imbank_txn(txn)
			txn.reload()
			return txn

		from propms.api.v1.payments.selcom_client import SelcomClient

		txn = frappe.get_doc(SELCOM_TXN, txn_row["name"])
		if txn.status in ("Success", "Failed", "Cancelled", "Expired"):
			return txn
		client = SelcomClient()
		if not (client.enabled and client.vendor_id):
			return txn
		status_res = client.get("/v1/checkout/order-status", {"order_id": txn.order_id})
		if not status_res:
			return txn
		data = status_res.get("data")
		payment_status = None
		selcom_transid = None
		if isinstance(data, list) and data:
			row0 = data[0] or {}
			payment_status = row0.get("payment_status") or row0.get("order_status")
			selcom_transid = row0.get("transid") or row0.get("reference")
		elif isinstance(data, dict):
			payment_status = data.get("payment_status") or data.get("order_status")
			selcom_transid = data.get("transid") or data.get("reference")
		if not selcom_transid:
			selcom_transid = status_res.get("transid") or status_res.get("reference")
		normalized = (payment_status or "").strip().upper()
		if normalized in ("COMPLETED", "SUCCESS", "PAID"):
			from propms.api.v1.payments.webhook import process_successful_payment

			process_successful_payment(
				order_id=txn.order_id,
				selcom_ref=selcom_transid or txn.order_id,
				amount=txn.amount,
				raw_payload=status_res,
			)
			txn.reload()
			return txn
		if normalized in ("CANCELLED", "CANCELED", "FAILED", "REJECTED", "EXPIRED", "USERCANCELLED"):
			txn.status = "Cancelled" if "CANCEL" in normalized else "Failed"
			txn.error_message = "Provider status {0}".format(normalized)
			txn.save(ignore_permissions=True)
			frappe.db.commit()
		return txn
	except Exception:
		frappe.log_error(frappe.get_traceback(), "sync amenity payment")
		return None


def notify_reconciliation(req, reason):
	try:
		from propms.api.v1.amenities.notify import (
			_enqueue_staff_fcm,
			_enqueue_tenant_fcm,
			_get_amenity_staff_recipients,
		)

		amenity_label = (
			frappe.db.get_value("Amenity", req.amenity, "amenity_name") or req.amenity
		)
		title = "Amenity payment needs review"
		body = (
			"{0} payment for {1} on {2} {3}-{4} was received, but the reservation "
			"could not be confirmed. {5}"
		).format(
			req.name,
			amenity_label,
			req.booking_date,
			req.start_time,
			req.end_time,
			reason or "",
		)
		payload = {
			"type": "amenity_payment_reconciliation",
			"request_id": req.name,
			"amenity": req.amenity,
			"booking_date": str(req.booking_date or ""),
		}
		_enqueue_tenant_fcm(req.tenant, title, body, payload)
		staff = _get_amenity_staff_recipients()
		_enqueue_staff_fcm(staff, title, body, payload)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "notify amenity reconciliation")


def flag_reconciliation(req, reason):
	values = {
		"payment_status": "Paid",
		"requires_reconciliation": 1,
	}
	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	if not meta.has_field("requires_reconciliation"):
		values.pop("requires_reconciliation")
	if meta.has_field("reconciliation_note"):
		values["reconciliation_note"] = (reason or "")[:140]
	frappe.db.set_value(AMENITY_BOOKING_REQUEST, req.name, values, update_modified=True)
	audit_transition(req.name, "Payment reconciliation required. {0}".format(reason or ""))
	req.reload()
	notify_reconciliation(req, reason)
	return req
