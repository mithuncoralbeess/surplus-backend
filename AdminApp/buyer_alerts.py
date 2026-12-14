"""
P4 Buyer Alerts Pipeline (WhatsApp + Email + In-App) with Opt-In & Frequency Guardrails.

Fires when a Product or Lot is approved (via AdminApp/alert_signals.py) or manually
triggered from P1 Admin Insights ("Notify these buyers").

Zero schema migrations: uses WhatsAppAlertSubscriber, WhatsAppApiConfig,
WhatsAppBroadcast, VendorNotification, RfqEnquiry, RfqEnquiryItem, EmailService,
and django.core.signing tokens for one-click action buttons.
"""

import html as html_lib
import logging
import random
import re
import urllib.parse
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings
from django.core.cache import cache
from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
from django.utils import timezone

from AdminApp import matching
from AdminApp.whatsapp_service import clean_phone_number

logger = logging.getLogger(__name__)

ALERT_TOKEN_SALT = "surplus-buyer-alert-v1"
ALERT_TOKEN_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
DEFAULT_MAX_ALERTS_PER_DAY = 3
DEFAULT_ALERT_THRESHOLD = 60


def _get_signer() -> TimestampSigner:
    return TimestampSigner(salt=ALERT_TOKEN_SALT)


def make_alert_token(subscriber_id: int, item_type: str, item_id: int, vendor_id: Optional[int] = None) -> str:
    payload = f"{subscriber_id}:{item_type}:{item_id}:{vendor_id or 0}"
    return _get_signer().sign(payload)


def verify_alert_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        raw = _get_signer().unsign(token, max_age=ALERT_TOKEN_MAX_AGE)
        sub_id_s, item_type, item_id_s, vendor_id_s = raw.split(":", 3)
        return {
            "subscriber_id": int(sub_id_s),
            "item_type": item_type,
            "item_id": int(item_id_s),
            "vendor_id": int(vendor_id_s) or None,
        }
    except (BadSignature, SignatureExpired, ValueError, TypeError):
        return None


def _get_suppressed_categories(sub) -> set:
    notes = str(getattr(sub, "notes", "") or "")
    m = re.search(r"\[SUPPRESSED:([^\]]*)\]", notes)
    if not m:
        return set()
    return {c.strip().lower() for c in m.group(1).split(",") if c.strip()}


def _suppress_category_on_subscriber(sub, category_name: str):
    cat = (category_name or "").strip().lower()
    if not cat:
        return
    suppressed = _get_suppressed_categories(sub)
    if cat in suppressed:
        return
    suppressed.add(cat)
    notes = str(getattr(sub, "notes", "") or "")
    marker = f"[SUPPRESSED:{','.join(sorted(suppressed))}]"
    if re.search(r"\[SUPPRESSED:[^\]]*\]", notes):
        new_notes = re.sub(r"\[SUPPRESSED:[^\]]*\]", marker, notes)
    else:
        new_notes = (notes + ("\n" if notes else "") + marker).strip()
    sub.notes = new_notes
    sub.save(update_fields=["notes"])


def _can_send_to_subscriber(sub, item_type: str, item_id: int, category_name: str, force: bool = False) -> tuple:
    """Returns (allowed: bool, skip_reason: str)."""
    if not getattr(sub, "is_active", False):
        return False, "unsubscribed"

    suppressed = _get_suppressed_categories(sub)
    if category_name and category_name.strip().lower() in suppressed:
        return False, "category_suppressed"

    if not force:
        item_sent_key = f"buyer_alert_sent_{item_type}_{item_id}_{sub.id}"
        if cache.get(item_sent_key):
            return False, "already_notified_for_item"

        today_str = timezone.now().strftime("%Y-%m-%d")
        cap_key = f"buyer_alert_daily_cnt_{sub.id}_{today_str}"
        max_per_day = int(getattr(settings, "ALERT_MAX_PER_DAY", DEFAULT_MAX_ALERTS_PER_DAY))
        if (cache.get(cap_key) or 0) >= max_per_day:
            return False, "daily_frequency_cap"

    return True, ""


def _record_subscriber_send(sub, item_type: str, item_id: int):
    item_sent_key = f"buyer_alert_sent_{item_type}_{item_id}_{sub.id}"
    cache.set(item_sent_key, True, timeout=60 * 60 * 24 * 7)

    today_str = timezone.now().strftime("%Y-%m-%d")
    cap_key = f"buyer_alert_daily_cnt_{sub.id}_{today_str}"
    current_cnt = cache.get(cap_key) or 0
    cache.set(cap_key, current_cnt + 1, timeout=60 * 60 * 26)

    sub.last_alert_sent_at = timezone.now()
    sub.save(update_fields=["last_alert_sent_at"])


def build_item_frontend_url(item: Any, token: str = "") -> str:
    frontend_base = getattr(settings, "FRONTEND_URL", "https://surplusmarket.com").rstrip("/")
    profile = matching.extract_item_profile(item)
    if profile["item_type"] == "lot":
        base_url = f"{frontend_base}/buy/lot/{profile['code']}"
    else:
        base_url = f"{frontend_base}/product/{profile['code']}"
    if token:
        sep = "&" if "?" in base_url else "?"
        return f"{base_url}{sep}src=alert&buyer={urllib.parse.quote(token)}"
    return base_url


def _get_item_image_url(item: Any) -> str:
    backend_base = getattr(settings, "BACKEND_URL", "https://dev.surplusmarket.com").rstrip("/")
    if hasattr(item, "images"):
        try:
            first_img = item.images.first()
            if first_img and getattr(first_img, "image", None):
                u = first_img.image.url
                return u if u.startswith("http") else f"{backend_base}{u}"
        except Exception:
            pass
    if getattr(item, "warehouse_images", None) and isinstance(item.warehouse_images, list) and item.warehouse_images:
        u = str(item.warehouse_images[0]).strip()
        if u:
            return u if u.startswith("http") else f"{backend_base}{u if u.startswith('/') else '/' + u}"
    return f"{backend_base}/static/images/newsletter_hero_bg.jpg"


def _send_whatsapp_interactive_alert(sub, profile: Dict[str, Any], urls: Dict[str, str], token: str) -> Dict[str, Any]:
    """
    Sends interactive WhatsApp alert with action buttons via Meta Cloud API when enabled.
    Returns status dict without raising on network errors.
    """
    from AdminApp.models import WhatsAppApiConfig

    config = WhatsAppApiConfig.get_config()
    if not config.is_cloud_api_enabled or not config.phone_number_id or not config.access_token:
        return {"sent": False, "mode": "WHATSAPP_WEB", "reason": "Cloud API not enabled"}

    clean_p = clean_phone_number(sub.phone)
    if not clean_p:
        return {"sent": False, "mode": "CLOUD_API", "reason": "Invalid phone"}

    discount_line = f"{profile['offer']:.0f}% off" if profile["offer"] > 0 else "Surplus Pricing"
    body_text = (
        f"New {profile['category_name']} match for you!\n"
        f"*{profile['title']}*\n"
        f"Price: {profile['currency']} {profile['price']:,.2f} ({discount_line})\n"
        f"Location: {profile['region'] or 'Verified Warehouse'}\n\n"
        f"Details: {urls['view_url']}\n"
        f"Reply STOP anytime to unsubscribe."
    )[:1024]

    api_url = f"https://graph.facebook.com/v19.0/{config.phone_number_id}/messages"
    headers = {
        "Authorization": f"Bearer {config.access_token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": clean_p,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": f"INTERESTED:{token[:220]}", "title": "I'm interested"}},
                    {"type": "reply", "reply": {"id": f"STOP:{token[:220]}", "title": "Not interested"}},
                ]
            },
        },
    }
    try:
        resp = requests.post(api_url, json=payload, headers=headers, timeout=10)
        if resp.status_code in (200, 201):
            return {"sent": True, "mode": "CLOUD_API"}
        logger.warning("WhatsApp interactive alert failed (%s): %s", resp.status_code, resp.text[:250])
        return {"sent": False, "mode": "CLOUD_API", "reason": f"HTTP {resp.status_code}"}
    except Exception as exc:
        logger.warning("WhatsApp interactive alert exception: %s", exc)
        return {"sent": False, "mode": "CLOUD_API", "reason": str(exc)}


def _send_email_alert(sub, profile: Dict[str, Any], image_url: str, urls: Dict[str, str], reasons: List[str]) -> bool:
    if not sub.email:
        return False

    from AdminApp.services import EmailService

    safe_title = html_lib.escape(profile["title"])
    safe_cat = html_lib.escape(profile["category_name"])
    safe_name = html_lib.escape(sub.name or "Buyer")
    safe_reasons = html_lib.escape(", ".join(reasons) or "Matched your category preferences")
    discount_badge = (
        f"<span style='background:#ecfdf5;color:#059669;padding:3px 10px;border-radius:999px;font-weight:700;font-size:12px;'>{profile['offer']:.0f}% OFF</span>"
        if profile["offer"] > 0
        else ""
    )

    html_body = f"""
    <div style="font-family:Segoe UI,Arial,sans-serif;max-width:600px;margin:0 auto;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden;background:#ffffff;">
      <div style="background:#062d23;color:#ffffff;padding:18px 24px;">
        <div style="font-size:11px;letter-spacing:1px;text-transform:uppercase;color:#a7f3d0;">Surplus Market Deal Alert</div>
        <h2 style="margin:6px 0 0 0;font-size:18px;line-height:24px;">{safe_title}</h2>
      </div>
      <div style="padding:20px 24px;">
        <p style="margin:0 0 12px 0;color:#334155;">Hi {safe_name},</p>
        <p style="margin:0 0 14px 0;color:#475569;font-size:14px;">A newly approved listing matches your sourcing profile ({safe_reasons}):</p>
        <img src="{html_lib.escape(image_url)}" alt="{safe_title}" style="width:100%;max-width:540px;height:auto;max-height:240px;object-fit:contain;border-radius:8px;display:block;margin:0 auto 14px auto;" />
        <p style="margin:0 0 6px 0;font-size:14px;color:#0f172a;"><strong>Category:</strong> {safe_cat} {discount_badge}</p>
        <p style="margin:0 0 18px 0;font-size:15px;color:#0f172a;"><strong>Price:</strong> {html_lib.escape(profile['currency'])} {profile['price']:,.2f}</p>
        <div style="margin:20px 0;">
          <a href="{html_lib.escape(urls['interested_url'])}" style="display:inline-block;background:#0a5c48;color:#ffffff;padding:11px 18px;border-radius:6px;text-decoration:none;font-weight:600;margin-right:8px;">I'm interested</a>
          <a href="{html_lib.escape(urls['view_url'])}" style="display:inline-block;background:#f1f5f9;color:#0f172a;padding:11px 18px;border-radius:6px;text-decoration:none;font-weight:600;">More details</a>
        </div>
        <hr style="border:none;border-top:1px solid #e2e8f0;margin:18px 0;" />
        <p style="margin:0;font-size:12px;color:#64748b;">
          Don't want alerts like this? <a href="{html_lib.escape(urls['stop_url'])}" style="color:#64748b;">Not interested / Unsubscribe</a>
        </p>
      </div>
    </div>
    """
    subject = f"New Match: {profile['title']} ({profile['category_name']})"
    return EmailService.send_email(sub.email, subject, html_body, service_name="BuyerMatchAlert")


def notify_buyers_for_item(
    item: Any,
    threshold: int = DEFAULT_ALERT_THRESHOLD,
    triggered_by=None,
    dry_run: bool = False,
    force: bool = False,
) -> Dict[str, Any]:
    """
    Match `item` (approved Product or Lot) against opt-in buyers and dispatch WhatsApp,
    Email, and in-app VendorNotification with daily frequency caps and audit logging.
    """
    from AdminApp.models import Lot, Product, VendorNotification, WhatsAppBroadcast

    profile = matching.extract_item_profile(item)
    if not profile["is_approved"] and not force:
        return {
            "success": False,
            "skipped_reason": "item_not_approved_or_inactive",
            "item_type": profile["item_type"],
            "item_id": profile["item_id"],
            "matched_count": 0,
            "notified_count": 0,
            "recipients": [],
        }

    candidates = matching.top_buyers_for(item, n=50, min_score=threshold, opt_in_only=True)
    backend_base = getattr(settings, "BACKEND_URL", "https://dev.surplusmarket.com").rstrip("/")
    image_url = _get_item_image_url(item)

    recipients_report = []
    notified_subs = []
    wa_sent = 0
    email_sent = 0
    in_app_sent = 0

    for cand in candidates:
        sub = cand.get("subscriber")
        if not sub:
            continue
        allowed, skip_reason = _can_send_to_subscriber(
            sub, profile["item_type"], profile["item_id"], profile["category_name"], force=force
        )
        token = make_alert_token(sub.id, profile["item_type"], profile["item_id"], cand.get("vendor_id"))
        urls = {
            "interested_url": f"{backend_base}/api/alerts/action/?token={urllib.parse.quote(token)}&act=interested",
            "view_url": f"{backend_base}/api/alerts/click/?token={urllib.parse.quote(token)}",
            "stop_url": f"{backend_base}/api/alerts/action/?token={urllib.parse.quote(token)}&act=stop",
            "frontend_url": build_item_frontend_url(item, token),
        }

        entry = {
            "subscriber_id": sub.id,
            "name": cand["name"],
            "phone": cand["phone"],
            "email": cand["email"],
            "score": cand["score"],
            "reasons": cand["reasons"],
            "allowed": allowed,
            "skip_reason": skip_reason,
            "urls": urls,
        }
        recipients_report.append(entry)

        if not allowed or dry_run:
            continue

        wa_res = _send_whatsapp_interactive_alert(sub, profile, urls, token)
        if wa_res.get("sent"):
            wa_sent += 1

        if _send_email_alert(sub, profile, image_url, urls, cand["reasons"]):
            email_sent += 1

        if cand.get("vendor"):
            try:
                VendorNotification.objects.create(
                    vendor=cand["vendor"],
                    title=f"New {profile['category_name']} Match: {profile['title']}",
                    message=(
                        f"{profile['currency']} {profile['price']:,.2f}"
                        + (f" ({profile['offer']:.0f}% off)" if profile["offer"] > 0 else "")
                        + f" — {', '.join(cand['reasons'])}"
                    ),
                    notification_type="LISTING",
                    action_url=urls["frontend_url"],
                )
                in_app_sent += 1
            except Exception as exc:
                logger.warning("Failed to create buyer VendorNotification: %s", exc)

        _record_subscriber_send(sub, profile["item_type"], profile["item_id"])
        notified_subs.append(sub)

    if not dry_run and notified_subs:
        try:
            WhatsAppBroadcast.objects.create(
                broadcast_id=f"ALERT-{profile['item_type'].upper()}-{profile['item_id']}-{uuid.uuid4().hex[:6].upper()}",
                lot=item if isinstance(item, Lot) else None,
                product=item if isinstance(item, Product) else None,
                title=f"Matched Alert: {profile['title']}"[:255],
                message_body=f"Notified {len(notified_subs)} buyer(s) via WA({wa_sent})/Email({email_sent})/InApp({in_app_sent}).",
                target_category=profile["category_name"][:100],
                target_location=(profile["region"] or "All")[:100],
                recipients_count=len(notified_subs),
                status="SENT",
                send_mode="CLOUD_API" if wa_sent > 0 else "WHATSAPP_WEB",
                sent_by=triggered_by if getattr(triggered_by, "pk", None) and triggered_by.__class__.__name__ == "AdminDetails" else None,
                sent_at=timezone.now(),
            )
        except Exception as exc:
            logger.warning("Failed to log WhatsAppBroadcast audit row: %s", exc)

    return {
        "success": True,
        "dry_run": dry_run,
        "item_type": profile["item_type"],
        "item_id": profile["item_id"],
        "title": profile["title"],
        "matched_count": len(recipients_report),
        "notified_count": len(notified_subs),
        "channels": {"whatsapp": wa_sent, "email": email_sent, "in_app": in_app_sent},
        "recipients": recipients_report,
    }


def handle_alert_action(token: str, action: str) -> Dict[str, Any]:
    """
    Processes buyer button clicks (`interested`, `stop`, `stop_category`, `view`).
    """
    parsed = verify_alert_token(token)
    if not parsed:
        return {"success": False, "status": 400, "message": "Invalid or expired alert token."}

    from AdminApp.models import Lot, Product, RfqEnquiry, RfqEnquiryItem, VendorDetails, WhatsAppAlertSubscriber
    from AdminApp.services import create_admin_notification

    sub = WhatsAppAlertSubscriber.objects.filter(id=parsed["subscriber_id"]).first()
    if not sub:
        return {"success": False, "status": 404, "message": "Subscriber not found."}

    item = None
    if parsed["item_type"] == "lot":
        item = Lot.objects.filter(id=parsed["item_id"]).first()
    else:
        item = Product.objects.filter(id=parsed["item_id"]).first()

    act = (action or "view").strip().lower()

    if act == "stop":
        sub.is_active = False
        sub.save(update_fields=["is_active"])
        return {
            "success": True,
            "status": 200,
            "action": "stop",
            "message": "You have been unsubscribed from future buyer alerts.",
        }

    if act == "stop_category":
        cat_name = matching.extract_item_profile(item)["category_name"] if item else ""
        _suppress_category_on_subscriber(sub, cat_name)
        return {
            "success": True,
            "status": 200,
            "action": "stop_category",
            "message": f"Alerts for '{cat_name or 'this category'}' have been muted.",
        }

    if act == "view":
        click_key = f"buyer_alert_clicks_{parsed['item_type']}_{parsed['item_id']}"
        cache.set(click_key, (cache.get(click_key) or 0) + 1, timeout=60 * 60 * 24 * 30)
        redirect_url = build_item_frontend_url(item, token) if item else getattr(settings, "FRONTEND_URL", "https://surplusmarket.com")
        return {
            "success": True,
            "status": 200,
            "action": "view",
            "redirect_url": redirect_url,
        }

    if act == "interested":
        if not item:
            return {"success": False, "status": 404, "message": "Listing no longer exists."}

        profile = matching.extract_item_profile(item)
        dedupe_key = f"buyer_alert_rfq_{sub.id}_{profile['item_type']}_{profile['item_id']}"
        existing_ref = cache.get(dedupe_key)
        if existing_ref:
            return {
                "success": True,
                "status": 200,
                "action": "interested",
                "rfq_reference": existing_ref,
                "message": "Our team will send a quote.",
            }

        buyer_vendor = None
        if parsed.get("vendor_id"):
            buyer_vendor = VendorDetails.objects.filter(id=parsed["vendor_id"]).first()
        if not buyer_vendor and sub.email:
            buyer_vendor = VendorDetails.objects.filter(email__iexact=sub.email).first()

        ref = f"RFQ-{timezone.now().year}-{random.randint(100000, 999999)}"
        while RfqEnquiry.objects.filter(reference=ref).exists():
            ref = f"RFQ-{timezone.now().year}-{random.randint(100000, 999999)}"

        unit_price = Decimal(str(round(profile["price"], 2)))
        qty = getattr(item, "moq", None) or getattr(item, "total_units_quantity", None) or getattr(item, "quantity", 1) or 1
        rfq = RfqEnquiry.objects.create(
            reference=ref,
            buyer=buyer_vendor,
            contact_person=sub.name or (buyer_vendor.full_name if buyer_vendor else "Alert Subscriber"),
            company_name=sub.company_name or (buyer_vendor.company_name if buyer_vendor else ""),
            email=sub.email or (buyer_vendor.email if buyer_vendor else f"wa-{sub.id}@alerts.local"),
            phone=sub.phone or (buyer_vendor.mobile_number if buyer_vendor else ""),
            country=sub.preferred_location or (buyer_vendor.country if buyer_vendor else ""),
            additional_notes=f"Auto-created from Buyer Alert ('I'm interested') for {profile['code']}.",
            total_units=qty,
            estimated_value=(unit_price * Decimal(qty)).quantize(Decimal("0.01")),
            currency=profile["currency"],
            status="PENDING",
        )
        RfqEnquiryItem.objects.create(
            rfq=rfq,
            product=item if profile["item_type"] == "product" else None,
            lot=item if profile["item_type"] == "lot" else None,
            item_type="lot" if profile["item_type"] == "lot" else "product",
            title=profile["title"][:255],
            sku=profile["code"][:100],
            category=profile["category_name"][:150],
            quantity=qty,
            unit_price=unit_price,
            notes="Buyer clicked 'I'm interested' from alert",
        )
        cache.set(dedupe_key, ref, timeout=60 * 60 * 24 * 7)

        try:
            create_admin_notification(
                title=f"Alert Lead: {sub.name} interested in {profile['code']}",
                message=f"Draft RFQ {ref} created from Buyer Alert for {profile['title']}.",
                notification_type="RFQ",
                action_url=f"/admin/rfq-requests/{rfq.id}/detail/",
            )
        except Exception:
            pass

        return {
            "success": True,
            "status": 200,
            "action": "interested",
            "rfq_id": rfq.id,
            "rfq_reference": ref,
            "message": "Our team will send a quote.",
        }

    return {"success": False, "status": 400, "message": f"Unsupported action '{action}'."}
