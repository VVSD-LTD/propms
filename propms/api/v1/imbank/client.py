# -*- coding: utf-8 -*-
"""I&M Bank Collection API client.

Checkout uses sender and customerName from IM Payment Settings (the collector).
The tenant is stored on IM Payment Transaction, not sent as customerName.
Signature HMAC/RSA is intentionally not invented — the bank document does not
specify the signed string or algorithm.
"""

from __future__ import unicode_literals

import json
import re
import uuid

import frappe
import requests
from frappe import _
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

_CLOCK_CACHE_KEY = "imbank_collection_clock_offset_seconds"


def get_settings():
	if not frappe.db.exists("DocType", "IM Payment Settings"):
		frappe.throw(_("IM Payment Settings is not installed."))
	return frappe.get_single("IM Payment Settings")


def _password(settings, fieldname):
	try:
		return (settings.get_password(fieldname) or "").strip()
	except Exception:
		return (settings.get(fieldname) or "").strip()


def callback_url():
	return frappe.utils.get_url(
		"/api/method/propms.api.v1.imbank.webhook.imbank_collection_callback"
	)


def _require_enabled(settings):
	if not cint(settings.enabled):
		frappe.throw(_("I&M payments are not enabled. Turn on IM Payment Settings after credentials arrive."))


def _require_token(settings):
	_require_enabled(settings)
	missing = []
	if not (settings.client_id or "").strip():
		missing.append("Client ID")
	if not _password(settings, "client_secret"):
		missing.append("Client Secret")
	if not (settings.token_url or "").strip():
		missing.append("Token URL")
	if missing:
		frappe.throw(_("I&M token credentials are incomplete: {0}").format(", ".join(missing)))


def _require_collection(settings):
	_require_token(settings)
	missing = []
	if not (settings.sender_code or "").strip():
		missing.append("Sender Short Code")
	if not (settings.collection_url or "").strip():
		missing.append("Collection URL")
	if missing:
		frappe.throw(_("I&M collection settings are incomplete: {0}").format(", ".join(missing)))


def get_access_token(settings=None):
	"""Exchange client_id / client_secret for an access token. Does not log secrets."""
	settings = settings or get_settings()
	_require_token(settings)
	headers = {
		"client_id": (settings.client_id or "").strip(),
		"client_secret": _password(settings, "client_secret"),
		"grant_type": "client_credentials",
		"scope": "READ,WRITE",
		"Content-Type": "application/x-www-form-urlencoded",
	}
	try:
		response = requests.post(
			(settings.token_url or "").strip(),
			headers=headers,
			data="",
			timeout=30,
		)
	except requests.RequestException:
		frappe.throw(_("Could not reach the I&M token URL."))
	try:
		payload = response.json()
	except Exception:
		payload = {"raw": (response.text or "")[:500]}
	if response.status_code >= 400 or not payload.get("access_token"):
		frappe.throw(
			_("I&M token request failed ({0}).").format(response.status_code)
		)
	return payload


def _signature_header(settings):
	mode = (settings.signature_mode or "NONE").strip().upper()
	if mode == "NONE":
		return "NONE", ""
	frappe.throw(
		_(
			"Signature mode {0} is selected, but I&M has not sent the signing steps. "
			"Use NONE for the first sandbox test, or wait for their HMAC/RSA example."
		).format(mode)
	)


def _collection_timestamp():
	"""I&M rejects a timestamp more than 60 seconds from its own clock."""
	moment = now_datetime()
	offset = frappe.cache().get_value(_CLOCK_CACHE_KEY)
	if offset not in (None, ""):
		moment = add_to_date(moment, seconds=cint(offset), as_datetime=True)
	return moment.strftime("%Y-%m-%d %H:%M:%S")


def _remember_bank_clock(message):
	match = re.search(r"Current time: (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", message or "")
	if not match:
		return None
	bank_time = get_datetime(match.group(1))
	offset = int((bank_time - now_datetime()).total_seconds())
	frappe.cache().set_value(_CLOCK_CACHE_KEY, offset, expires_in_sec=3600)
	return bank_time.strftime("%Y-%m-%d %H:%M:%S")


def _timestamp_rejected(payload):
	code, body = _response_code(payload)
	message = body.get("responseMessage") or ""
	return code == "001" and "timestamp" in message.lower(), message


def build_envelope(settings, message_type, body, include_callback=False):
	mode_header, signature = _signature_header(settings)
	header = {
		"sender": (settings.sender_code or "").strip(),
		"receiver": "I&M BANK",
		"channel": (settings.channel or "API").strip() or "API",
		"messageType": message_type,
		"timestamp": _collection_timestamp(),
		"messageId": str(uuid.uuid4()),
		"callbackUrl": callback_url() if include_callback else "",
	}
	return {"header": header, "body": body, "signature": signature}, mode_header


def _post_collection_once(settings, envelope, signature_header, token_value):
	header_name = (settings.authorization_header or "Authorization").strip() or "Authorization"
	scheme = (settings.authorization_scheme or "").strip()
	headers = {
		header_name: "{0} {1}".format(scheme, token_value).strip() if scheme else token_value,
		"Content-Type": "application/json",
		"Accept": "application/json",
		"Signature": signature_header,
	}
	try:
		response = requests.post(
			(settings.collection_url or "").strip(),
			headers=headers,
			data=json.dumps(envelope),
			timeout=45,
		)
	except requests.RequestException:
		frappe.throw(_("Could not reach the I&M collection URL."))
	try:
		return response.json()
	except Exception:
		return {"raw": (response.text or "")[:2000], "http_status": response.status_code}


def post_collection(settings, envelope, signature_header):
	token = get_access_token(settings)
	token_value = token.get("access_token") or ""
	payload = _post_collection_once(settings, envelope, signature_header, token_value)
	rejected, message = _timestamp_rejected(payload)
	if rejected:
		corrected = _remember_bank_clock(message)
		header = envelope.get("header") if isinstance(envelope, dict) else None
		if corrected and isinstance(header, dict):
			header["timestamp"] = corrected
			header["messageId"] = str(uuid.uuid4())
			payload = _post_collection_once(settings, envelope, signature_header, token_value)
	return payload


def _response_code(payload):
	body = (payload or {}).get("body") or {}
	return (body.get("responseCode") or "").strip(), body


def create_collection_bill(body):
	"""Create a control number. body is the CONTROL_NUMBER request body."""
	settings = get_settings()
	_require_collection(settings)
	envelope, signature_header = build_envelope(
		settings, "CONTROL_NUMBER", body, include_callback=True
	)
	payload = post_collection(settings, envelope, signature_header)
	code, response_body = _response_code(payload)
	if code != "000":
		message = response_body.get("responseMessage") or _("I&M rejected the bill ({0}).").format(
			code or "no code"
		)
		frappe.throw(message)
	return response_body


def inquire_control(control_number):
	"""Look up one control number. Returns the response body. Does not save a bill."""
	settings = get_settings()
	_require_collection(settings)
	envelope, signature_header = build_envelope(
		settings,
		"CONTROL_NUMBER_INQUIRY",
		{"controlNumber": (control_number or "").strip()},
		include_callback=False,
	)
	payload = post_collection(settings, envelope, signature_header)
	code, response_body = _response_code(payload)
	response_body = dict(response_body or {})
	response_body["_payload"] = payload
	if code != "000":
		response_body["responseCode"] = code
	return response_body
