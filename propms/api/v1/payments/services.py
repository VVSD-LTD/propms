import base64
import json
import re
import frappe
from frappe import _
from frappe.utils import flt, now, today
from propms.custom.lease import get_tenant_context_for_user
from propms.api.v1.payments.selcom_client import SelcomClient, get_selcom_settings


def _find_payment_txn(order_id):
    """I&M records live on IM Payment Transaction. Selcom records stay on their own log."""
    order_id = (order_id or "").strip()
    if not order_id:
        return None
    if frappe.db.exists("DocType", "IM Payment Transaction"):
        if frappe.db.exists("IM Payment Transaction", order_id):
            return frappe.get_doc("IM Payment Transaction", order_id)
        im_name = frappe.db.get_value("IM Payment Transaction", {"order_id": order_id}, "name")
        if im_name:
            return frappe.get_doc("IM Payment Transaction", im_name)
    if frappe.db.exists("Selcom Payment Transaction Log", order_id):
        return frappe.get_doc("Selcom Payment Transaction Log", order_id)
    selcom_name = frappe.db.get_value("Selcom Payment Transaction Log", {"order_id": order_id}, "name")
    if selcom_name:
        return frappe.get_doc("Selcom Payment Transaction Log", selcom_name)
    return None


def _normalize_phone_number(phone):
    """Normalize phone number to 255XXXXXXXXX format."""
    if not phone:
        return ""
    # Remove whitespace, dashes, plus signs
    cleaned = re.sub(r"[^\d]", "", str(phone).strip())
    if cleaned.startswith("0") and len(cleaned) == 10:
        cleaned = "255" + cleaned[1:]
    elif cleaned.startswith("255") and len(cleaned) == 12:
        pass
    elif len(cleaned) == 9:
        cleaned = "255" + cleaned
    return cleaned


def _check_invoice_access(invoice_name):
    """Ensure current session user is authorized to pay for the invoice."""
    if not invoice_name or not frappe.db.exists("Sales Invoice", invoice_name):
        frappe.throw(_("Sales Invoice {0} not found.").format(invoice_name))

    inv = frappe.get_doc("Sales Invoice", invoice_name)
    if inv.docstatus != 1:
        frappe.throw(_("Invoice {0} is not submitted.").format(invoice_name))

    roles = frappe.get_roles(frappe.session.user)
    if "System Manager" in roles or "Mobile Maintenance Manager" in roles or "Accounts Manager" in roles:
        return inv

    # Tenant verification
    ctx = get_tenant_context_for_user()
    tenant_customer = ctx.get("customer") if ctx else None
    if tenant_customer and inv.customer == tenant_customer:
        return inv

    # Check if user email matches customer portal user or contact
    if inv.contact_email == frappe.session.user:
        return inv

    portal_user_customer = frappe.db.get_value("Portal User", {"user": frappe.session.user}, "parent")
    if portal_user_customer and portal_user_customer == inv.customer:
        return inv

    frappe.throw(_("You are not permitted to access this invoice."), frappe.PermissionError)


@frappe.whitelist(methods=["POST"])
def initiate_payment(
    invoice_name=None, amount=None, payment_method="MOBILE_MONEY", phone_number=None, payment_provider=None
):
    """Initiate a Selcom payment for a Sales Invoice.

    Args:
        invoice_name: Name of the Sales Invoice (e.g. ACC-SINV-2026-00001)
        amount: Optional custom amount to pay (defaults to outstanding balance)
        payment_method: "MOBILE_MONEY", "CARD", "QR_CODE", or "HOSTED"
        phone_number: Required if payment_method is MOBILE_MONEY (e.g. 0714000111 or 255714000111)
    """
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required"), frappe.AuthenticationError)

    req = getattr(frappe, "form_dict", None) or {}
    invoice_name = (invoice_name or req.get("invoice_name") or req.get("invoice_id") or req.get("sales_invoice") or "").strip()
    amount_val = amount if amount is not None else req.get("amount")
    payment_method = (payment_method or req.get("payment_method") or req.get("channel") or "MOBILE_MONEY").upper()
    payment_provider = payment_provider or req.get("payment_provider")
    phone_number = (phone_number or req.get("phone_number") or req.get("phone") or req.get("msisdn") or "").strip()

    if not invoice_name:
        return {"status": "error", "message": "invoice_name is required"}

    inv = _check_invoice_access(invoice_name)
    from propms.api.v1.payments.invoice_amount import (
        invoice_due_breakdown,
        money,
        payment_limits,
        resolve_invoice_pay_amount,
        split_payment_toward_principal_and_penalty,
    )
    from frappe.utils import cint

    due = invoice_due_breakdown(inv.name)
    if cint(due.get("outstanding_withholding")) and money(due.get("principal_outstanding")) > 0:
        return {
            "status": "error",
            "message": _(
                "This balance is marked as withholding (W/H). "
                "It cannot be paid in the app — contact management."
            ),
            "mobile_status": "withholding",
            "allow_payment": 0,
        }

    from propms.api.v1.payments.providers import PROVIDER_IMBANK, resolve_provider

    if resolve_provider(payment_provider, payment_method) == PROVIDER_IMBANK:
        from propms.api.v1.imbank.checkout import resume_open_imbank_payment

        resumed = resume_open_imbank_payment(
            reference_doctype="Sales Invoice",
            reference_name=inv.name,
            sales_invoice=inv.name,
        )
        if resumed:
            from propms.api.v1.payments.invoice_amount import _cancel_pending_selcom

            _cancel_pending_selcom(inv.name)
            frappe.db.commit()
            return resumed

    from propms.api.v1.payments.invoice_amount import replace_pending_invoice_checkouts

    replace_pending_invoice_checkouts(inv.name)

    outstanding = due["total_amount_due"]
    pay_amount, amount_err = resolve_invoice_pay_amount(
        amount_val, outstanding, invoice_name=inv.name
    )
    if amount_err:
        return {"status": "error", "message": str(amount_err)}
    pay_split = split_payment_toward_principal_and_penalty(pay_amount, inv.name)

    from propms.api.v1.imbank.checkout import start_imbank_checkout
    from propms.api.v1.payments.providers import PROVIDER_IMBANK, provider_disabled_message, resolve_provider
    from propms.api.v1.payments.workflows import WORKFLOW_SALES_INVOICE_PAYMENT

    if resolve_provider(payment_provider, payment_method) == PROVIDER_IMBANK:
        disabled = provider_disabled_message(PROVIDER_IMBANK)
        if disabled:
            return {"status": "error", "message": disabled}
        method = (payment_method or "").strip().upper()
        if method in ("", "MOBILE_MONEY"):
            method = "TANQR"
        if method not in ("TANQR", "IMBANK", "I&M", "IANDM"):
            return {"status": "error", "message": "I&M supports TanQR only."}
        return start_imbank_checkout(
            reference_doctype="Sales Invoice",
            reference_name=inv.name,
            customer=inv.customer,
            amount=pay_amount,
            currency=inv.currency or "TZS",
            payment_workflow=WORKFLOW_SALES_INVOICE_PAYMENT,
            payment_method=payment_method,
            phone_number=phone_number,
            buyer_remarks="Invoice {0}".format(inv.name),
            merchant_remarks="Viva Towers Invoice",
            sales_invoice=inv.name,
            extra_raw_request={
                "invoice": inv.name,
                "principal_outstanding": due["principal_outstanding"],
                "penalty_amount_due": due["penalty_amount_due"],
                "total_amount_due": due["total_amount_due"],
                "to_principal": pay_split["to_principal"],
                "to_penalty": pay_split["to_penalty"],
                "is_partial": 1 if money(pay_amount) < outstanding else 0,
            },
        )

    # Normalize phone
    clean_phone = _normalize_phone_number(phone_number)
    if not clean_phone and inv.contact_mobile:
        clean_phone = _normalize_phone_number(inv.contact_mobile)
    if not clean_phone:
        user_phone = frappe.db.get_value("User", frappe.session.user, "mobile_no") or frappe.db.get_value("User", frappe.session.user, "phone")
        clean_phone = _normalize_phone_number(user_phone)

    if payment_method == "MOBILE_MONEY" and not clean_phone:
        return {"status": "error", "message": "A valid phone number is required for Mobile Money payment."}

    # Initialize Client & Settings
    client = SelcomClient()
    if not client.enabled:
        return {"status": "error", "message": "Selcom payments are currently disabled."}
    if not client.vendor_id or not client.api_key or not client.api_secret:
        return {"status": "error", "message": "Selcom gateway credentials are not configured in Selcom Settings."}

    # Generate unique order reference
    rand_suffix = frappe.generate_hash(length=6).upper()
    clean_inv_id = re.sub(r"[^A-Za-z0-9]", "", inv.name)
    order_id = f"ORD-{clean_inv_id[:12]}-{rand_suffix}"

    user_info = frappe.db.get_value("User", frappe.session.user, ["full_name", "email"], as_dict=True) or {}
    buyer_email = user_info.get("email") or frappe.session.user
    buyer_name = user_info.get("full_name") or inv.customer_name or "Viva Tenant"
    buyer_phone = clean_phone or "255700000000"

    # Create transaction audit record
    txn = frappe.get_doc({
        "doctype": "Selcom Payment Transaction Log",
        "order_id": order_id,
        "sales_invoice": inv.name,
        "customer": inv.customer,
        "amount": pay_amount,
        "currency": inv.currency or "TZS",
        "payment_channel": payment_method,
        "phone_number": clean_phone,
        "status": "Pending",
        "raw_request": json.dumps({
            "order_id": order_id,
            "invoice": inv.name,
            "amount": pay_amount,
            "method": payment_method,
            "phone": clean_phone,
            "principal_outstanding": due["principal_outstanding"],
            "penalty_amount_due": due["penalty_amount_due"],
            "total_amount_due": due["total_amount_due"],
            "to_principal": pay_split["to_principal"],
            "to_penalty": pay_split["to_penalty"],
            "available_to_pay_at_initiate": payment_limits(inv.name).get("available_to_pay"),
            "is_partial": 1 if money(pay_amount) < outstanding else 0,
        }),
    })
    txn.insert(ignore_permissions=True)
    frappe.db.commit()

    limits_after_reserve = payment_limits(inv.name)

    def _invoice_pay_success_extra():
        return {
            "is_partial": 1 if money(pay_amount) < outstanding else 0,
            "outstanding_before": due["principal_outstanding"],
            "penalty_before": due["penalty_amount_due"],
            "total_amount_due": due["total_amount_due"],
            "principal_amount": pay_split["to_principal"],
            "penalty_amount": pay_split["to_penalty"],
            "remaining_after_payment": money(max(0.0, outstanding - money(pay_amount))),
            "payment_limits": limits_after_reserve,
        }

    # 1. Step 1: Create Order with Selcom
    name_parts = (buyer_name or "Viva Tenant").strip().split(" ", 1)
    first_name = name_parts[0] if name_parts else "Viva"
    last_name = name_parts[1] if len(name_parts) > 1 else "Tenant"

    # Build base64 callback URLs for dynamic Selcom IPN notification
    site_url = (frappe.utils.get_url() or "https://dev15-viva2.vvsdtz.com").rstrip("/")
    webhook_raw = f"{site_url}/api/method/propms.api.v1.payments.selcom_ipn_webhook"
    webhook_b64 = base64.b64encode(webhook_raw.encode("utf-8")).decode("utf-8")
    redirect_b64 = base64.b64encode(f"{site_url}/payment-success".encode("utf-8")).decode("utf-8")
    cancel_b64 = base64.b64encode(f"{site_url}/payment-cancel".encode("utf-8")).decode("utf-8")

    # Fetch stored buyer_uuid if available
    buyer_uuid = frappe.defaults.get_user_default("selcom_gateway_buyer_uuid", buyer_email) or ""

    if payment_method in ("CARD", "HOSTED"):
        endpoint = "/v1/checkout/create-order"
        order_payload = {
            "vendor": client.vendor_id,
            "order_id": order_id,
            "buyer_email": buyer_email,
            "buyer_name": buyer_name,
            "buyer_userid": buyer_email,
            "buyer_phone": buyer_phone,
            "gateway_buyer_uuid": buyer_uuid,
            "amount": int(round(pay_amount)),
            "currency": inv.currency or "TZS",
            "no_of_items": 1,
            "payment_methods": "ALL",
            "webhook": webhook_b64,
            "redirect_url": redirect_b64,
            "cancel_url": cancel_b64,
            "buyer_remarks": f"Invoice {inv.name}",
            "merchant_remarks": "Viva Towers Rent/Utility",
            "billing.firstname": first_name,
            "billing.lastname": last_name,
            "billing.address_1": "Viva Towers",
            "billing.address_2": "",
            "billing.city": "Dar es Salaam",
            "billing.state_or_region": "Dar es Salaam",
            "billing.postcode_or_pobox": "10000",
            "billing.country": "TZ",
            "billing.phone": buyer_phone,
        }
    else:
        endpoint = "/v1/checkout/create-order-minimal"
        order_payload = {
            "vendor": client.vendor_id,
            "order_id": order_id,
            "buyer_email": buyer_email,
            "buyer_name": buyer_name,
            "buyer_phone": buyer_phone,
            "amount": int(round(pay_amount)),
            "currency": inv.currency or "TZS",
            "no_of_items": 1,
            "webhook": webhook_b64,
            "redirect_url": redirect_b64,
            "cancel_url": cancel_b64,
            "buyer_remarks": f"Invoice {inv.name}",
            "merchant_remarks": "Viva Towers Rent/Utility",
        }

    order_res = client.post(endpoint, order_payload)
    txn.raw_response = json.dumps(order_res)

    result_code = (order_res.get("resultcode") or order_res.get("result_code") or "").strip()
    result_status = (order_res.get("result") or order_res.get("status") or "").upper()

    if result_status not in ("SUCCESS", "COMPLETED", "200") and result_code not in ("000", "200"):
        error_msg = order_res.get("message") or order_res.get("error") or "Failed to initialize order with Selcom"
        txn.status = "Failed"
        txn.error_message = str(error_msg)
        txn.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "error", "message": error_msg, "order_id": order_id, "selcom_response": order_res}

    # Extract gateway url, qr string, and payment_token if available
    gateway_url = None
    raw_qr = None
    payment_token = None

    gateway_buyer_uuid = None
    data_field = order_res.get("data")
    if isinstance(data_field, list) and len(data_field) > 0:
        first_data = data_field[0]
        if isinstance(first_data, dict):
            gateway_url = first_data.get("payment_gateway_url") or first_data.get("gateway_url")
            raw_qr = first_data.get("qr")
            payment_token = first_data.get("payment_token")
            gateway_buyer_uuid = first_data.get("gateway_buyer_uuid")
    elif isinstance(data_field, dict):
        gateway_url = data_field.get("payment_gateway_url") or data_field.get("gateway_url")
        raw_qr = data_field.get("qr")
        payment_token = data_field.get("payment_token")
        gateway_buyer_uuid = data_field.get("gateway_buyer_uuid")

    if gateway_buyer_uuid and buyer_email:
        frappe.defaults.set_user_default("selcom_gateway_buyer_uuid", gateway_buyer_uuid, user=buyer_email)

    # If gateway_url is base64 encoded, decode it
    if gateway_url and not str(gateway_url).startswith("http"):
        try:
            decoded = base64.b64decode(gateway_url).decode("utf-8")
            if decoded.startswith("http"):
                gateway_url = decoded
        except Exception:
            pass

    txn.gateway_url = gateway_url or ""

    # 2. Step 2: Handle specific payment rail
    if payment_method == "MOBILE_MONEY":
        wallet_payload = {
            "order_id": order_id,
            "transid": f"TXN-{order_id}",
            "msisdn": clean_phone,
        }
        wallet_res = client.post("/v1/checkout/wallet-payment", wallet_payload)
        txn.raw_response = json.dumps({"order_minimal": order_res, "wallet_payment": wallet_res})
        
        wallet_result = (wallet_res.get("result") or "").upper()
        wallet_code = (wallet_res.get("resultcode") or "").strip()
        
        if wallet_result in ("SUCCESS", "PENDING", "000") or wallet_code in ("000", "200"):
            txn.save(ignore_permissions=True)
            frappe.db.commit()
            out = {
                "status": "success",
                "message": f"USSD PIN prompt sent to {clean_phone}. Please enter your PIN on your phone to complete payment.",
                "order_id": order_id,
                "transaction_id": txn.name,
                "invoice_name": inv.name,
                "amount": pay_amount,
                "currency": inv.currency or "TZS",
                "payment_method": "MOBILE_MONEY",
                "phone_number": clean_phone,
                "action": "WAIT_FOR_USSD_PIN",
            }
            out.update(_invoice_pay_success_extra())
            return out
        else:
            err = wallet_res.get("message") or "Failed to trigger USSD push on mobile wallet"
            txn.error_message = err
            txn.save(ignore_permissions=True)
            frappe.db.commit()
            return {
                "status": "error",
                "message": err,
                "order_id": order_id,
                "wallet_response": wallet_res,
            }

    elif payment_method in ("CARD", "HOSTED"):
        txn.save(ignore_permissions=True)
        frappe.db.commit()
        out = {
            "status": "success",
            "message": "Payment session initialized. Please complete payment on the secure gateway.",
            "order_id": order_id,
            "transaction_id": txn.name,
            "invoice_name": inv.name,
            "amount": pay_amount,
            "currency": inv.currency or "TZS",
            "payment_method": payment_method,
            "gateway_url": gateway_url,
            "action": "OPEN_WEBVIEW",
        }
        out.update(_invoice_pay_success_extra())
        return out

    elif payment_method == "QR_CODE":
        # TanQR EMVCo raw string from Selcom
        qr_string = raw_qr or gateway_url or f"SELCOM:ORDER:{order_id}:AMOUNT:{pay_amount}"
        txn.qr_data = qr_string
        txn.save(ignore_permissions=True)
        frappe.db.commit()
        out = {
            "status": "success",
            "message": "Dynamic TanQR code generated. Scan with your banking app or M-Pesa.",
            "order_id": order_id,
            "transaction_id": txn.name,
            "invoice_name": inv.name,
            "amount": pay_amount,
            "currency": inv.currency or "TZS",
            "payment_method": "QR_CODE",
            "qr_data": qr_string,
            "payment_token": payment_token,
            "gateway_url": gateway_url,
            "action": "DISPLAY_QR",
        }
        out.update(_invoice_pay_success_extra())
        return out

    txn.save(ignore_permissions=True)
    frappe.db.commit()

    out = {
        "status": "success",
        "order_id": order_id,
        "transaction_id": txn.name,
        "invoice_name": inv.name,
        "amount": pay_amount,
        "currency": inv.currency or "TZS",
        "gateway_url": gateway_url,
    }
    out.update(_invoice_pay_success_extra())
    return out


@frappe.whitelist(methods=["GET", "POST"])
def get_payment_status(order_id=None, transaction_id=None):
    """Query current payment status from local DB and Selcom Gateway."""
    req = getattr(frappe, "form_dict", None) or {}
    order_id = (order_id or transaction_id or req.get("order_id") or req.get("transaction_id") or req.get("order") or "").strip()

    if not order_id:
        return {"status": "error", "message": "order_id is required"}

    txn = _find_payment_txn(order_id)
    if not txn:
        return {"status": "error", "message": "Payment transaction not found"}

    from propms.api.v1.imbank.checkout import is_imbank_txn

    # If transaction is already resolved, return status directly
    if txn.status in ("Success", "Failed", "Cancelled", "Expired"):
        result = {
            "status": "success",
            "order_id": txn.order_id,
            "transaction_status": txn.status,
            "payment_workflow": getattr(txn, "payment_workflow", None),
            "reference_doctype": getattr(txn, "reference_doctype", None),
            "reference_name": getattr(txn, "reference_name", None),
            "invoice_name": txn.sales_invoice,
            "sales_order": getattr(txn, "sales_order", None),
            "customer": txn.customer,
            "amount": txn.amount,
            "currency": txn.currency,
            "payment_entry": txn.payment_entry,
            "selcom_reference": txn.selcom_reference,
        }
        if is_imbank_txn(txn):
            result["payment_method"] = "IMBANK"
            result["control_number"] = txn.order_id
            result["tanqr_reference"] = txn.selcom_reference
        return result

    if is_imbank_txn(txn):
        from propms.api.v1.imbank.checkout import sync_imbank_txn

        sync_imbank_txn(txn)
        txn.reload()
        return {
            "status": "success",
            "order_id": txn.order_id,
            "transaction_status": txn.status,
            "payment_workflow": getattr(txn, "payment_workflow", None),
            "reference_doctype": getattr(txn, "reference_doctype", None),
            "reference_name": getattr(txn, "reference_name", None),
            "invoice_name": txn.sales_invoice,
            "sales_order": getattr(txn, "sales_order", None),
            "customer": txn.customer,
            "amount": txn.amount,
            "currency": txn.currency,
            "payment_entry": txn.payment_entry,
            "payment_method": "IMBANK",
            "control_number": txn.order_id,
            "tanqr_reference": txn.selcom_reference,
            "bill_status": txn.bill_status or None,
            "error_message": txn.error_message,
        }

    # Query gateway for live status
    client = SelcomClient()
    if client.enabled and client.vendor_id:
        status_res = client.get("/v1/checkout/order-status", {"order_id": txn.order_id})
        data = status_res.get("data")
        payment_status = None
        # Selcom puts transid inside data[0], not on the top-level payload
        selcom_transid = None
        if isinstance(data, list) and len(data) > 0:
            row0 = data[0] or {}
            payment_status = row0.get("payment_status") or row0.get("order_status")
            selcom_transid = row0.get("transid") or row0.get("reference")
        elif isinstance(data, dict):
            payment_status = data.get("payment_status") or data.get("order_status")
            selcom_transid = data.get("transid") or data.get("reference")
        if not selcom_transid:
            selcom_transid = status_res.get("transid") or status_res.get("reference")

        if payment_status in ("COMPLETED", "SUCCESS", "PAID"):
            # Trigger reconciliation if not yet reconciled
            from propms.api.v1.payments.webhook import process_successful_payment
            process_successful_payment(
                order_id=txn.order_id,
                selcom_ref=selcom_transid or txn.order_id,
                amount=txn.amount,
                raw_payload=status_res,
            )
            txn.reload()

    return {
        "status": "success",
        "order_id": txn.order_id,
        "transaction_status": txn.status,
        "payment_workflow": getattr(txn, "payment_workflow", None),
        "reference_doctype": getattr(txn, "reference_doctype", None),
        "reference_name": getattr(txn, "reference_name", None),
        "invoice_name": txn.sales_invoice,
        "sales_order": getattr(txn, "sales_order", None),
        "amount": txn.amount,
        "currency": txn.currency,
        "payment_entry": txn.payment_entry,
        "selcom_reference": txn.selcom_reference,
        "gateway_url": txn.gateway_url,
        "error_message": txn.error_message,
    }


@frappe.whitelist(methods=["POST"])
def cancel_payment(order_id=None):
    """Cancel an active pending payment order."""
    req = getattr(frappe, "form_dict", None) or {}
    order_id = (order_id or req.get("order_id") or "").strip()

    if not order_id:
        return {"status": "error", "message": "order_id is required"}

    txn = _find_payment_txn(order_id)
    if not txn:
        return {"status": "error", "message": "Payment transaction not found"}
    if txn.status == "Success":
        return {"status": "error", "message": "Cannot cancel an already completed transaction"}

    from propms.api.v1.imbank.checkout import is_imbank_txn

    client = SelcomClient()
    if client.enabled and not is_imbank_txn(txn):
        client.delete("/v1/checkout/cancel-order", {"order_id": order_id})

    txn.status = "Cancelled"
    txn.save(ignore_permissions=True)
    frappe.db.commit()

    try:
        from propms.api.v1.amenities.hold import apply_amenity_payment_cancel

        apply_amenity_payment_cancel(txn)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "amenity cancel_payment")

    return {
        "status": "success",
        "message": "Payment order cancelled successfully",
        "order_id": order_id,
    }


@frappe.whitelist(methods=["POST"])
def initiate_reference_payment(
    reference_doctype=None,
    reference_name=None,
    payment_workflow=None,
    amount=None,
    payment_method="MOBILE_MONEY",
    phone_number=None,
    payment_provider=None,
):
    """Pay a linked document through Selcom, or through I&M when payment_method is IMBANK."""
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required"), frappe.AuthenticationError)

    req = getattr(frappe, "form_dict", None) or {}
    reference_doctype = (reference_doctype or req.get("reference_doctype") or "").strip()
    reference_name = (reference_name or req.get("reference_name") or "").strip()
    payment_workflow = (payment_workflow or req.get("payment_workflow") or "").strip()
    amount_val = amount if amount is not None else req.get("amount")
    payment_method = payment_method or req.get("payment_method") or req.get("channel") or "MOBILE_MONEY"
    payment_provider = payment_provider or req.get("payment_provider")
    phone_number = phone_number or req.get("phone_number") or req.get("phone") or ""

    if reference_doctype != "Sales Order" or not reference_name:
        return {"status": "error", "message": "reference_doctype Sales Order and reference_name are required"}
    if not frappe.db.exists("Sales Order", reference_name):
        return {"status": "error", "message": "Sales Order {0} not found".format(reference_name)}

    so = frappe.get_doc("Sales Order", reference_name)
    pay_amount = flt(amount_val) if amount_val not in (None, "") and flt(amount_val) > 0 else flt(so.grand_total)
    from propms.api.v1.payments.checkout import start_selcom_checkout
    from propms.api.v1.payments.workflows import WORKFLOW_SALES_ORDER_POS

    return start_selcom_checkout(
        reference_doctype="Sales Order",
        reference_name=so.name,
        customer=so.customer,
        amount=pay_amount,
        currency=so.currency or "TZS",
        payment_workflow=payment_workflow or WORKFLOW_SALES_ORDER_POS,
        payment_method=payment_method,
        payment_provider=payment_provider,
        phone_number=phone_number,
        buyer_remarks="Sales Order {0}".format(so.name),
        merchant_remarks="Viva Towers Water",
        sales_order=so.name,
        extra_raw_request={
            "sales_order": so.name,
            "mobile_order_type": getattr(so, "mobile_order_type", None),
        },
    )


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def get_payment_methods():
    """Return payment providers. Each provider lists only its own methods."""
    from propms.api.v1.payments.providers import list_providers

    providers = list_providers()
    selcom = next((row for row in providers if row["id"] == "SELCOM"), {})
    imbank = next((row for row in providers if row["id"] == "IMBANK"), {})
    return {
        "status": "success",
        "currency": "TZS",
        "gateway_enabled": bool(selcom.get("enabled")),
        "imbank_enabled": bool(imbank.get("enabled")),
        "providers": providers,
        "methods": selcom.get("methods") or [],
    }


@frappe.whitelist(methods=["GET", "POST"])
def get_stored_cards():
    """Retrieve list of saved card tokens for the authenticated tenant user."""
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required"), frappe.AuthenticationError)

    buyer_email = frappe.db.get_value("User", frappe.session.user, "email") or frappe.session.user
    buyer_uuid = frappe.defaults.get_user_default("selcom_gateway_buyer_uuid", buyer_email) or ""
    client = SelcomClient()

    if not client.enabled:
        return {"status": "success", "cards": []}

    res = client.get("/v1/checkout/stored-cards", {"buyer_userid": buyer_email, "gateway_buyer_uuid": buyer_uuid})
    data = res.get("data") or []
    
    deleted_str = frappe.defaults.get_user_default("selcom_deleted_cards", buyer_email) or ""
    deleted_tokens = set(t.strip() for t in deleted_str.split(",") if t.strip())

    cards = []
    if isinstance(data, list):
        for c in data:
            if isinstance(c, dict):
                token = c.get("card_token") or c.get("token")
                if token and token not in deleted_tokens:
                    cards.append({
                        "id": c.get("id"),
                        "card_token": token,
                        "masked_card": c.get("masked_card") or c.get("card_number") or "****",
                        "card_brand": c.get("card_brand") or c.get("brand") or "Card",
                        "expiry": c.get("expiry") or c.get("expiry_date") or "",
                    })

    return {
        "status": "success",
        "buyer_userid": buyer_email,
        "gateway_buyer_uuid": buyer_uuid,
        "cards": cards,
    }


@frappe.whitelist(methods=["POST"])
def pay_with_stored_card(invoice_name=None, card_token=None, amount=None, cvv=None, sales_order=None):
    """Charge a saved/tokenized card for a Sales Invoice or Water cart Sales Order.

    Invoice (unchanged):
        { "invoice_name": "ACC-SINV-...", "card_token": "...", "amount": 5000 }

    Water cart:
        { "sales_order": "SAL-ORD-...", "card_token": "...", "amount": 100 }
        or invoice_name set to a Water Sales Order name (compat).

    Settlement uses payment_workflow on Selcom Payment Transaction Log
    (sales_invoice_payment vs sales_order_pos).
    """
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required"), frappe.AuthenticationError)

    req = getattr(frappe, "form_dict", None) or {}
    invoice_name = (
        invoice_name
        or req.get("invoice_name")
        or req.get("invoice_id")
        or req.get("sales_invoice")
        or ""
    ).strip()
    sales_order = (sales_order or req.get("sales_order") or "").strip()
    card_token = (card_token or req.get("card_token") or req.get("token") or "").strip()
    amount_val = amount if amount is not None else req.get("amount")
    cvv_val = (cvv or req.get("cvv") or "").strip()  # reserved for future Selcom CVV support

    if not card_token:
        return {"status": "error", "message": "card_token is required"}

    # Resolve payable reference: prefer explicit sales_order, else detect Water SO in invoice_name
    ref_doctype = None
    ref_name = None
    workflow = None
    customer = None
    currency = "TZS"
    pay_amount = 0.0
    buyer_remarks = ""
    merchant_remarks = "Viva Towers Card Payment"
    sales_invoice_link = None
    sales_order_link = None
    extra_raw = {}

    candidate = sales_order or invoice_name
    if not candidate:
        return {
            "status": "error",
            "message": "invoice_name or sales_order is required",
        }

    is_si = frappe.db.exists("Sales Invoice", candidate)
    is_so = frappe.db.exists("Sales Order", candidate)

    if sales_order or (not is_si and is_so):
        if not is_so:
            return {"status": "error", "message": f"Sales Order {candidate} not found"}
        so_type = frappe.db.get_value("Sales Order", candidate, "mobile_order_type")
        if so_type != "Water" and not sales_order:
            return {
                "status": "error",
                "message": (
                    f"{candidate} is a Sales Order, not a Sales Invoice. "
                    "For water cart pass sales_order=... or use checkout_water_order."
                ),
            }
        so = _check_sales_order_access(candidate)
        pay_amount = flt(amount_val) if (amount_val and flt(amount_val) > 0) else flt(so.grand_total)
        if pay_amount <= 0:
            return {"status": "error", "message": f"Sales Order {so.name} has no payable amount"}
        if pay_amount > flt(so.grand_total) + 0.01:
            return {"status": "error", "message": f"Payment amount cannot exceed {flt(so.grand_total):,.2f}"}

        ref_doctype = "Sales Order"
        ref_name = so.name
        workflow = WORKFLOW_SALES_ORDER_POS
        customer = so.customer
        currency = so.currency or "TZS"
        buyer_remarks = f"Sales Order {so.name}"
        merchant_remarks = f"Viva Towers {so_type or 'Order'} Card"
        sales_order_link = so.name
        extra_raw = {"sales_order": so.name, "mobile_order_type": so_type}
        contact_mobile = None
    elif is_si:
        inv = _check_invoice_access(candidate)
        from propms.api.v1.payments.invoice_amount import (
            invoice_due_breakdown,
            money,
            resolve_invoice_pay_amount,
            split_payment_toward_principal_and_penalty,
        )

        due = invoice_due_breakdown(inv.name)
        outstanding = due["total_amount_due"]
        from propms.api.v1.payments.invoice_amount import replace_pending_invoice_checkouts

        replace_pending_invoice_checkouts(inv.name)
        pay_amount, amount_err = resolve_invoice_pay_amount(
            amount_val, outstanding, invoice_name=inv.name
        )
        if amount_err:
            return {"status": "error", "message": str(amount_err)}
        pay_split = split_payment_toward_principal_and_penalty(pay_amount, inv.name)

        ref_doctype = "Sales Invoice"
        ref_name = inv.name
        workflow = WORKFLOW_SALES_INVOICE_PAYMENT
        customer = inv.customer
        currency = inv.currency or "TZS"
        buyer_remarks = f"Invoice {inv.name}"
        sales_invoice_link = inv.name
        extra_raw = {
            "invoice": inv.name,
            "principal_outstanding": due["principal_outstanding"],
            "penalty_amount_due": due["penalty_amount_due"],
            "total_amount_due": due["total_amount_due"],
            "to_principal": pay_split["to_principal"],
            "to_penalty": pay_split["to_penalty"],
            "is_partial": 1 if money(pay_amount) < outstanding else 0,
        }
        contact_mobile = inv.contact_mobile
    else:
        return {"status": "error", "message": f"Sales Invoice {candidate} not found."}

    client = SelcomClient()
    if not client.enabled:
        return {"status": "error", "message": "Selcom payments are currently disabled."}

    rand_suffix = frappe.generate_hash(length=6).upper()
    clean_ref = re.sub(r"[^A-Za-z0-9]", "", ref_name)[:12]
    order_id = f"ORD-{clean_ref}-{rand_suffix}"

    user_info = frappe.db.get_value(
        "User", frappe.session.user, ["full_name", "email", "mobile_no", "phone"], as_dict=True
    ) or {}
    buyer_email = user_info.get("email") or frappe.session.user
    buyer_name = user_info.get("full_name") or customer or "Viva Tenant"
    user_phone = user_info.get("mobile_no") or user_info.get("phone") or contact_mobile or "255700000000"
    buyer_phone = _normalize_phone_number(user_phone) or "255700000000"
    buyer_uuid = frappe.defaults.get_user_default("selcom_gateway_buyer_uuid", buyer_email) or ""

    txn_payload = {
        "doctype": "Selcom Payment Transaction Log",
        "order_id": order_id,
        "payment_workflow": workflow,
        "reference_doctype": ref_doctype,
        "reference_name": ref_name,
        "customer": customer,
        "amount": pay_amount,
        "currency": currency,
        "payment_channel": "CARD",
        "phone_number": buyer_phone,
        "status": "Pending",
        "raw_request": json.dumps(
            {
                "order_id": order_id,
                "amount": pay_amount,
                "card_token": card_token[:6] + "..." if len(card_token) > 6 else card_token,
                "cvv_provided": bool(cvv_val),
                **extra_raw,
            }
        ),
    }
    if sales_invoice_link:
        txn_payload["sales_invoice"] = sales_invoice_link
    if sales_order_link:
        txn_payload["sales_order"] = sales_order_link

    txn = frappe.get_doc(txn_payload)
    txn.insert(ignore_permissions=True)
    frappe.db.commit()

    name_parts = (buyer_name or "Viva Tenant").strip().split(" ", 1)
    first_name = name_parts[0] if name_parts else "Viva"
    last_name = name_parts[1] if len(name_parts) > 1 else "Tenant"

    site_url = (frappe.utils.get_url() or "https://dev15-viva2.vvsdtz.com").rstrip("/")
    webhook_raw = f"{site_url}/api/method/propms.api.v1.payments.selcom_ipn_webhook"
    redirect_raw = f"{site_url}/payment-success"
    cancel_raw = f"{site_url}/payment-cancel"

    webhook_b64 = base64.b64encode(webhook_raw.encode("utf-8")).decode("utf-8")
    redirect_b64 = base64.b64encode(redirect_raw.encode("utf-8")).decode("utf-8")
    cancel_b64 = base64.b64encode(cancel_raw.encode("utf-8")).decode("utf-8")

    order_payload = {
        "vendor": client.vendor_id,
        "order_id": order_id,
        "buyer_email": buyer_email,
        "buyer_name": buyer_name,
        "buyer_userid": buyer_email,
        "buyer_phone": buyer_phone,
        "gateway_buyer_uuid": buyer_uuid,
        "amount": int(round(pay_amount)),
        "currency": currency,
        "no_of_items": 1,
        "payment_methods": "CARD",
        "webhook": webhook_b64,
        "redirect_url": redirect_b64,
        "cancel_url": cancel_b64,
        "buyer_remarks": buyer_remarks,
        "merchant_remarks": merchant_remarks,
        "billing.firstname": first_name,
        "billing.lastname": last_name,
        "billing.address_1": "Viva Towers",
        "billing.address_2": "",
        "billing.city": "Dar es Salaam",
        "billing.state_or_region": "Dar es Salaam",
        "billing.postcode_or_pobox": "10000",
        "billing.country": "TZ",
        "billing.phone": buyer_phone,
    }
    order_res = client.post("/v1/checkout/create-order", order_payload)
    result_status = (order_res.get("result") or "").upper()
    result_code = (order_res.get("resultcode") or "").strip()

    if result_status not in ("SUCCESS", "COMPLETED", "200") and result_code not in ("000", "200"):
        error_msg = order_res.get("message") or "Failed to initialize order with Selcom"
        txn.status = "Failed"
        txn.error_message = str(error_msg)
        txn.raw_response = json.dumps(order_res)
        txn.save(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "error", "message": error_msg, "order_id": order_id}

    card_payload = {
        "transid": f"TXN-{order_id}",
        "vendor": client.vendor_id,
        "order_id": order_id,
        "card_token": card_token,
        "buyer_userid": buyer_email,
        "gateway_buyer_uuid": buyer_uuid,
    }

    card_res = client.post("/v1/checkout/card-payment", card_payload)
    txn.raw_response = json.dumps({"order_minimal": order_res, "card_payment": card_res})

    card_result = (card_res.get("result") or "").upper()
    card_code = (card_res.get("resultcode") or "").strip()

    gateway_url = None
    data_field = card_res.get("data")
    if isinstance(data_field, list) and len(data_field) > 0:
        gateway_url = (
            data_field[0].get("payment_gateway_url")
            or data_field[0].get("form_url")
            or data_field[0].get("gateway_url")
        )
    elif isinstance(data_field, dict):
        gateway_url = (
            data_field.get("payment_gateway_url")
            or data_field.get("form_url")
            or data_field.get("gateway_url")
        )

    if gateway_url and not str(gateway_url).startswith("http"):
        try:
            decoded = base64.b64decode(gateway_url).decode("utf-8")
            if decoded.startswith("http"):
                gateway_url = decoded
        except Exception:
            pass

    txn.gateway_url = gateway_url or ""

    def _success_payload(action, message, **extra):
        out = {
            "status": "success",
            "message": message,
            "order_id": order_id,
            "transaction_id": txn.name,
            "amount": pay_amount,
            "currency": currency,
            "payment_method": extra.pop("payment_method", "STORED_CARD"),
            "payment_workflow": workflow,
            "reference_doctype": ref_doctype,
            "reference_name": ref_name,
            "action": action,
        }
        if sales_invoice_link:
            out["invoice_name"] = sales_invoice_link
        if sales_order_link:
            out["sales_order"] = sales_order_link
        out.update(extra)
        return out

    if card_result in ("SUCCESS", "COMPLETED", "000") or card_code in ("000", "200"):
        if gateway_url:
            txn.save(ignore_permissions=True)
            frappe.db.commit()
            return _success_payload(
                "OPEN_3DS_WEBVIEW",
                "Please complete 3D-Secure authentication",
                gateway_url=gateway_url,
            )

        from propms.api.v1.payments.webhook import process_successful_payment

        process_successful_payment(
            order_id=order_id,
            selcom_ref=card_res.get("reference") or order_id,
            amount=pay_amount,
            raw_payload=card_res,
        )
        txn.reload()
        return _success_payload(
            "PAYMENT_COMPLETED",
            "Card payment processed successfully",
            payment_entry=txn.payment_entry,
            invoice_name=txn.sales_invoice or sales_invoice_link,
            sales_order=getattr(txn, "sales_order", None) or sales_order_link,
        )

    err = card_res.get("message") or "Failed to charge stored card"
    card_code = (card_res.get("resultcode") or "").strip()

    if card_code == "801":
        deleted_str = frappe.defaults.get_user_default("selcom_deleted_cards", buyer_email) or ""
        deleted_tokens = set(t.strip() for t in deleted_str.split(",") if t.strip())
        deleted_tokens.add(card_token)
        frappe.defaults.set_user_default("selcom_deleted_cards", ",".join(deleted_tokens), user=buyer_email)
        frappe.db.commit()

    order_gateway_url = None
    data_field = order_res.get("data")
    if isinstance(data_field, list) and len(data_field) > 0:
        order_gateway_url = data_field[0].get("payment_gateway_url") or data_field[0].get("gateway_url")
    elif isinstance(data_field, dict):
        order_gateway_url = data_field.get("payment_gateway_url") or data_field.get("gateway_url")

    if order_gateway_url and not str(order_gateway_url).startswith("http"):
        try:
            decoded = base64.b64decode(order_gateway_url).decode("utf-8")
            if decoded.startswith("http"):
                order_gateway_url = decoded
        except Exception:
            pass

    if order_gateway_url:
        txn.gateway_url = order_gateway_url
        txn.status = "Pending"
        txn.save(ignore_permissions=True)
        frappe.db.commit()
        return _success_payload(
            "OPEN_WEBVIEW",
            "Card token is no longer valid. Opening card checkout...",
            payment_method="CARD",
            gateway_url=order_gateway_url,
        )

    txn.status = "Failed"
    txn.error_message = err
    txn.save(ignore_permissions=True)
    frappe.db.commit()
    return {
        "status": "error",
        "message": err,
        "order_id": order_id,
        "card_response": card_res,
    }


@frappe.whitelist(methods=["POST", "DELETE"])
def delete_stored_card(card_token=None, id=None):
    """Remove a previously saved card token from Selcom using resource id or token."""
    if frappe.session.user == "Guest":
        frappe.throw(_("Authentication required"), frappe.AuthenticationError)

    req = getattr(frappe, "form_dict", None) or {}
    card_id = str(id or req.get("id") or card_token or req.get("card_token") or req.get("token") or "").strip()

    if not card_id:
        return {"status": "error", "message": "Card ID or card_token is required"}

    buyer_email = frappe.db.get_value("User", frappe.session.user, "email") or frappe.session.user
    client = SelcomClient()

    if not client.enabled:
        return {"status": "error", "message": "Selcom payments are currently disabled."}

    buyer_uuid = frappe.defaults.get_user_default("selcom_gateway_buyer_uuid", buyer_email) or ""
    res = client.delete("/v1/checkout/delete-card", {"id": card_id, "gateway_buyer_uuid": buyer_uuid})
    result_code = (res.get("resultcode") or "").strip()
    result_status = (res.get("result") or "").upper()

    if result_code in ("000", "200", "404", "801", "999") or result_status in ("SUCCESS", "COMPLETED", "AMBIGUOUS"):
        deleted_str = frappe.defaults.get_user_default("selcom_deleted_cards", buyer_email) or ""
        deleted_tokens = set(t.strip() for t in deleted_str.split(",") if t.strip())
        deleted_tokens.add(card_id)
        frappe.defaults.set_user_default("selcom_deleted_cards", ",".join(deleted_tokens), user=buyer_email)
        frappe.db.commit()

        return {
            "status": "success",
            "message": "Card removed successfully",
            "card_id": card_id,
        }
    else:
        return {
            "status": "error",
            "message": res.get("message") or "Failed to remove card from Selcom",
            "selcom_response": res,
        }
