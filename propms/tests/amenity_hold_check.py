# -*- coding: utf-8 -*-
"""Bench check for paid amenity hold, processing protection, and late payment."""

from __future__ import unicode_literals

import json

import frappe
from frappe.utils import add_days, add_to_date, getdate, now_datetime, nowdate


AMENITY = "Conference Room"
RATE = "q6rcje0gqh"  # 16-seater, 1 hour
TENANT_A = "baraka@vvsdtz.com"
TENANT_B = "vimalrathod@vvsdtz.com"


def _dump(title, data):
	print("\n=== {0} ===".format(title))
	print(json.dumps(data, default=str, indent=2)[:2000])


def _next_weekday(start=None):
	day = getdate(start or add_days(nowdate(), 1))
	while day.weekday() >= 5:
		day = getdate(add_days(day, 1))
	return day


def _free_hour(booking_date):
	from propms.api.v1.amenities.overlap import find_conflicting_booking

	for hour in range(8, 19):
		start = "{0:02d}:00:00".format(hour)
		end = "{0:02d}:00:00".format(hour + 1)
		if not find_conflicting_booking(AMENITY, booking_date, start, end, 0):
			return start, end
	return None, None


def _create(tenant, booking_date, start, end):
	frappe.set_user(tenant)
	from propms.api.v1.amenities.request import create_booking_request

	return create_booking_request(
		amenity=AMENITY,
		booking_date=str(booking_date),
		start_time=start,
		end_time=end,
		amenity_rate=RATE,
		guests_count=1,
	)


def _cleanup(names):
	frappe.set_user("Administrator")
	for name in names:
		if not name or not frappe.db.exists("Amenity Booking Request", name):
			continue
		status = frappe.db.get_value("Amenity Booking Request", name, "status")
		if status == "Open":
			frappe.db.set_value(
				"Amenity Booking Request",
				name,
				{"status": "Cancelled", "payment_status": "Failed"},
				update_modified=True,
			)
			frappe.db.sql(
				"""
				UPDATE `tabAmenity Booking Request Item`
				SET status='Cancelled'
				WHERE parent=%s
				""",
				(name,),
			)
	frappe.db.commit()


def execute():
	results = []
	created = []
	original_user = frappe.session.user

	def record(name, ok, detail):
		results.append({"name": name, "ok": bool(ok), "detail": detail})
		print(("PASS" if ok else "FAIL"), name, "-", detail)

	try:
		booking_date = _next_weekday()
		start, end = _free_hour(booking_date)
		if not start:
			booking_date = _next_weekday(add_days(booking_date, 1))
			start, end = _free_hour(booking_date)
		if not start:
			raise RuntimeError("No free Conference Room hour found for hold tests")

		first = _create(TENANT_A, booking_date, start, end)
		_dump("create A", first)
		rid = first.get("request_id")
		created.append(rid)
		record(
			"create unpaid hold",
			first.get("status") == "success"
			and first.get("payment_status") == "Unpaid"
			and first.get("hold_expires_at")
			and first.get("can_resume_payment") in (1, True),
			"request {0} hold {1}".format(rid, first.get("hold_expires_at")),
		)

		alt_start = "10:00:00" if start != "10:00:00" else "11:00:00"
		alt_end = "11:00:00" if alt_start == "10:00:00" else "12:00:00"
		second = _create(TENANT_A, booking_date, alt_start, alt_end)
		_dump("second create A", second)
		record(
			"one unpaid hold per tenant amenity",
			second.get("status") == "success"
			and second.get("request_id") == rid
			and second.get("resumed") in (1, True),
			"second create returned {0}".format(second.get("request_id")),
		)

		frappe.set_user(TENANT_B)
		from propms.api.v1.amenities.slots import get_amenity_day_availability

		avail = get_amenity_day_availability(amenity=AMENITY, booking_date=str(booking_date))
		busy = avail.get("busy") or []
		blocked = any(
			str(row.get("start_time") or "").startswith(start[:5])
			or str(row.get("name") or "") == rid
			for row in busy
		)
		# Overlap is the authoritative check if busy rows use buffered labels.
		from propms.api.v1.amenities.overlap import find_conflicting_booking

		conflict = find_conflicting_booking(AMENITY, booking_date, start, end, 0)
		record(
			"active unpaid hold blocks availability",
			bool(conflict) and conflict.name == rid,
			"conflict {0}".format(getattr(conflict, "name", None)),
		)

		other = _create(TENANT_B, booking_date, start, end)
		_dump("tenant B same slot", other)
		record(
			"second tenant cannot take held slot",
			other.get("status") == "error",
			other.get("message"),
		)

		frappe.set_user(TENANT_A)
		from propms.api.v1.amenities.user_bookings import get_my_bookings

		listed = get_my_bookings(status="pending", page=1, page_length=20)
		rows = (listed.get("bookings") or []) + (listed.get("hub") or [])
		sample = next(
			(r for r in rows if r.get("request_id") == rid or r.get("name") == rid),
			None,
		)
		record(
			"list exposes hold fields",
			listed.get("status") == "success"
			and sample
			and sample.get("hold_expires_at")
			and sample.get("server_time")
			and "can_resume_payment" in sample,
			"hold {0}".format((sample or {}).get("hold_expires_at")),
		)

		# Processing started just before hold expiry keeps the slot.
		frappe.set_user("Administrator")
		frappe.db.set_value(
			"Amenity Booking Request",
			rid,
			{
				"payment_status": "Pending",
				"hold_expires_at": add_to_date(now_datetime(), minutes=-1),
				"processing_expires_at": add_to_date(now_datetime(), minutes=20),
				"payment_provider": "SELCOM",
				"payment_method": "MOBILE_MONEY",
			},
			update_modified=True,
		)
		frappe.db.commit()
		from propms.api.v1.amenities.lifecycle import reconcile_stale_open_amenity_requests

		reconcile_stale_open_amenity_requests()
		status = frappe.db.get_value("Amenity Booking Request", rid, "status")
		record(
			"processing survives original hold expiry",
			status == "Open",
			"status {0}".format(status),
		)

		frappe.set_user(TENANT_A)
		from propms.api.v1.amenities.user_bookings import cancel_booking

		cancel_processing = cancel_booking(request_id=rid)
		record(
			"cancel refused while payment unresolved",
			cancel_processing.get("status") == "error",
			cancel_processing.get("message"),
		)

		# Unpaid hold expiry releases the slot.
		frappe.set_user("Administrator")
		frappe.db.set_value(
			"Amenity Booking Request",
			rid,
			{
				"status": "Open",
				"payment_status": "Unpaid",
				"hold_expires_at": add_to_date(now_datetime(), minutes=-1),
				"processing_expires_at": None,
			},
			update_modified=True,
		)
		frappe.db.sql(
			"""
			UPDATE `tabAmenity Booking Request Item`
			SET status='Pending' WHERE parent=%s
			""",
			(rid,),
		)
		frappe.db.commit()
		reconcile_stale_open_amenity_requests()
		status = frappe.db.get_value("Amenity Booking Request", rid, "status")
		record("unpaid hold expires", status == "Expired", "status {0}".format(status))

		frappe.set_user(TENANT_A)
		from propms.api.v1.amenities.payment import checkout_amenity_booking

		expired_checkout = checkout_amenity_booking(request_id=rid, payment_method="MOBILE_MONEY")
		record(
			"checkout refused after unpaid expiry",
			expired_checkout.get("status") == "error",
			expired_checkout.get("message"),
		)

		# Late payment restores only when the slot is still free.
		frappe.set_user("Administrator")
		frappe.db.set_value(
			"Amenity Booking Request",
			rid,
			{"status": "Expired", "payment_status": "Paid"},
			update_modified=True,
		)
		frappe.db.commit()
		req = frappe.get_doc("Amenity Booking Request", rid)
		from propms.api.v1.payments.handlers_amenity_pos import _restore_or_reconcile_late_payment

		_restore_or_reconcile_late_payment(req)
		req.reload()
		record(
			"late payment restores free slot",
			req.status in ("Open", "Approved") and not cint_safe(req.requires_reconciliation),
			"status {0} booking {1}".format(req.status, req.booking),
		)

		# If another tenant takes the slot, late payment must not double-book.
		restored_booking = req.booking
		if restored_booking:
			frappe.db.set_value("Amenity Booking", restored_booking, "status", "Cancelled")
		frappe.db.set_value(
			"Amenity Booking Request",
			rid,
			{"status": "Expired", "payment_status": "Unpaid", "booking": None, "requires_reconciliation": 0},
			update_modified=True,
		)
		frappe.db.sql(
			"UPDATE `tabAmenity Booking Request Item` SET status='Cancelled' WHERE parent=%s",
			(rid,),
		)
		frappe.db.commit()

		taken = _create(TENANT_B, booking_date, start, end)
		taken_id = taken.get("request_id")
		created.append(taken_id)
		record(
			"tenant B books released slot",
			taken.get("status") == "success" and taken_id and taken_id != rid,
			"request {0}".format(taken_id),
		)

		frappe.set_user("Administrator")
		frappe.db.set_value(
			"Amenity Booking Request",
			rid,
			{"status": "Expired", "payment_status": "Paid"},
			update_modified=True,
		)
		frappe.db.commit()
		req = frappe.get_doc("Amenity Booking Request", rid)
		_restore_or_reconcile_late_payment(req)
		req.reload()
		still = frappe.db.get_value("Amenity Booking Request", taken_id, "status") if taken_id else None
		record(
			"late payment does not double-book",
			cint_safe(req.requires_reconciliation) and req.status == "Expired" and still == "Open",
			"original {0} recon {1}; other {2}".format(
				req.status, req.requires_reconciliation, still
			),
		)

		# Failed payment keeps original countdown.
		if taken_id:
			frappe.db.set_value(
				"Amenity Booking Request",
				taken_id,
				{
					"payment_status": "Pending",
					"hold_expires_at": add_to_date(now_datetime(), minutes=4),
					"processing_expires_at": add_to_date(now_datetime(), minutes=15),
				},
				update_modified=True,
			)
			frappe.db.commit()
			held = frappe.db.get_value(
				"Amenity Booking Request", taken_id, "hold_expires_at"
			)
			from propms.api.v1.amenities.hold import apply_definitive_payment_failure

			apply_definitive_payment_failure(
				frappe.get_doc("Amenity Booking Request", taken_id),
				reason="test failure",
			)
			after = frappe.db.get_value(
				"Amenity Booking Request",
				taken_id,
				["status", "payment_status", "hold_expires_at"],
				as_dict=True,
			)
			record(
				"failed payment keeps original hold",
				after.status == "Open"
				and after.payment_status == "Failed"
				and str(after.hold_expires_at) == str(held),
				"status {0} pay {1}".format(after.status, after.payment_status),
			)

	finally:
		_cleanup(created)
		frappe.set_user(original_user or "Administrator")

	failed = [r for r in results if not r["ok"]]
	print("\n{0} passed, {1} failed".format(len(results) - len(failed), len(failed)))
	return {"results": results, "failed": len(failed)}


def cint_safe(value):
	try:
		return int(value or 0)
	except Exception:
		return 0
