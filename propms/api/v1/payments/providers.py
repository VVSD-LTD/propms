# -*- coding: utf-8 -*-
"""Payment providers are independent.

The app selects a provider, then one of that provider's methods.
Selcom keeps mobile money, card, QR, and hosted checkout.
I&M exposes TanQR only. Turning off one provider in its settings
does not change the other. Add a new provider by listing it in
list_providers() and branching resolve_provider().
"""

from __future__ import unicode_literals

import frappe

PROVIDER_SELCOM = "SELCOM"
PROVIDER_IMBANK = "IMBANK"

_IMBANK_METHOD_IDS = {"TANQR", "IMBANK", "I&M", "IANDM"}


def _selcom_enabled():
	try:
		from propms.api.v1.payments.selcom_client import get_selcom_settings

		settings = get_selcom_settings() or {}
		return bool(settings.get("enabled", 1))
	except Exception:
		return False


def _imbank_enabled():
	if not frappe.db.exists("DocType", "IM Payment Settings"):
		return False
	return bool(frappe.db.get_single_value("IM Payment Settings", "enabled"))


def selcom_methods(enabled):
	return [
		{
			"id": "MOBILE_MONEY",
			"title": "Mobile Money",
			"subtitle": "Instant USSD Push (M-Pesa, Tigo, Airtel, HaloPesa)",
			"icon": "phone_android",
			"enabled": enabled,
			"providers": [
				{"name": "Vodacom M-Pesa", "code": "MPESA", "prefix": ["074", "075", "076"]},
				{"name": "Mixx by Yas (Tigo)", "code": "TIGO", "prefix": ["071", "065", "067"]},
				{"name": "Airtel Money", "code": "AIRTEL", "prefix": ["068", "069", "078"]},
				{"name": "HaloPesa", "code": "HALOPESA", "prefix": ["062"]},
			],
		},
		{
			"id": "CARD",
			"title": "Credit / Debit Card",
			"subtitle": "Visa, Mastercard, UnionPay (3D-Secure)",
			"icon": "credit_card",
			"enabled": enabled,
			"providers": [
				{"name": "Visa", "code": "VISA"},
				{"name": "Mastercard", "code": "MASTERCARD"},
			],
		},
		{
			"id": "QR_CODE",
			"title": "QR Code (TanQR / Masterpass)",
			"subtitle": "Scan & Pay with any Tanzanian Banking App",
			"icon": "qr_code_scanner",
			"enabled": enabled,
			"providers": [
				{"name": "TanQR (National Standard)", "code": "TANQR"},
				{"name": "Masterpass QR", "code": "MASTERPASS"},
			],
		},
		{
			"id": "HOSTED",
			"title": "All Payment Options",
			"subtitle": "Selcom Secure Web Checkout",
			"icon": "language",
			"enabled": enabled,
		},
	]


def imbank_methods(enabled):
	return [
		{
			"id": "TANQR",
			"title": "TanQR",
			"subtitle": "Pay the control number with TanQR",
			"icon": "qr_code_scanner",
			"enabled": enabled,
		}
	]


def list_providers():
	"""Each provider reads only its own settings."""
	selcom_on = _selcom_enabled()
	imbank_on = _imbank_enabled()
	return [
		{
			"id": PROVIDER_SELCOM,
			"title": "Selcom",
			"enabled": selcom_on,
			"methods": selcom_methods(selcom_on),
		},
		{
			"id": PROVIDER_IMBANK,
			"title": "I&M Bank",
			"enabled": imbank_on,
			"methods": imbank_methods(imbank_on),
		},
	]


def resolve_provider(payment_provider=None, payment_method=None):
	"""SELCOM unless the request explicitly selects I&M."""
	provider = (payment_provider or "").strip().upper().replace("&", "")
	method = (payment_method or "").strip().upper()
	if provider in ("IMBANK", "IM"):
		return PROVIDER_IMBANK
	if provider == PROVIDER_SELCOM:
		return PROVIDER_SELCOM
	if method in _IMBANK_METHOD_IDS:
		return PROVIDER_IMBANK
	return PROVIDER_SELCOM


def provider_disabled_message(provider_id):
	if provider_id == PROVIDER_IMBANK and not _imbank_enabled():
		return "I&M payments are turned off in IM Payment Settings."
	if provider_id == PROVIDER_SELCOM and not _selcom_enabled():
		return "Selcom payments are currently disabled."
	return ""
