# -*- coding: utf-8 -*-
"""Amenity booking lifecycle helpers.

Confirmed bookings whose end datetime has passed become Completed.
Open requests whose start has passed expire, except a paid reservation whose
payment is still processing.
Unpaid holds expire at hold_expires_at. Processing payments keep the slot until
the provider result is known or the bounded reconciliation window ends.
"""

from __future__ import unicode_literals

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from propms.api.v1.amenities.doctypes import AMENITY_BOOKING, AMENITY_BOOKING_REQUEST

# Unpaid payment statuses that still block the slot before checkout starts.
_UNPAID_HOLD_STATUSES = ("Unpaid", "Failed")


def reconcile_completed_amenity_bookings(limit=500):
	"""Mark past Confirmed bookings as Completed."""
	now = now_datetime()
	rows = frappe.get_all(
		AMENITY_BOOKING,
		filters={"status": "Confirmed"},
		fields=["name", "booking_date", "end_time"],
		limit_page_length=limit,
		ignore_permissions=True,
	)
	updated = 0
	for row in rows:
		if not row.booking_date or not row.end_time:
			continue
		try:
			end_dt = get_datetime(f"{row.booking_date} {row.end_time}")
		except Exception:
			continue
		if end_dt >= now:
			continue
		frappe.db.set_value(
			AMENITY_BOOKING,
			row.name,
			"status",
			"Completed",
			update_modified=True,
		)
		series = frappe.db.get_value(AMENITY_BOOKING, row.name, "series")
		if series:
			from propms.api.v1.amenities.series_items import sync_series_booking_row

			sync_series_booking_row(row.name)
		updated += 1

	if updated:
		frappe.db.commit()
	return {"updated": updated}


def reconcile_stale_pending_amenity_bookings(limit=500):
	"""Cancel Pending bookings whose start datetime has passed."""
	now = now_datetime()
	rows = frappe.get_all(
		AMENITY_BOOKING,
		filters={"status": "Pending"},
		fields=["name", "booking_date", "start_time"],
		limit_page_length=limit,
		ignore_permissions=True,
	)
	updated = 0
	for row in rows:
		if not row.booking_date or not row.start_time:
			continue
		try:
			start_dt = get_datetime(f"{row.booking_date} {row.start_time}")
		except Exception:
			continue
		if start_dt >= now:
			continue
		frappe.db.set_value(
			AMENITY_BOOKING,
			row.name,
			{
				"status": "Cancelled",
				"cancellation_reason": "Auto-cancelled: pending approval past start time",
			},
			update_modified=True,
		)
		updated += 1

	if updated:
		frappe.db.commit()
	return {"updated": updated}


def expire_open_request(req_name, reason=None):
	"""Expire an Open request and release its occurrence rows."""
	if not req_name or not frappe.db.exists(AMENITY_BOOKING_REQUEST, req_name):
		return
	status = frappe.db.get_value(AMENITY_BOOKING_REQUEST, req_name, "status")
	if status != "Open":
		return
	frappe.db.set_value(
		AMENITY_BOOKING_REQUEST,
		req_name,
		"status",
		"Expired",
		update_modified=True,
	)
	if frappe.db.exists("DocType", "Amenity Booking Request Item"):
		frappe.db.sql(
			"""
			UPDATE `tabAmenity Booking Request Item`
			SET status = 'Cancelled'
			WHERE parent = %s AND parenttype = %s
			  AND IFNULL(status, 'Pending') = 'Pending'
			""",
			(req_name, AMENITY_BOOKING_REQUEST),
		)
	try:
		from propms.api.v1.amenities.hold import audit_transition

		audit_transition(req_name, "Reservation expired. {0}".format(reason or "").strip())
	except Exception:
		pass


def _expire_open_request(req_name, has_items, item_doctype):
	expire_open_request(req_name)


def _earliest_start(row, has_items, item_doctype):
	earliest = None
	if has_items:
		items = frappe.get_all(
			item_doctype,
			filters={
				"parent": row.name,
				"parenttype": AMENITY_BOOKING_REQUEST,
				"status": ["in", ["Pending", ""]],
			},
			fields=["booking_date", "start_time"],
			order_by="booking_date asc, start_time asc",
			limit_page_length=1,
			ignore_permissions=True,
		)
		if items:
			earliest = items[0]
	if not earliest:
		if not row.booking_date or not row.start_time:
			return None
		earliest = row
	try:
		return get_datetime(f"{earliest.booking_date} {earliest.start_time}")
	except Exception:
		return None


def reconcile_stale_open_amenity_requests(limit=500):
	"""Expire Open Requests that should no longer hold a slot.

	1. Unpaid/Failed paid holds expire at hold_expires_at.
	2. Pending (processing) holds are not released by the original countdown.
	3. Earliest occurrence start expires requests that are not still processing.
	"""
	from propms.api.v1.amenities.hold import (
		computed_hold_expires_at,
		ensure_hold_expires_at,
		processing_protects_slot,
	)

	now = now_datetime()
	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	fields = ["name", "booking_date", "start_time", "amenity", "creation"]
	if meta.has_field("require_payment"):
		fields += ["require_payment", "payment_status"]
	for extra in ("hold_expires_at", "processing_expires_at", "status"):
		if extra not in fields and (extra == "status" or meta.has_field(extra)):
			fields.append(extra)

	rows = frappe.get_all(
		AMENITY_BOOKING_REQUEST,
		filters={"status": "Open"},
		fields=fields,
		limit_page_length=limit,
		ignore_permissions=True,
	)
	updated = 0
	item_doctype = "Amenity Booking Request Item"
	has_items = frappe.db.exists("DocType", item_doctype)

	for row in rows:
		if cint(row.get("require_payment")):
			ensure_hold_expires_at(row)

		# Processing payment keeps the slot through the bounded window.
		if cint(row.get("require_payment")) and (row.get("payment_status") or "") == "Pending":
			if processing_protects_slot(row, now=now):
				continue

		expire = False

		if (
			cint(row.get("require_payment"))
			and (row.get("payment_status") or "") in _UNPAID_HOLD_STATUSES
		):
			deadline = computed_hold_expires_at(row)
			if deadline and deadline <= now:
				expire = True

		# Processing whose reconciliation window has ended is released below
		# by the payment reconciler after a provider check. If that check has
		# not run, still release once protection has ended.
		if (
			not expire
			and cint(row.get("require_payment"))
			and (row.get("payment_status") or "") == "Pending"
			and not processing_protects_slot(row, now=now)
		):
			expire = True

		if not expire:
			start_dt = _earliest_start(row, has_items, item_doctype)
			if start_dt and start_dt < now:
				if cint(row.get("require_payment")) and (
					row.get("payment_status") or ""
				) == "Pending" and processing_protects_slot(row, now=now):
					continue
				expire = True

		if not expire:
			continue

		expire_open_request(row.name, reason="Hold or start time passed")
		updated += 1

	if updated:
		frappe.db.commit()
	return {"updated": updated}


def reconcile_processing_amenity_payments(limit=100):
	"""Reconcile in-flight amenity payments with Selcom or I&M.

	A provider timeout leaves the reservation protected until the bounded window
	ends. A definitive failure retries only while the original hold is valid.
	"""
	from propms.api.v1.amenities.hold import (
		apply_definitive_payment_failure,
		hold_is_valid,
		latest_open_transaction,
		latest_transaction,
		processing_protects_slot,
		sync_transaction_with_provider,
	)

	if not frappe.db.exists("DocType", AMENITY_BOOKING_REQUEST):
		return {"checked": 0, "settled": 0, "released": 0}

	meta = frappe.get_meta(AMENITY_BOOKING_REQUEST)
	fields = ["name", "amenity", "payment_status", "status", "creation", "require_payment"]
	for extra in ("hold_expires_at", "processing_expires_at", "selcom_order_id"):
		if meta.has_field(extra):
			fields.append(extra)

	rows = frappe.get_all(
		AMENITY_BOOKING_REQUEST,
		filters={
			"status": ["in", ["Open", "Expired", "Cancelled"]],
			"require_payment": 1,
			"payment_status": ["in", ["Pending", "Unpaid", "Failed"]],
		},
		fields=fields,
		limit_page_length=limit,
		order_by="modified desc",
		ignore_permissions=True,
	)
	checked = 0
	settled = 0
	released = 0
	now = now_datetime()

	for row in rows:
		txn_row = latest_open_transaction(row.name) or latest_transaction(row.name)
		if not txn_row and (row.payment_status or "") != "Pending":
			continue
		if (row.status or "") != "Open" and not txn_row:
			continue
		checked += 1
		if txn_row:
			synced = sync_transaction_with_provider(txn_row)
			if synced and getattr(synced, "status", None) == "Success":
				settled += 1
				continue
			if synced:
				txn_row = {
					"name": synced.name,
					"doctype": synced.doctype,
					"status": synced.status,
					"order_id": synced.order_id,
				}

		req = frappe.get_doc(AMENITY_BOOKING_REQUEST, row.name)
		if (req.payment_status or "") == "Paid":
			settled += 1
			continue
		if (req.status or "") != "Open":
			continue

		txn_status = (txn_row or {}).get("status") or ""
		definitive_fail = txn_status in ("Failed", "Cancelled", "Expired")
		# I&M local cancel can still be paid at the bank.
		if txn_row and txn_row.get("doctype") == "IM Payment Transaction" and txn_status == "Cancelled":
			from propms.api.v1.amenities.hold import imbank_still_payable

			if imbank_still_payable(txn_row):
				definitive_fail = False

		if definitive_fail:
			apply_definitive_payment_failure(
				req, reason="Provider reported {0}".format(txn_status)
			)
			if frappe.db.get_value(AMENITY_BOOKING_REQUEST, req.name, "status") == "Expired":
				released += 1
			continue

		if (req.payment_status or "") == "Pending" and not processing_protects_slot(req, now=now):
			# Unresolved after the bounded window: release the slot, keep the payment record.
			expire_open_request(
				req.name,
				reason="Payment still unresolved after the reconciliation window",
			)
			released += 1
			continue

		if (req.payment_status or "") in ("Unpaid", "Failed") and not hold_is_valid(req, now=now):
			expire_open_request(req.name, reason="Unpaid hold expired")
			released += 1

	if released:
		frappe.db.commit()
	return {"checked": checked, "settled": settled, "released": released}


def reconcile_amenity_payment_holds():
	"""Frequent scheduler entry: expire holds and reconcile processing payments."""
	payments = reconcile_processing_amenity_payments()
	expired = reconcile_stale_open_amenity_requests()
	return {"payments": payments, "requests_expired": expired}


def complete_past_confirmed_bookings():
	"""Scheduler entrypoint (hourly)."""
	done = reconcile_completed_amenity_bookings()
	pending = reconcile_stale_pending_amenity_bookings()
	holds = reconcile_amenity_payment_holds()
	return {
		"completed": done,
		"pending_cancelled": pending,
		"holds": holds,
	}
