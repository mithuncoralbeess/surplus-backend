import os
import json
import base64
import logging
import requests
from django.template.loader import render_to_string
from django.core.mail import send_mail
from django.conf import settings

logger = logging.getLogger(__name__)


class EmailService:
    """
    Centralized EmailService powered by ZeptoMail (Zoho Transactional Email Service)
    with Django SMTP backup fallback and attachment handling.
    """

    API_URL = os.getenv("ZEPTOMAIL_API_URL", "https://api.zeptomail.in/v1.1/email")
    API_KEY = os.getenv("ZEPTOMAIL_API_KEY", "")
    FROM_NAME = os.getenv("ZEPTOMAIL_FROM_NAME", "Surplus Market")
    FROM_ADDRESS = os.getenv("ZEPTOMAIL_FROM_EMAIL", "noreply@surplusmarket.com")
    EMAIL_SEND_ENABLED = os.getenv("EMAIL_SEND_ENABLED", "True").lower() in ("true", "1", "t")

    @classmethod
    def get_frontend_url(cls) -> str:
        """Resolves the production frontend URL from environment or settings."""
        return os.getenv("FRONTEND_URL", getattr(settings, "FRONTEND_URL", "https://surplusmarket.com")).rstrip("/")

    @classmethod
    def get_backend_url(cls) -> str:
        """Resolves the backend / admin portal URL (https://dev.surplusmarket.com)."""
        return os.getenv("BACKEND_URL", getattr(settings, "BACKEND_URL", "https://dev.surplusmarket.com")).rstrip("/")

    @classmethod
    def get_headers(cls):
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Zoho-enczapikey {cls.API_KEY}",
        }

    @classmethod
    def send_email(cls, to_email, subject: str, html_content: str, service_name=None, context=None, inline_images=None) -> bool:
        """
        Dispatches email via ZeptoMail REST API with Django SMTP / Brevo fallback.
        Supports single email string, comma-separated string, or list/tuple of recipients.
        Respects EMAIL_SEND_ENABLED setting for safety during development/testing.
        """
        if isinstance(to_email, (list, tuple, set)):
            to_recipients = [str(e).strip() for e in to_email if str(e).strip()]
        elif isinstance(to_email, str):
            to_recipients = [e.strip() for e in to_email.split(",") if e.strip()]
        else:
            to_recipients = [str(to_email).strip()]

        # Strict user directive: All admin notification emails must ONLY be sent to contact@surplusmarket.com
        admin_services = {
            "RFQAdminAlert",
            "AdminProductReview",
            "ProductReview",
            "AdminLotReview",
            "ContactAdminAlert",
            "PartnershipAdminAlert",
            "AdminUserRegistered",
        }
        if service_name in admin_services:
            to_recipients = ["contact@surplusmarket.com"]
        else:
            # Exclude super@gmail.com, mithun.coralbees, or any other staff dummy emails from receiving alerts
            if service_name == "AdminOTP":
                to_recipients = [
                    "contact@surplusmarket.com"
                    if r.lower() in {"super@gmail.com"} or r.lower().endswith("@surplus.local")
                    else r
                    for r in to_recipients
                ]
            else:
                to_recipients = [
                    r for r in to_recipients
                    if r.lower() not in {"super@gmail.com", "mithun.coralbees@gmail.com"}
                ]

        if not to_recipients:
            logger.warning("[EmailService] No valid recipient email address provided.")
            return False

        to_str = ", ".join(to_recipients)

        if not cls.EMAIL_SEND_ENABLED:
            logger.info(
                f"[EmailService - SAFE MODE (Dispatch Disabled)] "
                f"To: {to_str} | Subject: {subject} | Service: {service_name or 'General'}"
            )
            return True

        # 1. Primary: ZeptoMail REST API
        if cls.API_KEY:
            payload = {
                "from": {
                    "name": cls.FROM_NAME,
                    "address": cls.FROM_ADDRESS,
                },
                "to": [{"email_address": {"address": addr}} for addr in to_recipients],
                "reply_to": [{"address": "contact@surplusmarket.com", "name": "Surplus Market"}],
                "subject": subject,
                "htmlbody": html_content,
            }
            if inline_images:
                payload["inline_images"] = [
                    {
                        "mime_type": f"image/{subtype}",
                        "content": base64.b64encode(img_bytes).decode("ascii"),
                        "cid": cid,
                    }
                    for cid, img_bytes, subtype, _fname in inline_images
                ]

            try:
                response = requests.post(
                    cls.API_URL,
                    headers=cls.get_headers(),
                    data=json.dumps(payload),
                    timeout=10,
                )
                if response.status_code in [200, 201]:
                    logger.info(f"Email sent via ZeptoMail to {to_str}: {subject}")
                    return True
                else:
                    logger.warning(
                        f"ZeptoMail API responded with code {response.status_code}: {response.text}"
                    )
            except Exception as e:
                logger.error(f"ZeptoMail API request error: {e}")

        # 2. Backup: Django standard SMTP / Brevo HTTP Backend
        try:
            import re
            plain_body = re.sub(r'<[^>]+>', ' ', html_content or "")
            plain_body = ' '.join(plain_body.split()).strip() or subject

            from django.core.mail import EmailMultiAlternatives

            class _RelatedEmailMessage(EmailMultiAlternatives):
                def __init__(self, *args, inline_related=None, **kwargs):
                    super().__init__(*args, **kwargs)
                    self.inline_related = list(inline_related or [])

                def _add_attachments(self, msg):
                    if self.inline_related:
                        html_part = next(
                            (p for p in msg.walk() if p.get_content_type() == "text/html"),
                            None,
                        )
                        if html_part is not None:
                            for cid, img_bytes, subtype, fname in self.inline_related:
                                html_part.add_related(
                                    img_bytes,
                                    maintype="image",
                                    subtype=subtype,
                                    cid=f"<{cid}>",
                                    disposition="inline",
                                    filename=fname,
                                )
                    super()._add_attachments(msg)

            from_email_str = f"{cls.FROM_NAME} <{cls.FROM_ADDRESS}>"
            if inline_images:
                mail_msg = _RelatedEmailMessage(
                    subject=subject,
                    body=plain_body,
                    from_email=from_email_str,
                    to=to_recipients,
                    reply_to=["contact@surplusmarket.com"],
                    inline_related=inline_images,
                )
            else:
                mail_msg = EmailMultiAlternatives(
                    subject=subject,
                    body=plain_body,
                    from_email=from_email_str,
                    to=to_recipients,
                    reply_to=["contact@surplusmarket.com"],
                )
            mail_msg.attach_alternative(html_content, "text/html")
            mail_msg.send(fail_silently=False)
            logger.info(f"Email sent via Django SMTP / Brevo backend to {to_str}: {subject}")
            return True
        except Exception as e:
            logger.error(f"Failed to send email via SMTP backup to {to_str}: {e}")
            return False

    @classmethod
    def send_email_with_attachments(
        cls, to_email: str, subject: str, html_content: str, file_paths=None, attachments_data=None
    ) -> bool:
        """
        Dispatches email with Base64 encoded attachments via ZeptoMail.
        """
        if not cls.EMAIL_SEND_ENABLED:
            logger.info(
                f"[EmailService - SAFE MODE] To: {to_email} | Subject: {subject} (With Attachments)"
            )
            return True

        attachments = []

        # Read files from disk
        if file_paths:
            for fpath in file_paths:
                if os.path.exists(fpath):
                    with open(fpath, "rb") as f:
                        fname = os.path.basename(fpath)
                        attachments.append({
                            "name": fname,
                            "content": base64.b64encode(f.read()).decode("utf-8"),
                            "mime_type": "application/pdf" if fname.endswith(".pdf") else "application/octet-stream",
                        })

        # Extra in-memory attachment dicts
        if attachments_data:
            attachments.extend(attachments_data)

        payload = {
            "from": {"name": cls.FROM_NAME, "address": cls.FROM_ADDRESS},
            "to": [{"email_address": {"address": to_email}}],
            "subject": subject,
            "htmlbody": html_content,
            "attachments": attachments,
        }

        try:
            response = requests.post(
                cls.API_URL,
                headers=cls.get_headers(),
                data=json.dumps(payload),
                timeout=15,
            )
            return response.status_code in [200, 201]
        except Exception as e:
            logger.error(f"Failed to send email with attachments: {e}")
            return False

    # -------------------------------------------------------------
    # High-Level Email Triggers
    # -------------------------------------------------------------

    @classmethod
    def send_otp_mail(cls, to_email: str, otp: str, first_name="", reset_link=None) -> bool:
        """User registration or login OTP email."""
        html_content = render_to_string(
            "FinalTemplates/partials/email_partials/email_otp.html",
            {"otp": otp, "first_name": first_name, "reset_link": reset_link},
        )
        return cls.send_email(to_email, f"Surplus Market - Your Verification OTP: {otp}", html_content, "OTP")

    @classmethod
    def send_signup_welcome(cls, to_email: str, first_name="", vendor=None) -> bool:
        """Rich welcome email sent after user completes registration / onboarding."""
        frontend_base = cls.get_frontend_url()
        marketplace_url = f"{frontend_base}/"
        profile_url = f"{frontend_base}/profile"

        vendor_id = getattr(vendor, "vendor_id", None) or (vendor.get("vendor_id") if isinstance(vendor, dict) else "")
        raw_id = getattr(vendor, "id", None) or (vendor.get("id") if isinstance(vendor, dict) else "")
        if not vendor_id and raw_id:
            vendor_id = f"USR-{int(raw_id):04d}"

        full_name = getattr(vendor, "full_name", None) or (vendor.get("full_name") if isinstance(vendor, dict) else "") or first_name or "Valued Member"
        resolved_first_name = first_name or (getattr(vendor, "first_name", "") if vendor else "") or full_name.split()[0]
        user_type = getattr(vendor, "user_type", None) or (vendor.get("user_type") if isinstance(vendor, dict) else "BUYER")
        account_entity_type = getattr(vendor, "account_entity_type", None) or (vendor.get("account_entity_type") if isinstance(vendor, dict) else "COMPANY")
        company_name = getattr(vendor, "company_name", None) or (vendor.get("company_name") if isinstance(vendor, dict) else "")
        country = getattr(vendor, "country", None) or (vendor.get("country") if isinstance(vendor, dict) else "United Arab Emirates")
        business_location = getattr(vendor, "business_location", None) or (vendor.get("business_location") if isinstance(vendor, dict) else "")

        cats = getattr(vendor, "category_interested_list", None) or []
        if not cats and hasattr(vendor, "category_interested"):
            cats = vendor.category_interested if isinstance(vendor.category_interested, list) else [str(vendor.category_interested)]
        elif isinstance(vendor, dict):
            cats = vendor.get("category_interested", [])
            if isinstance(cats, str):
                cats = [c.strip() for c in cats.split(",") if c.strip()]
        categories_str = ", ".join(cats) if cats else ""

        context = {
            "first_name": resolved_first_name,
            "full_name": full_name,
            "vendor_id": vendor_id,
            "email": to_email,
            "user_type": user_type,
            "account_entity_type": account_entity_type,
            "company_name": company_name,
            "country": country,
            "business_location": business_location,
            "categories_str": categories_str,
            "marketplace_url": marketplace_url,
            "contact_email": "contact@surplusmarket.com",
            "support_email": "contact@surplusmarket.com",
        }

        html_content = render_to_string(
            "FinalTemplates/partials/email_partials/email_signup_yes.html",
            context,
        )
        return cls.send_email(to_email, "Welcome to Surplus Market - Your Sourcing & Liquidation Gateway!", html_content, "Welcome", context=context)

    @classmethod
    def send_password_reset_yes(cls, to_email: str, first_name="", reset_link=None) -> bool:
        """Password reset notification."""
        html_content = render_to_string(
            "FinalTemplates/partials/email_partials/email_reset_yes.html",
            {"first_name": first_name, "reset_link": reset_link},
        )
        return cls.send_email(to_email, "Surplus Market - Password Changed", html_content, "PasswordReset")

    @classmethod
    def send_admin_password_reset_otp(
        cls,
        email: str,
        otp: str,
        first_name="SuperAdmin",
        target_account_email=None,
        ip_address: str = "",
        location: str = "",
        requested_at: str = "",
    ) -> bool:
        """SuperAdmin 6-digit OTP email (routes dummy super@gmail.com resets to contact@surplusmarket.com)."""
        clean_target = (target_account_email or email or "").strip().lower()
        delivery_email = (email or "").strip().lower()
        if delivery_email == "super@gmail.com" or delivery_email.endswith("@surplus.local"):
            delivery_email = "contact@surplusmarket.com"

        html_content = render_to_string(
            "FinalTemplates/partials/email_partials/email_admin_password_reset_otp.html",
            {
                "otp": otp,
                "first_name": first_name,
                "target_account_email": clean_target,
                "ip_address": ip_address or "Unknown",
                "location": location or "Unknown",
                "requested_at": requested_at or "",
            },
        )
        return cls.send_email(
            delivery_email, "Surplus Admin - Password Reset OTP", html_content, "AdminOTP"
        )

    @staticmethod
    def get_request_client_telemetry(request, lookup_geo: bool = True) -> dict:
        """
        Extract client IP address, user-agent, formatted datetime, and resolved geolocation
        from an incoming Django/DRF request without raising on proxy or network errors.
        """
        import ipaddress
        from django.core.cache import cache
        from django.utils import timezone

        now_utc = timezone.now()
        now_local = timezone.localtime(now_utc)
        tz_label = now_local.tzname() or "Local"
        timestamp_display = (
            f"{now_local.strftime('%Y-%m-%d %H:%M:%S')} {tz_label} "
            f"({now_utc.strftime('%H:%M:%S')} UTC)"
        )

        meta = getattr(request, "META", {}) or {}
        raw_ip = (
            meta.get("HTTP_CF_CONNECTING_IP")
            or meta.get("HTTP_X_REAL_IP")
            or (meta.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
            or meta.get("REMOTE_ADDR")
            or ""
        ).strip()

        # Strip port if reverse proxy appended `:port` to IPv4 address
        if raw_ip.count(":") == 1 and "." in raw_ip:
            raw_ip = raw_ip.split(":", 1)[0].strip()

        user_agent = (meta.get("HTTP_USER_AGENT") or "")[:255]

        location = ""
        is_private = False
        if raw_ip:
            try:
                ip_obj = ipaddress.ip_address(raw_ip)
                if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_reserved or ip_obj.is_link_local:
                    is_private = True
                    location = "Localhost / Private Network"
            except ValueError:
                pass

        if not location:
            cf_city = (meta.get("HTTP_CF_IPCITY") or meta.get("HTTP_X_VERCEL_IP_CITY") or "").strip()
            cf_region = (meta.get("HTTP_CF_REGION") or meta.get("HTTP_X_VERCEL_IP_COUNTRY_REGION") or "").strip()
            cf_country = (meta.get("HTTP_CF_IPCOUNTRY") or meta.get("HTTP_X_VERCEL_IP_COUNTRY") or "").strip()
            if cf_country.upper() in ("XX", "T1"):
                cf_country = ""
            header_parts = [p for p in (cf_city, cf_region, cf_country) if p]

            if raw_ip and lookup_geo and not is_private:
                cache_key = f"geoip_loc_{raw_ip}"
                cached_loc = cache.get(cache_key)
                if cached_loc:
                    location = cached_loc
                else:
                    try:
                        resp = requests.get(f"https://ipwho.is/{raw_ip}", timeout=1.5)
                        if resp.status_code == 200:
                            geo = resp.json() or {}
                            if geo.get("success"):
                                parts = [
                                    (geo.get("city") or "").strip(),
                                    (geo.get("region") or "").strip(),
                                    (geo.get("country") or "").strip(),
                                ]
                                resolved = ", ".join(p for p in parts if p)
                                if resolved:
                                    location = resolved
                                    cache.set(cache_key, resolved, timeout=86400)
                    except Exception:
                        pass

            if not location and header_parts:
                location = ", ".join(header_parts)
            if not location:
                location = "Unknown Location"

        return {
            "ip_address": raw_ip or "Unknown",
            "location": location[:255],
            "user_agent": user_agent,
            "timestamp": now_local,
            "timestamp_display": timestamp_display,
        }

    @classmethod
    def send_admin_password_activity_alert(
        cls,
        target_email: str,
        action_label: str,
        status: str,
        telemetry: dict,
        details: str = "",
    ) -> bool:
        """Send a security alert email to contact@surplusmarket.com (and non-dummy target admin)."""
        from django.utils.html import escape

        status_color = "#dc2626" if status == "FAILED" else ("#0a5c48" if status == "SUCCESS" else "#d97706")
        html_content = f"""
        <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; max-width: 580px; margin: 0 auto; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 12px; overflow: hidden;">
            <div style="background: #0f172a; padding: 20px 24px; color: #ffffff;">
                <h2 style="margin: 0; font-size: 18px;">Surplus Admin Security Alert</h2>
                <p style="margin: 4px 0 0 0; font-size: 13px; color: #cbd5e1;">Admin password reset / change activity detected</p>
            </div>
            <div style="padding: 24px; color: #1e293b; font-size: 14px; line-height: 1.6;">
                <p style="margin: 0 0 16px 0;">
                    <span style="display: inline-block; padding: 4px 10px; border-radius: 999px; background: {status_color}; color: #ffffff; font-size: 12px; font-weight: 700;">{escape(status)}</span>
                    &nbsp; <strong>{escape(action_label)}</strong>
                </p>
                <table style="width: 100%; border-collapse: collapse; font-size: 13.5px;">
                    <tr><td style="padding: 8px 0; color: #64748b; width: 140px; border-bottom: 1px solid #f1f5f9;">Admin Account</td><td style="padding: 8px 0; font-weight: 600; border-bottom: 1px solid #f1f5f9;">{escape(target_email)}</td></tr>
                    <tr><td style="padding: 8px 0; color: #64748b; border-bottom: 1px solid #f1f5f9;">Date &amp; Time</td><td style="padding: 8px 0; font-weight: 600; border-bottom: 1px solid #f1f5f9;">{escape(telemetry.get('timestamp_display', ''))}</td></tr>
                    <tr><td style="padding: 8px 0; color: #64748b; border-bottom: 1px solid #f1f5f9;">IP Address</td><td style="padding: 8px 0; font-family: monospace; font-weight: 600; border-bottom: 1px solid #f1f5f9;">{escape(telemetry.get('ip_address', 'Unknown'))}</td></tr>
                    <tr><td style="padding: 8px 0; color: #64748b; border-bottom: 1px solid #f1f5f9;">Location</td><td style="padding: 8px 0; font-weight: 600; border-bottom: 1px solid #f1f5f9;">{escape(telemetry.get('location', 'Unknown'))}</td></tr>
                    <tr><td style="padding: 8px 0; color: #64748b; border-bottom: 1px solid #f1f5f9;">Device / Agent</td><td style="padding: 8px 0; font-size: 12px; color: #475569; border-bottom: 1px solid #f1f5f9;">{escape(telemetry.get('user_agent') or 'Unknown')}</td></tr>
                    {f'<tr><td style="padding: 8px 0; color: #64748b;">Details</td><td style="padding: 8px 0; color: #475569;">{escape(details)}</td></tr>' if details else ''}
                </table>
            </div>
        </div>
        """
        recipients = ["contact@surplusmarket.com"]
        clean_target = (target_email or "").strip().lower()
        if (
            clean_target
            and clean_target not in {"contact@surplusmarket.com", "super@gmail.com", "mithun.coralbees@gmail.com"}
            and not clean_target.endswith("@surplus.local")
        ):
            recipients.append(clean_target)

        return cls.send_email(
            recipients,
            f"Admin Security Alert: {action_label} ({target_email})",
            html_content,
            "AdminSecurityAlert",
        )

    @classmethod
    def record_admin_password_activity(
        cls,
        request,
        email: str,
        action: str,
        status: str = "SUCCESS",
        admin_user=None,
        details: str = "",
        send_alert: bool = True,
        telemetry: dict = None,
    ):
        """
        Persist AdminPasswordActivityLog + create SuperAdmin AdminNotification + dispatch email alert
        capturing datetime, IP address, and geolocation for any password change/reset attempt.
        """
        from .models import AdminPasswordActivityLog

        info = telemetry or cls.get_request_client_telemetry(request)
        clean_email = (email or "").strip().lower() or "unknown@surplus.local"

        log_row = AdminPasswordActivityLog.objects.create(
            admin=admin_user,
            email=clean_email,
            action=action,
            status=status,
            ip_address=info["ip_address"][:64],
            location=info["location"][:255],
            user_agent=info["user_agent"][:255],
            details=(details or "")[:255],
        )

        action_labels = dict(AdminPasswordActivityLog.ACTION_CHOICES)
        action_label = action_labels.get(action, action)

        try:
            create_admin_notification(
                title=f"Admin Security: {action_label}",
                message=(
                    f"{clean_email} | {action_label} ({status}) at {info['timestamp_display']} "
                    f"| IP: {info['ip_address']} | Location: {info['location']}"
                    + (f" | {details}" if details else "")
                ),
                notification_type="SYSTEM",
                action_url="/admin/profile/",
                for_superadmins_only=True,
            )
        except Exception as exc:
            logger.warning(f"Failed creating admin security notification: {exc}")

        if send_alert:
            try:
                cls.send_admin_password_activity_alert(
                    target_email=clean_email,
                    action_label=action_label,
                    status=status,
                    telemetry=info,
                    details=details,
                )
            except Exception as exc:
                logger.warning(f"Failed sending admin password security alert email: {exc}")

        return log_row

    @classmethod
    def notify_admin_rfq_submitted(cls, buyer_info: dict, items_list: list = None, rfq=None) -> bool:
        """Notifies admin when a Request For Quote (RFQ) is submitted."""
        backend_base = cls.get_backend_url()
        rfq_id = getattr(rfq, "id", None) or (rfq.get("id") if isinstance(rfq, dict) else "") or (buyer_info.get("id") if isinstance(buyer_info, dict) else "")
        admin_review_url = f"{backend_base}/admin/rfq-requests/{rfq_id}/detail/" if rfq_id else f"{backend_base}/admin/rfq-requests/"

        ref = getattr(rfq, "reference", None) or (rfq.get("reference") if isinstance(rfq, dict) else "") or buyer_info.get("reference", "RFQ-PENDING")
        buyer_name = buyer_info.get("name") or buyer_info.get("contact_person") or getattr(rfq, "contact_person", "Valued Buyer")
        buyer_email = buyer_info.get("email") or getattr(rfq, "email", "")
        company_name = buyer_info.get("company_name") or getattr(rfq, "company_name", "")
        total_units = getattr(rfq, "total_units", None) or buyer_info.get("total_units", 0)
        estimated_value = getattr(rfq, "estimated_value", None) or buyer_info.get("estimated_value", "0.00")
        currency = getattr(rfq, "currency", "USD") or buyer_info.get("currency", "USD")

        country = getattr(rfq, "country", None) or (rfq.get("country") if isinstance(rfq, dict) else "") or buyer_info.get("country", "")
        business_location = getattr(rfq, "business_location", None) or (rfq.get("business_location") if isinstance(rfq, dict) else "") or buyer_info.get("business_location", "")
        phone = getattr(rfq, "phone", None) or (rfq.get("phone") if isinstance(rfq, dict) else "") or buyer_info.get("phone", "")

        resolved_items = items_list or (rfq.items.all() if hasattr(rfq, "items") else [])

        context = {
            "rfq": rfq,
            "ref": ref,
            "buyer_name": buyer_name,
            "buyer_email": buyer_email,
            "buyer_phone": phone,
            "company_name": company_name,
            "country": country,
            "business_location": business_location,
            "total_units": total_units,
            "estimated_value": estimated_value,
            "currency": currency,
            "items_list": resolved_items,
            "admin_review_url": admin_review_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_rfq_admin_alert.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for admin rfq alert, using fallback HTML: {e}")
            items_html = "".join([
                f"<tr><td style='padding:8px; border:1px solid #ddd;'>{getattr(it, 'title', it.get('title') if isinstance(it, dict) else str(it))}</td>"
                f"<td style='padding:8px; border:1px solid #ddd;'>{getattr(it, 'quantity', it.get('quantity') if isinstance(it, dict) else '')}</td></tr>"
                for it in resolved_items
            ])
            loc_str = f" | Location: {business_location}" if business_location else ""
            country_str = f" | Country: {country}" if country else ""
            html_content = (
                f"<h2>New RFQ Quote Request Basket</h2>"
                f"<p>Reference: <strong>{ref}</strong></p>"
                f"<p>Buyer: <strong>{buyer_name}</strong> ({buyer_email}){country_str}{loc_str}</p>"
                f"<p>Total Units: {total_units} | Value: {currency} {estimated_value}</p>"
                f"<table style='border-collapse: collapse; width: 100%;'>"
                f"<thead><tr><th style='border:1px solid #ddd; padding:8px;'>Item</th><th style='border:1px solid #ddd; padding:8px;'>Quantity</th></tr></thead>"
                f"<tbody>{items_html}</tbody>"
                f"</table>"
                f"<p><a href='{admin_review_url}'>Review in Admin Dashboard</a></p>"
            )

        admin_emails = cls.get_admin_notification_emails()
        subject = f"New Buyer RFQ Received: {ref} - {buyer_name}"
        return cls.send_email(admin_emails, subject, html_content, "RFQAdminAlert", context=context)

    @classmethod
    def notify_admin_product_submitted(cls, seller_info: dict, product) -> bool:
        """
        Notifies admin when a seller submits a product listing / enquiry for review.
        """
        backend_base = cls.get_backend_url()
        prod_id = getattr(product, "id", None) or (product.get("id") if isinstance(product, dict) else "")
        admin_review_url = f"{backend_base}/admin/enquiries/seller/{prod_id}/detail/" if prod_id else f"{backend_base}/admin/enquiries/seller/"

        product_name = (
            getattr(product, "product_name", None)
            or getattr(product, "title", None)
            or (product.get("product_name") if isinstance(product, dict) else "")
            or "Product Listing"
        )
        product_code = (
            getattr(product, "product_id", None)
            or (product.get("product_id") if isinstance(product, dict) else "")
            or (f"PRO-{prod_id}" if prod_id else "PRO-PENDING")
        )
        category_name = ""
        if hasattr(product, "category") and product.category:
            category_name = getattr(product.category, "name", str(product.category))
        elif isinstance(product, dict):
            category_name = product.get("category", "")

        quantity = getattr(product, "quantity", None) or (product.get("quantity") if isinstance(product, dict) else 0)
        currency = getattr(product, "currency", "USD") or "USD"
        liquidating_price = getattr(product, "liquidating_price", None) or (product.get("liquidating_price") if isinstance(product, dict) else None)
        msrp = getattr(product, "msrp", None) or (product.get("msrp") if isinstance(product, dict) else None)

        seller_name = seller_info.get("name") or seller_info.get("full_name") or "Seller"
        seller_email = seller_info.get("email") or ""
        seller_phone = seller_info.get("phone") or ""

        context = {
            "seller_name": seller_name,
            "seller_email": seller_email,
            "seller_phone": seller_phone,
            "product_name": product_name,
            "product_code": product_code,
            "category_name": category_name,
            "quantity": quantity,
            "currency": currency,
            "liquidating_price": liquidating_price,
            "msrp": msrp,
            "admin_review_url": admin_review_url,
            "product": product,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_admin_product_added.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for admin product alert: {e}")
            html_content = (
                f"<h2>New Product Submitted for Review</h2>"
                f"<p>Product: <strong>{product_name}</strong> ({product_code})</p>"
                f"<p>Seller: <strong>{seller_name}</strong> ({seller_email})</p>"
                f"<p>Category: {category_name} | Qty: {quantity} | Price: {currency} {liquidating_price}</p>"
                f"<p><a href='{admin_review_url}'>Review in Admin Dashboard</a></p>"
            )

        admin_emails = cls.get_admin_notification_emails()
        subject = f"New Product Submitted for Review: {product_name} [{product_code}]"
        return cls.send_email(admin_emails, subject, html_content, "AdminProductReview", context=context)

    # Backwards-compatibility alias for existing code
    notify_admin_enquiry_received = notify_admin_product_submitted

    @classmethod
    def notify_admin_multiple_products(cls, seller_info: dict, products_list: list) -> bool:
        """Notifies admin when a seller submits multiple products."""
        html_content = render_to_string(
            "FinalTemplates/partials/email_partials/email_admin_product_added.html",
            {
                "seller_name": seller_info.get("name", "Seller"),
                "seller_email": seller_info.get("email", ""),
                "product_count": len(products_list),
            },
        )
        admin_emails = cls.get_admin_notification_emails()
        return cls.send_email(admin_emails, "New Seller Products Submitted for Review", html_content, "ProductReview")

    @classmethod
    def send_product_submitted_email(
        cls,
        to_email: str,
        product,
        recipient_name: str = "Valued Seller",
        action_url: str = "",
    ) -> bool:
        """
        Sends an email confirmation to the seller when they submit a product listing.
        """
        if not to_email:
            logger.warning("send_product_submitted_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        prod_id = getattr(product, "id", None) or (product.get("id") if isinstance(product, dict) else "")
        product_name = (
            getattr(product, "product_name", None)
            or getattr(product, "title", None)
            or (product.get("product_name") if isinstance(product, dict) else "")
            or "Product Listing"
        )
        product_code = (
            getattr(product, "product_id", None)
            or (product.get("product_id") if isinstance(product, dict) else "")
            or (f"PRO-{prod_id}" if prod_id else "PRO-PENDING")
        )
        category_name = ""
        if hasattr(product, "category") and product.category:
            category_name = getattr(product.category, "name", str(product.category))
        elif isinstance(product, dict):
            category_name = product.get("category", "")

        brand = getattr(product, "brand_name", "") or (product.get("brand_name") if isinstance(product, dict) else "")
        model_no = getattr(product, "model_no", "") or (product.get("model_no") if isinstance(product, dict) else "")
        brand_model = f"{brand} ({model_no})" if brand and model_no else (brand or model_no or "")

        quantity = getattr(product, "quantity", None) or (product.get("quantity") if isinstance(product, dict) else None)
        currency = getattr(product, "currency", "USD") or "USD"
        liquidating_price = getattr(product, "liquidating_price", None) or (product.get("liquidating_price") if isinstance(product, dict) else None)
        inventory_location = getattr(product, "inventory_location", "") or (product.get("inventory_location") if isinstance(product, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "product_name": product_name,
            "product_id": product_code,
            "category_name": category_name,
            "brand_model": brand_model,
            "quantity": quantity,
            "currency": currency,
            "liquidating_price": liquidating_price,
            "inventory_location": inventory_location,
            "action_url": action_url or default_action_url,
            "product": product,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_product_submitted.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for product submitted email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Product Listing Received</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Thank you for submitting your product listing <strong>{product_name}</strong> ({product_code}). Our team is reviewing your inventory.</p>"
                f"<p><a href='{action_url or default_action_url}'>View Your Listings</a></p>"
            )

        subject = f"Product Listing Received: {product_name} [{product_code}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "ProductSubmitted", context=context)

    @classmethod
    def send_rfq_buyer_confirmation(
        cls,
        to_email: str,
        rfq,
        items_list=None,
        recipient_name: str = "Valued Buyer",
    ) -> bool:
        """
        Sends an official RFQ confirmation email to the buyer after submitting an RFQ basket.
        """
        if not to_email:
            logger.warning("send_rfq_buyer_confirmation skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        action_url = f"{frontend_base}/profile"

        ref = getattr(rfq, "reference", "") or "RFQ-PENDING"
        company_name = getattr(rfq, "company_name", "") or ""
        resolved_items = items_list if items_list is not None else (rfq.items.all() if hasattr(rfq, "items") else [])

        context = {
            "rfq": rfq,
            "items": resolved_items,
            "contact_person": recipient_name or getattr(rfq, "contact_person", "Valued Buyer"),
            "company_name": company_name,
            "action_url": action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_rfq_buyer_confirmation.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for rfq buyer confirmation email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Surplus Market RFQ Confirmation</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Your quotation request <strong>{ref}</strong> has been received. Our team will review your requirements.</p>"
                f"<p><a href='{action_url}'>View Profile & RFQs</a></p>"
            )

        subject = f"Official RFQ Confirmation [{ref}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "RFQBuyerConfirm", context=context)

    @classmethod
    def send_rfq_status_update_email(
        cls,
        rfq,
        to_email: str = None,
        recipient_name: str = None,
    ) -> bool:
        """
        Sends an official RFQ quotation status update email to the buyer whenever the status
        changes (e.g. QUOTED, ACCEPTED, DECLINED, CLOSED, PENDING).
        """
        target_email = to_email or getattr(rfq, "email", "") or (rfq.buyer.email if getattr(rfq, "buyer", None) else "")
        if not target_email:
            logger.warning("send_rfq_status_update_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        action_url = f"{frontend_base}/profile"

        ref = getattr(rfq, "reference", "") or "RFQ-PENDING"
        company_name = getattr(rfq, "company_name", "") or ""
        status_val = (getattr(rfq, "status", "") or "PENDING").upper()
        status_display = getattr(rfq, "get_status_display", lambda: status_val)()

        name = recipient_name or getattr(rfq, "contact_person", "") or (rfq.buyer.full_name if getattr(rfq, "buyer", None) else "") or "Valued Buyer"

        # Dynamic branding, message, and subject per quotation status
        if status_val == "QUOTED":
            header_gradient = "linear-gradient(135deg, #0891b2, #06b6d4)"
            status_color = "#0891b2"
            status_badge_bg = "rgba(8, 145, 178, 0.15)"
            status_message = "A formal commercial quotation / proforma has been prepared and issued for your RFQ request. Please review the proforma amount, commercial terms, and line items below."
            subject = f"Proforma Quotation Issued: RFQ [{ref}] - Surplus Market"
        elif status_val == "ACCEPTED":
            header_gradient = "linear-gradient(135deg, #059669, #10b981)"
            status_color = "#059669"
            status_badge_bg = "rgba(5, 150, 105, 0.15)"
            status_message = "Your quotation order has been accepted. Our commercial fulfillment desk will coordinate payment confirmation and logistics handover with you."
            subject = f"Quotation Accepted: RFQ [{ref}] - Surplus Market"
        elif status_val == "DECLINED":
            header_gradient = "linear-gradient(135deg, #dc2626, #ef4444)"
            status_color = "#dc2626"
            status_badge_bg = "rgba(220, 38, 38, 0.12)"
            status_message = "We regret to inform you that your RFQ could not be accepted at the requested terms at this time. Please see the notes below or explore other wholesale inventory on our catalog."
            subject = f"Quotation Declined: RFQ [{ref}] - Surplus Market"
        elif status_val == "CLOSED":
            header_gradient = "linear-gradient(135deg, #475569, #64748b)"
            status_color = "#475569"
            status_badge_bg = "rgba(71, 85, 105, 0.15)"
            status_message = "This quotation enquiry has been closed. If you require further assistance or wish to submit a new inquiry, please visit our platform or contact support."
            subject = f"Quotation Closed: RFQ [{ref}] - Surplus Market"
        else:  # PENDING
            header_gradient = "linear-gradient(135deg, #d97706, #f59e0b)"
            status_color = "#d97706"
            status_badge_bg = "rgba(217, 119, 6, 0.15)"
            status_message = "Your quotation request is currently under commercial review by our sourcing desk. We are verifying availability and pricing."
            subject = f"Under Review: RFQ [{ref}] - Surplus Market"

        items = list(rfq.items.all()) if hasattr(rfq, "items") else []
        has_target = any(bool(getattr(it, "target_price", None)) for it in items)

        proforma_amt = None
        if getattr(rfq, "proforma_amount", None):
            try:
                proforma_amt = f"{float(rfq.proforma_amount):,.2f}"
            except (ValueError, TypeError):
                proforma_amt = str(rfq.proforma_amount)

        context = {
            "rfq": rfq,
            "ref": ref,
            "status": status_val,
            "status_display": status_display,
            "status_message": status_message,
            "header_gradient": header_gradient,
            "status_color": status_color,
            "status_badge_bg": status_badge_bg,
            "contact_person": name,
            "company_name": company_name,
            "total_units": getattr(rfq, "total_units", 0),
            "estimated_value": getattr(rfq, "estimated_value", "0.00"),
            "currency": getattr(rfq, "currency", "USD"),
            "proforma_amount": proforma_amt,
            "admin_notes": getattr(rfq, "admin_notes", ""),
            "items": items,
            "has_target_price": has_target,
            "action_url": action_url,
            "subject": subject,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_rfq_status_update.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for rfq status update email, using fallback HTML: {e}")
            proforma_line = f"<p><strong>Proforma Amount:</strong> {getattr(rfq, 'currency', 'USD')} {proforma_amt}</p>" if proforma_amt else ""
            notes_line = f"<p><strong>Notes:</strong> {rfq.admin_notes}</p>" if getattr(rfq, "admin_notes", None) else ""
            html_content = (
                f"<h2>RFQ Status Update: {status_display}</h2>"
                f"<p>Hello {name},</p>"
                f"<p>{status_message}</p>"
                f"<p>Reference: <strong>{ref}</strong></p>"
                f"{proforma_line}"
                f"{notes_line}"
                f"<p><a href='{action_url}'>View RFQ Details in Profile</a></p>"
            )

        return cls.send_email(target_email, subject, html_content, "RFQStatusUpdate", context=context)

    @classmethod
    def send_product_approved_email(
        cls,
        to_email: str,
        product,
        recipient_name: str = "Valued Seller",
        action_url: str = "",
        is_profile_complete: bool = True,
        profile_completion_percentage: int = 100,
        missing_fields_labels: list = None,
        profile_url: str = "",
    ) -> bool:
        """
        Sends an email notification to the user when their product listing is approved.
        Includes profile completion percentage alert if vendor profile is incomplete.
        """
        if not to_email:
            logger.warning("send_product_approved_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"
        profile_link = profile_url or f"{frontend_base}/profile"

        # Resolve product attributes safely from model instance or dict
        product_name = (
            getattr(product, "product_name", None)
            or getattr(product, "title", None)
            or (product.get("product_name") if isinstance(product, dict) else "")
            or "Product Listing"
        )
        product_id = (
            getattr(product, "product_code", None)
            or getattr(product, "product_id", None)
            or getattr(product, "sku", None)
            or (product.get("product_code") or product.get("product_id") if isinstance(product, dict) else "")
            or ""
        )
        category_name = ""
        if hasattr(product, "category") and product.category:
            category_name = getattr(product.category, "name", "")
        elif isinstance(product, dict):
            category_name = product.get("category") or ""

        brand = getattr(product, "brand_name", None) or getattr(product, "brand", "") or (product.get("brand_name") if isinstance(product, dict) else "")
        model_no = getattr(product, "model_no", None) or (product.get("model_no") if isinstance(product, dict) else "")
        quantity = getattr(product, "quantity", None) or getattr(product, "stock_quantity", "") or (product.get("quantity") if isinstance(product, dict) else "")
        price = getattr(product, "liquidating_price", None) or getattr(product, "current_price", None) or getattr(product, "price", "") or (product.get("liquidating_price") if isinstance(product, dict) else "")
        currency = getattr(product, "currency", "USD") or "USD"
        inventory_location = getattr(product, "inventory_location", "") or (product.get("inventory_location") if isinstance(product, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "product_name": product_name,
            "product_id": product_id,
            "category_name": category_name,
            "brand": brand,
            "model_no": model_no,
            "quantity": quantity,
            "price": price,
            "currency": currency,
            "inventory_location": inventory_location,
            "action_url": action_url or default_action_url,
            "profile_url": profile_link,
            "is_profile_complete": is_profile_complete,
            "profile_completion_percentage": profile_completion_percentage,
            "missing_fields_labels": missing_fields_labels or [],
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_product_approved.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for approved email, using fallback HTML: {e}")
            if not is_profile_complete:
                missing_str = f"<p><strong>Missing details:</strong> {', '.join(missing_fields_labels or [])}</p>" if missing_fields_labels else ""
                html_content = (
                    f"<h2>Your Listing Has Been Approved!</h2>"
                    f"<p>Hello {recipient_name},</p>"
                    f"<p>Your product <strong>{product_name}</strong> ({product_id}) has been approved by admin review.</p>"
                    f"<div style='background-color:#fffbeb;border:1px solid #fde68a;padding:12px;border-radius:6px;'>"
                    f"<p style='color:#92400e;margin:0;'><strong>Action Required: Profile Incomplete ({profile_completion_percentage}%)</strong></p>"
                    f"<p style='color:#b45309;'>To list your product for public visibility, you must complete all your user profile details.</p>"
                    f"{missing_str}"
                    f"<p><a href='{profile_link}' style='color:#d97706;font-weight:bold;'>Complete your profile to publish</a></p>"
                    f"</div>"
                )
            else:
                html_content = (
                    f"<h2>Your Listing Has Been Approved!</h2>"
                    f"<p>Hello {recipient_name},</p>"
                    f"<p>Your product <strong>{product_name}</strong> ({product_id}) has been approved and is now live on Surplus Market.</p>"
                    f"<p><a href='{action_url or default_action_url}'>View your listing</a></p>"
                )

        subject = f"Listing Approved: {product_name} [{product_id or 'PRO'}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "ProductApproved", context=context)

    @classmethod
    def send_product_declined_email(
        cls,
        to_email: str,
        product,
        recipient_name: str = "Valued Seller",
        reason: str = "",
        action_url: str = ""
    ) -> bool:
        """
        Sends an email notification to the user when their product listing is declined.
        """
        if not to_email:
            logger.warning("send_product_declined_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        product_name = (
            getattr(product, "product_name", None)
            or getattr(product, "title", None)
            or (product.get("product_name") if isinstance(product, dict) else "")
            or "Product Listing"
        )
        product_id = (
            getattr(product, "product_code", None)
            or getattr(product, "product_id", None)
            or getattr(product, "sku", None)
            or (product.get("product_code") or product.get("product_id") if isinstance(product, dict) else "")
            or ""
        )
        category_name = ""
        if hasattr(product, "category") and product.category:
            category_name = getattr(product.category, "name", "")
        elif isinstance(product, dict):
            category_name = product.get("category") or ""

        brand = getattr(product, "brand_name", None) or getattr(product, "brand", "") or (product.get("brand_name") if isinstance(product, dict) else "")
        model_no = getattr(product, "model_no", None) or (product.get("model_no") if isinstance(product, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "product_name": product_name,
            "product_id": product_id,
            "category_name": category_name,
            "brand": brand,
            "model_no": model_no,
            "reason": reason or "",
            "action_url": action_url or default_action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_product_declined.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for declined email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Product Listing Review Notice</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Your product listing <strong>{product_name}</strong> ({product_id}) could not be approved at this time.</p>"
                f"<p>{reason or 'Please review your listing specifications and resubmit.'}</p>"
                f"<p><a href='{action_url or default_action_url}'>Review your listing</a></p>"
            )

        subject = f"Listing Update: {product_name} [{product_id or 'PRO'}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "ProductDeclined", context=context)

    @classmethod
    def send_product_correction_email(
        cls,
        to_email: str,
        product,
        recipient_name: str = "Valued Seller",
        reason: str = "",
        suggestion: str = "",
        action_url: str = ""
    ) -> bool:
        """
        Sends an email notification to the seller requesting corrections for their product listing.
        """
        if not to_email:
            logger.warning("send_product_correction_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        product_name = (
            getattr(product, "product_name", None)
            or getattr(product, "title", None)
            or (product.get("product_name") if isinstance(product, dict) else "")
            or "Product Listing"
        )
        product_id = (
            getattr(product, "product_code", None)
            or getattr(product, "product_id", None)
            or getattr(product, "sku", None)
            or (product.get("product_code") or product.get("product_id") if isinstance(product, dict) else "")
            or ""
        )
        category_name = ""
        if hasattr(product, "category") and product.category:
            category_name = getattr(product.category, "name", "")
        elif isinstance(product, dict):
            category_name = product.get("category") or ""

        brand = getattr(product, "brand_name", None) or getattr(product, "brand", "") or (product.get("brand_name") if isinstance(product, dict) else "")
        model_no = getattr(product, "model_no", None) or (product.get("model_no") if isinstance(product, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "product_name": product_name,
            "product_id": product_id,
            "category_name": category_name,
            "brand": brand,
            "model_no": model_no,
            "reason": reason or "",
            "suggestion": suggestion or "",
            "action_url": action_url or default_action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_product_correction.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for product correction email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Product Listing Correction Requested</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Your product listing <strong>{product_name}</strong> ({product_id}) requires some corrections before it can be approved.</p>"
                f"<p><strong>Reason:</strong> {reason or 'Please review your listing specifications and resubmit.'}</p>"
                + (f"<p><strong>Suggestion:</strong> {suggestion}</p>" if suggestion else "")
                + f"<p><a href='{action_url or default_action_url}'>Review and correct your listing in your profile</a></p>"
            )

        subject = f"Action Required: Correction Needed for {product_name} [{product_id or 'PRO'}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "ProductCorrection", context=context)

    @classmethod
    def send_lot_submitted_email(
        cls,
        to_email: str,
        lot,
        recipient_name: str = "Valued Seller",
        action_url: str = ""
    ) -> bool:
        """
        Sends an email confirmation to the vendor when their bulk lot listing is submitted and under review.
        """
        if not to_email:
            logger.warning("send_lot_submitted_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        lot_title = (
            getattr(lot, "title", None)
            or (lot.get("title") if isinstance(lot, dict) else "")
            or "Bulk Lot Listing"
        )
        lot_number = (
            getattr(lot, "lot_number", None)
            or getattr(lot, "batch_id", None)
            or (lot.get("lot_number") if isinstance(lot, dict) else "")
            or "LOT-PENDING"
        )
        distinct_skus = getattr(lot, "number_of_distinct_skus", None) or (lot.get("number_of_distinct_skus") if isinstance(lot, dict) else None)
        total_units = getattr(lot, "total_units_quantity", None) or (lot.get("total_units_quantity") if isinstance(lot, dict) else None)
        ask_price = getattr(lot, "ask_price_surplus_payout", None) or (lot.get("ask_price_surplus_payout") if isinstance(lot, dict) else None)
        msrp = getattr(lot, "total_est_retail_value_msrp", None) or (lot.get("total_est_retail_value_msrp") if isinstance(lot, dict) else None)
        currency = getattr(lot, "currency", "USD") or "USD"
        inventory_location = getattr(lot, "inventory_location", "") or (lot.get("inventory_location") if isinstance(lot, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "lot_title": lot_title,
            "lot_number": lot_number,
            "distinct_skus": distinct_skus,
            "total_units": total_units,
            "ask_price": ask_price,
            "msrp": msrp,
            "currency": currency,
            "inventory_location": inventory_location,
            "action_url": action_url or default_action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_lot_submitted.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for lot submitted email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Lot Listing Received</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Thank you for submitting your lot listing <strong>{lot_title}</strong> ({lot_number}). Our team is reviewing your inventory.</p>"
                f"<p><a href='{action_url or default_action_url}'>View Your Listings</a></p>"
            )

        subject = f"Lot Listing Received: {lot_title} [{lot_number}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "LotSubmitted", context=context)

    @classmethod
    def notify_admin_lot_submitted(cls, seller_info: dict, lot) -> bool:
        """
        Notifies admin when a seller submits a bulk lot listing for review.
        """
        backend_base = cls.get_backend_url()
        lot_id = getattr(lot, "id", None) or (lot.get("id") if isinstance(lot, dict) else "")
        admin_review_url = f"{backend_base}/admin/enquiries/lots/{lot_id}/detail/" if lot_id else f"{backend_base}/admin/enquiries/lots/"

        lot_title = (
            getattr(lot, "title", None)
            or (lot.get("title") if isinstance(lot, dict) else "")
            or "Bulk Lot Listing"
        )
        lot_number = (
            getattr(lot, "lot_number", None)
            or getattr(lot, "batch_id", None)
            or (lot.get("lot_number") if isinstance(lot, dict) else "")
            or "LOT-PENDING"
        )
        distinct_skus = getattr(lot, "number_of_distinct_skus", None) or (lot.get("number_of_distinct_skus") if isinstance(lot, dict) else None)
        total_units = getattr(lot, "total_units_quantity", None) or (lot.get("total_units_quantity") if isinstance(lot, dict) else None)
        ask_price = getattr(lot, "ask_price_surplus_payout", None) or (lot.get("ask_price_surplus_payout") if isinstance(lot, dict) else None)
        msrp = getattr(lot, "total_est_retail_value_msrp", None) or (lot.get("total_est_retail_value_msrp") if isinstance(lot, dict) else None)
        currency = getattr(lot, "currency", "USD") or "USD"
        inventory_location = getattr(lot, "inventory_location", "") or (lot.get("inventory_location") if isinstance(lot, dict) else "")

        seller_name = seller_info.get("name") or seller_info.get("full_name") or "Seller"
        seller_email = seller_info.get("email") or ""

        context = {
            "seller_name": seller_name,
            "seller_email": seller_email,
            "lot_title": lot_title,
            "lot_number": lot_number,
            "distinct_skus": distinct_skus,
            "total_units": total_units,
            "ask_price": ask_price,
            "msrp": msrp,
            "currency": currency,
            "inventory_location": inventory_location,
            "admin_review_url": admin_review_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_admin_lot_added.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for admin lot added email, using fallback HTML: {e}")
            html_content = (
                f"<h2>New Lot Submitted for Review</h2>"
                f"<p>Seller: <strong>{seller_name}</strong> ({seller_email})</p>"
                f"<p>Lot: <strong>{lot_title}</strong> ({lot_number})</p>"
                f"<p><a href='{admin_review_url}'>Review in Admin Dashboard</a></p>"
            )

        admin_emails = cls.get_admin_notification_emails()
        subject = f"New Lot Submitted for Review: {lot_title} [{lot_number}]"
        return cls.send_email(admin_emails, subject, html_content, "AdminLotReview", context=context)

    @classmethod
    def send_lot_approved_email(
        cls,
        to_email: str,
        lot,
        recipient_name: str = "Valued Seller",
        action_url: str = "",
        is_profile_complete: bool = True,
        profile_completion_percentage: int = 100,
        missing_fields_labels: list = None,
        profile_url: str = "",
    ) -> bool:
        """
        Sends an email notification to the vendor when their lot listing is approved.
        Includes profile completion alert if vendor profile is incomplete.
        """
        if not to_email:
            logger.warning("send_lot_approved_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"
        profile_link = profile_url or f"{frontend_base}/profile"

        lot_title = (
            getattr(lot, "title", None)
            or (lot.get("title") if isinstance(lot, dict) else "")
            or "Bulk Lot Listing"
        )
        lot_number = (
            getattr(lot, "lot_number", None)
            or getattr(lot, "batch_id", None)
            or (lot.get("lot_number") if isinstance(lot, dict) else "")
            or "LOT-APPROVED"
        )
        distinct_skus = getattr(lot, "number_of_distinct_skus", None) or (lot.get("number_of_distinct_skus") if isinstance(lot, dict) else None)
        total_units = getattr(lot, "total_units_quantity", None) or (lot.get("total_units_quantity") if isinstance(lot, dict) else None)
        ask_price = getattr(lot, "ask_price_surplus_payout", None) or (lot.get("ask_price_surplus_payout") if isinstance(lot, dict) else None)
        msrp = getattr(lot, "total_est_retail_value_msrp", None) or (lot.get("total_est_retail_value_msrp") if isinstance(lot, dict) else None)
        currency = getattr(lot, "currency", "USD") or "USD"
        inventory_location = getattr(lot, "inventory_location", "") or (lot.get("inventory_location") if isinstance(lot, dict) else "")

        context = {
            "user_name": recipient_name or "Valued Seller",
            "lot_title": lot_title,
            "lot_number": lot_number,
            "distinct_skus": distinct_skus,
            "total_units": total_units,
            "ask_price": ask_price,
            "msrp": msrp,
            "currency": currency,
            "inventory_location": inventory_location,
            "action_url": action_url or default_action_url,
            "profile_url": profile_link,
            "is_profile_complete": is_profile_complete,
            "profile_completion_percentage": profile_completion_percentage,
            "missing_fields_labels": missing_fields_labels or [],
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_lot_approved.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for approved lot email, using fallback HTML: {e}")
            if not is_profile_complete:
                missing_str = f"<p><strong>Missing details:</strong> {', '.join(missing_fields_labels or [])}</p>" if missing_fields_labels else ""
                html_content = (
                    f"<h2>Your Lot Listing Has Been Approved!</h2>"
                    f"<p>Hello {recipient_name},</p>"
                    f"<p>Your bulk lot <strong>{lot_title}</strong> ({lot_number}) has been approved by admin review.</p>"
                    f"<div style='background-color:#fffbeb;border:1px solid #fde68a;padding:12px;border-radius:6px;'>"
                    f"<p style='color:#92400e;margin:0;'><strong>Action Required: Profile Incomplete ({profile_completion_percentage}%)</strong></p>"
                    f"<p style='color:#b45309;'>To list your lot for public visibility, you must complete all your user profile details.</p>"
                    f"{missing_str}"
                    f"<p><a href='{profile_link}' style='color:#d97706;font-weight:bold;'>Complete your profile to publish</a></p>"
                    f"</div>"
                )
            else:
                html_content = (
                    f"<h2>Your Lot Listing Has Been Approved!</h2>"
                    f"<p>Hello {recipient_name},</p>"
                    f"<p>Your bulk lot <strong>{lot_title}</strong> ({lot_number}) has been approved and is now live on Surplus Market.</p>"
                    f"<p><a href='{action_url or default_action_url}'>View your lot listing</a></p>"
                )

        subject = f"Lot Approved: {lot_title} [{lot_number}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "LotApproved", context=context)

    @classmethod
    def send_lot_declined_email(
        cls,
        to_email: str,
        lot,
        recipient_name: str = "Valued Seller",
        reason: str = "",
        action_url: str = ""
    ) -> bool:
        """
        Sends an email notification to the vendor when their lot listing is declined.
        """
        if not to_email:
            logger.warning("send_lot_declined_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        lot_title = (
            getattr(lot, "title", None)
            or (lot.get("title") if isinstance(lot, dict) else "")
            or "Bulk Lot Listing"
        )
        lot_number = (
            getattr(lot, "lot_number", None)
            or getattr(lot, "batch_id", None)
            or (lot.get("lot_number") if isinstance(lot, dict) else "")
            or "LOT-DECLINED"
        )
        distinct_skus = (
            getattr(lot, "number_of_distinct_skus", None)
            or (lot.get("number_of_distinct_skus") if isinstance(lot, dict) else None)
            or (lot.raw_data.get("number_of_distinct_skus") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
        )
        total_units = (
            getattr(lot, "total_units_quantity", None)
            or (lot.get("total_units_quantity") if isinstance(lot, dict) else None)
            or (lot.raw_data.get("total_units_quantity") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
            or (lot.raw_data.get("total_quantity") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
        )
        currency = getattr(lot, "currency", "USD") or "USD"

        context = {
            "user_name": recipient_name or "Valued Seller",
            "lot_title": lot_title,
            "lot_number": lot_number,
            "distinct_skus": distinct_skus,
            "total_units": total_units,
            "currency": currency,
            "reason": reason or "",
            "action_url": action_url or default_action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_lot_declined.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for declined lot email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Lot Listing Review Notice</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Your bulk lot listing <strong>{lot_title}</strong> ({lot_number}) could not be approved at this time.</p>"
                f"<p>{reason or 'Please review your lot manifest and resubmit.'}</p>"
                f"<p><a href='{action_url or default_action_url}'>Review your listing</a></p>"
            )

        subject = f"Lot Listing Update: {lot_title} [{lot_number}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "LotDeclined", context=context)

    @classmethod
    def send_lot_correction_email(
        cls,
        to_email: str,
        lot,
        recipient_name: str = "Valued Seller",
        reason: str = "",
        suggestion: str = "",
        action_url: str = ""
    ) -> bool:
        """
        Sends an email notification to the vendor requesting corrections for their bulk lot listing.
        """
        if not to_email:
            logger.warning("send_lot_correction_email skipped: recipient email is missing.")
            return False

        frontend_base = cls.get_frontend_url()
        default_action_url = f"{frontend_base}/profile"

        lot_title = (
            getattr(lot, "title", None)
            or (lot.get("title") if isinstance(lot, dict) else "")
            or "Bulk Lot Listing"
        )
        lot_number = (
            getattr(lot, "lot_number", None)
            or getattr(lot, "batch_id", None)
            or (lot.get("lot_number") if isinstance(lot, dict) else "")
            or "LOT"
        )
        distinct_skus = (
            getattr(lot, "number_of_distinct_skus", None)
            or (lot.get("number_of_distinct_skus") if isinstance(lot, dict) else None)
            or (lot.raw_data.get("number_of_distinct_skus") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
        )
        total_units = (
            getattr(lot, "total_units_quantity", None)
            or (lot.get("total_units_quantity") if isinstance(lot, dict) else None)
            or (lot.raw_data.get("total_units_quantity") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
            or (lot.raw_data.get("total_quantity") if hasattr(lot, "raw_data") and isinstance(lot.raw_data, dict) else None)
        )
        currency = getattr(lot, "currency", "USD") or "USD"

        context = {
            "user_name": recipient_name or "Valued Seller",
            "lot_title": lot_title,
            "lot_number": lot_number,
            "distinct_skus": distinct_skus,
            "total_units": total_units,
            "currency": currency,
            "reason": reason or "",
            "suggestion": suggestion or "",
            "action_url": action_url or default_action_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_lot_correction.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for lot correction email, using fallback HTML: {e}")
            html_content = (
                f"<h2>Bulk Lot Listing Correction Requested</h2>"
                f"<p>Hello {recipient_name},</p>"
                f"<p>Your bulk lot listing <strong>{lot_title}</strong> ({lot_number}) requires some corrections before it can be approved.</p>"
                f"<p><strong>Reason:</strong> {reason or 'Please review your lot manifest and resubmit.'}</p>"
                + (f"<p><strong>Suggestion:</strong> {suggestion}</p>" if suggestion else "")
                + f"<p><a href='{action_url or default_action_url}'>Review and correct your lot in your profile</a></p>"
            )

        subject = f"Action Required: Correction Needed for Lot {lot_title} [{lot_number}] - Surplus Market"
        return cls.send_email(to_email, subject, html_content, "LotCorrection", context=context)

    @classmethod
    def email_linsting_confirm(cls, seller_email: str, product_title: str) -> bool:
        """Legacy helper for listing confirmation."""
        return cls.send_product_approved_email(
            to_email=seller_email,
            product={"product_name": product_title},
            recipient_name="Valued Seller"
        )

    @classmethod
    def get_admin_notification_emails(cls) -> list:
        """
        Resolves list of target email addresses for admin alerts.
        STRICT USER DIRECTIVE: Admin notification emails must ONLY be sent to contact@surplusmarket.com.
        No other email addresses (such as super@gmail.com, DB admin emails, etc.) are allowed under any circumstances.
        """
        return ["contact@surplusmarket.com"]

    @classmethod
    def get_admin_notification_email(cls) -> str:
        """Resolves primary target email for admin alerts. Strictly contact@surplusmarket.com."""
        return "contact@surplusmarket.com"

    @classmethod
    def send_contact_us_emails(cls, enquiry) -> dict:
        """
        Sends admin alert email and user confirmation email for a ContactUsEnquiry.
        Accepts model instance or dictionary.
        """
        full_name = getattr(enquiry, "full_name", None) or (enquiry.get("full_name") if isinstance(enquiry, dict) else "") or "Valued Customer"
        email = getattr(enquiry, "email", None) or (enquiry.get("email") if isinstance(enquiry, dict) else "")
        phone = (
            getattr(enquiry, "phone", None)
            or getattr(enquiry, "display_phone", None)
            or (enquiry.get("phone") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile_number") if isinstance(enquiry, dict) else None)
            or (enquiry.get("contactNo") if isinstance(enquiry, dict) else None)
            or ""
        )
        if not phone:
            raw_text = str(getattr(enquiry, "raw_message", None) or (enquiry.get("raw_message") if isinstance(enquiry, dict) else "") or getattr(enquiry, "notes", None) or "")
            import re
            m = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", raw_text, re.IGNORECASE)
            if m:
                phone = m.group(1).strip()
        enquiry_type = getattr(enquiry, "enquiry_type", None) or (enquiry.get("enquiry_type") if isinstance(enquiry, dict) else "") or "General Inquiry"
        message = getattr(enquiry, "message", None) or (enquiry.get("message") if isinstance(enquiry, dict) else "")
        enquiry_id = getattr(enquiry, "id", None) or (enquiry.get("id") if isinstance(enquiry, dict) else "")

        backend_base = cls.get_backend_url()
        admin_url = f"{backend_base}/admin/enquiries/contact-us/"
        admin_emails = cls.get_admin_notification_emails()

        context = {
            "enquiry": enquiry,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "enquiry_type": enquiry_type,
            "message": message,
            "enquiry_id": enquiry_id,
            "admin_url": admin_url,
        }

        results = {"admin_email": False, "user_email": False}

        # 1. Admin Alert Email (sent to all active admins)
        try:
            admin_html = render_to_string(
                "FinalTemplates/partials/email_partials/email_contact_us_admin_alert.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for contact us admin alert email, using fallback HTML: {e}")
            admin_html = (
                f"<h2>New Contact Enquiry Received</h2>"
                f"<p><strong>Name:</strong> {full_name}</p>"
                f"<p><strong>Email:</strong> {email}</p>"
                f"<p><strong>Phone:</strong> {phone}</p>"
                f"<p><strong>Type:</strong> {enquiry_type}</p>"
                f"<p><strong>Message:</strong></p><blockquote>{message}</blockquote>"
                f"<p><a href='{admin_url}'>View in Admin Dashboard</a></p>"
            )

        if str(enquiry_type).strip().lower() == "newsletter subscription":
            admin_subject = f"New Newsletter Subscription: {email}"
            user_subject = "Welcome to Surplus Market Newsletter!"
        else:
            admin_subject = f"New Contact Enquiry from {full_name} [{enquiry_type}]"
            user_subject = f"We have received your enquiry - Surplus Market [Ref #{enquiry_id or 'General'}]"

        results["admin_email"] = cls.send_email(admin_emails, admin_subject, admin_html, "ContactAdminAlert", context=context)

        # 2. User Confirmation Email
        if email:
            try:
                user_html = render_to_string(
                    "FinalTemplates/partials/email_partials/email_contact_us_user_confirmation.html",
                    context
                )
            except Exception as e:
                logger.warning(f"Template rendering failed for contact us user confirmation email, using fallback HTML: {e}")
                if str(enquiry_type).strip().lower() == "newsletter subscription":
                    user_html = (
                        f"<h2>Welcome to Surplus Market Newsletter!</h2>"
                        f"<p>Hello {full_name},</p>"
                        f"<p>Thank you for subscribing to the Surplus Market Newsletter! You'll now receive timely updates on exclusive surplus inventory and wholesale lots.</p>"
                    )
                else:
                    user_html = (
                        f"<h2>Thank You for Contacting Surplus Market</h2>"
                        f"<p>Hello {full_name},</p>"
                        f"<p>We have received your enquiry regarding {enquiry_type}. Our support team will review it and reply within 24 to 48 business hours.</p>"
                        f"<p><strong>Your Message:</strong></p><blockquote>{message}</blockquote>"
                    )

            results["user_email"] = cls.send_email(email, user_subject, user_html, "ContactUserConfirm", context=context)

        return results

    @classmethod
    def send_partnership_emails(cls, enquiry) -> dict:
        """
        Sends admin alert email and partner confirmation email for a PartnershipEnquiry.
        Accepts model instance or dictionary.
        """
        name = getattr(enquiry, "name", None) or (enquiry.get("name") if isinstance(enquiry, dict) else "") or "Prospective Partner"
        email = getattr(enquiry, "email", None) or (enquiry.get("email") if isinstance(enquiry, dict) else "")
        phone = getattr(enquiry, "phone", None) or (enquiry.get("phone") if isinstance(enquiry, dict) else "") or (enquiry.get("mobile_number") if isinstance(enquiry, dict) else "")
        business_location = getattr(enquiry, "business_location", None) or (enquiry.get("business_location") if isinstance(enquiry, dict) else "")
        partnership_interest = getattr(enquiry, "partnership_interest", None) or (enquiry.get("partnership_interest") if isinstance(enquiry, dict) else "") or "Strategic Partnership"
        subject_text = getattr(enquiry, "subject", None) or (enquiry.get("subject") if isinstance(enquiry, dict) else "")
        collaboration_details = getattr(enquiry, "collaboration_details", None) or (enquiry.get("collaboration_details") if isinstance(enquiry, dict) else "")
        enquiry_id = getattr(enquiry, "id", None) or (enquiry.get("id") if isinstance(enquiry, dict) else "")

        backend_base = cls.get_backend_url()
        admin_url = f"{backend_base}/admin/enquiries/partnership/"
        admin_emails = cls.get_admin_notification_emails()

        context = {
            "enquiry": enquiry,
            "name": name,
            "email": email,
            "phone": phone,
            "business_location": business_location,
            "partnership_interest": partnership_interest,
            "subject": subject_text,
            "collaboration_details": collaboration_details,
            "enquiry_id": enquiry_id,
            "admin_url": admin_url,
        }

        results = {"admin_email": False, "user_email": False}

        # 1. Admin Alert Email (sent to all active admins)
        try:
            admin_html = render_to_string(
                "FinalTemplates/partials/email_partials/email_partnership_admin_alert.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for partnership admin alert email, using fallback HTML: {e}")
            admin_html = (
                f"<h2>New Partnership Proposal Received</h2>"
                f"<p><strong>Partner Name:</strong> {name}</p>"
                f"<p><strong>Email:</strong> {email}</p>"
                f"<p><strong>Phone:</strong> {phone or 'Not Provided'}</p>"
                f"<p><strong>Location:</strong> {business_location}</p>"
                f"<p><strong>Interest:</strong> {partnership_interest}</p>"
                f"<p><strong>Subject:</strong> {subject_text}</p>"
                f"<p><strong>Collaboration Details:</strong></p><blockquote>{collaboration_details}</blockquote>"
                f"<p><a href='{admin_url}'>Review in Admin Dashboard</a></p>"
            )

        admin_subject = f"New Partnership Proposal from {name} [{partnership_interest}]"
        results["admin_email"] = cls.send_email(admin_emails, admin_subject, admin_html, "PartnershipAdminAlert", context=context)

        # 2. Partner/User Confirmation Email
        if email:
            try:
                user_html = render_to_string(
                    "FinalTemplates/partials/email_partials/email_partnership_user_confirmation.html",
                    context
                )
            except Exception as e:
                logger.warning(f"Template rendering failed for partnership user confirmation email, using fallback HTML: {e}")
                user_html = (
                    f"<h2>Partnership Proposal Received</h2>"
                    f"<p>Hello {name},</p>"
                    f"<p>Thank you for reaching out regarding a partnership with Surplus Market. Our Business Development team is reviewing your proposal and will be in touch shortly.</p>"
                )

            user_subject = f"Thank You for Reaching Out - Surplus Market Partnership [#{enquiry_id or 'General'}]"
            results["user_email"] = cls.send_email(email, user_subject, user_html, "PartnershipUserConfirm", context=context)

        return results

    @classmethod
    def send_sourcing_enquiry_emails(cls, enquiry) -> dict:
        """
        Sends admin alert email (strictly to contact@surplusmarket.com)
        and confirmation email to the buyer for a SourcingEnquiry.
        Accepts model instance or dictionary.
        """
        full_name = getattr(enquiry, "full_name", None) or (enquiry.get("full_name") if isinstance(enquiry, dict) else "") or "Valued Buyer"
        email = getattr(enquiry, "email", None) or (enquiry.get("email") if isinstance(enquiry, dict) else "")
        phone = (
            getattr(enquiry, "phone", None)
            or getattr(enquiry, "display_phone", None)
            or (enquiry.get("phone") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile_number") if isinstance(enquiry, dict) else None)
            or (enquiry.get("contactNo") if isinstance(enquiry, dict) else None)
            or ""
        )
        if not phone:
            raw_text = str(getattr(enquiry, "raw_message", None) or (enquiry.get("raw_message") if isinstance(enquiry, dict) else "") or getattr(enquiry, "notes", None) or "")
            import re
            m = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", raw_text, re.IGNORECASE)
            if m:
                phone = m.group(1).strip()
        item_name = getattr(enquiry, "item_name", None) or (enquiry.get("item_name") if isinstance(enquiry, dict) else "") or "Custom Sourcing Request"
        quantity = getattr(enquiry, "quantity", None) or (enquiry.get("quantity") if isinstance(enquiry, dict) else "") or "1"
        target_price = getattr(enquiry, "target_price", None) or (enquiry.get("target_price") if isinstance(enquiry, dict) else "")
        notes = getattr(enquiry, "notes", None) or (enquiry.get("notes") if isinstance(enquiry, dict) else "")
        search_query = getattr(enquiry, "search_query", None) or (enquiry.get("search_query") if isinstance(enquiry, dict) else "")
        enquiry_id = getattr(enquiry, "id", None) or (enquiry.get("id") if isinstance(enquiry, dict) else "")

        backend_base = cls.get_backend_url()
        admin_url = f"{backend_base}/admin/enquiries/sourcing/"
        admin_emails = cls.get_admin_notification_emails()

        phone_clean = "".join(c for c in str(phone) if c.isdigit())

        context = {
            "enquiry": enquiry,
            "enquiry_id": enquiry_id,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "phone_clean": phone_clean,
            "item_name": item_name,
            "quantity": quantity,
            "target_price": target_price,
            "notes": notes,
            "search_query": search_query,
            "admin_url": admin_url,
        }

        results = {"admin_email": False, "user_email": False}

        # 1. Admin Alert Email (strictly to contact@surplusmarket.com)
        try:
            admin_html = render_to_string(
                "FinalTemplates/partials/email_partials/email_sourcing_admin_alert.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for sourcing admin alert email, using fallback HTML: {e}")
            admin_html = (
                f"<h2>New Fast Sourcing Request Received</h2>"
                f"<p><strong>Ref:</strong> #SRC-{enquiry_id}</p>"
                f"<p><strong>Item / Specs:</strong> {item_name}</p>"
                f"<p><strong>Quantity:</strong> {quantity}</p>"
                f"<p><strong>Target Price:</strong> {target_price or 'Open for offers'}</p>"
                f"<p><strong>Buyer Name:</strong> {full_name}</p>"
                f"<p><strong>Email:</strong> {email}</p>"
                f"<p><strong>Phone:</strong> {phone}</p>"
                f"<p><strong>Notes:</strong> {notes}</p>"
                f"<p><a href='{admin_url}'>Open Sourcing Desk in Admin</a></p>"
            )

        admin_subject = f"New Fast Sourcing Request #SRC-{enquiry_id:04d}: {item_name} [{full_name}]" if isinstance(enquiry_id, int) else f"New Fast Sourcing Request: {item_name} [{full_name}]"
        results["admin_email"] = cls.send_email(admin_emails, admin_subject, admin_html, "SourcingAdminAlert", context=context)

        # 2. Buyer Confirmation Email
        if email:
            try:
                user_html = render_to_string(
                    "FinalTemplates/partials/email_partials/email_sourcing_buyer_confirmation.html",
                    context
                )
            except Exception as e:
                logger.warning(f"Template rendering failed for sourcing buyer confirmation email, using fallback HTML: {e}")
                user_html = (
                    f"<h2>We Have Received Your Sourcing Request</h2>"
                    f"<p>Hello {full_name},</p>"
                    f"<p>Thank you for submitting your procurement requirement for <strong>{item_name}</strong> (Qty: {quantity}). Our sourcing desk is actively searching our distributor network and will contact you within 2 to 4 business hours.</p>"
                )

            user_subject = f"We have received your sourcing request #SRC-{enquiry_id:04d} - Surplus Market" if isinstance(enquiry_id, int) else f"We have received your sourcing request - Surplus Market"
            results["user_email"] = cls.send_email(email, user_subject, user_html, "SourcingBuyerConfirm", context=context)

        return results

    @classmethod
    def send_regional_enquiry_emails(cls, enquiry) -> dict:
        """
        Sends admin alert email (strictly to contact@surplusmarket.com)
        and confirmation email to the buyer for a RegionalEnquiry.
        Accepts model instance or dictionary.
        """
        full_name = getattr(enquiry, "full_name", None) or (enquiry.get("full_name") if isinstance(enquiry, dict) else "") or "Valued Buyer"
        business_email = getattr(enquiry, "business_email", None) or (enquiry.get("business_email") if isinstance(enquiry, dict) else "") or getattr(enquiry, "email", "")
        phone = (
            getattr(enquiry, "phone", None)
            or getattr(enquiry, "display_phone", None)
            or (enquiry.get("phone") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile") if isinstance(enquiry, dict) else None)
            or (enquiry.get("mobile_number") if isinstance(enquiry, dict) else None)
            or (enquiry.get("contactNo") if isinstance(enquiry, dict) else None)
            or ""
        )
        if not phone:
            raw_text = str(getattr(enquiry, "raw_message", None) or (enquiry.get("raw_message") if isinstance(enquiry, dict) else "") or getattr(enquiry, "notes", None) or "")
            import re
            m = re.search(r"(?:Mobile(?:\s*Number)?|Phone(?:\s*Number)?|Contact(?:\s*No)?):\s*([+\d\s\-().]{7,25})", raw_text, re.IGNORECASE)
            if m:
                phone = m.group(1).strip()
        country = getattr(enquiry, "country", None) or (enquiry.get("country") if isinstance(enquiry, dict) else "") or "Regional"
        country_slug = getattr(enquiry, "country_slug", None) or (enquiry.get("country_slug") if isinstance(enquiry, dict) else "") or country.lower().replace(" ", "-")
        item_name = getattr(enquiry, "item_name", None) or (enquiry.get("item_name") if isinstance(enquiry, dict) else "") or f"B2B Quote Request - {country}"
        quantity = getattr(enquiry, "quantity", None) or (enquiry.get("quantity") if isinstance(enquiry, dict) else "") or "1"
        target_price = getattr(enquiry, "target_price", None) or (enquiry.get("target_price") if isinstance(enquiry, dict) else "")
        notes = getattr(enquiry, "notes", None) or (enquiry.get("notes") if isinstance(enquiry, dict) else "") or getattr(enquiry, "raw_message", "")
        enquiry_id = getattr(enquiry, "id", None) or (enquiry.get("id") if isinstance(enquiry, dict) else "")

        backend_base = cls.get_backend_url()
        admin_url = f"{backend_base}/admin/enquiries/regional/"
        admin_emails = cls.get_admin_notification_emails()

        phone_clean = "".join(c for c in str(phone) if c.isdigit())

        context = {
            "enquiry": enquiry,
            "enquiry_id": enquiry_id,
            "full_name": full_name,
            "business_email": business_email,
            "email": business_email,
            "phone": phone,
            "phone_clean": phone_clean,
            "country": country,
            "country_slug": country_slug,
            "item_name": item_name,
            "quantity": quantity,
            "target_price": target_price,
            "notes": notes,
            "admin_url": admin_url,
        }

        results = {"admin_email": False, "user_email": False}

        # 1. Admin Alert Email (strictly to contact@surplusmarket.com)
        try:
            admin_html = render_to_string(
                "FinalTemplates/partials/email_partials/email_regional_admin_alert.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for regional admin alert email, using fallback HTML: {e}")
            admin_html = (
                f"<h2>New Regional B2B Quote Request Received</h2>"
                f"<p><strong>Country:</strong> {country}</p>"
                f"<p><strong>Ref:</strong> #REG-{enquiry_id}</p>"
                f"<p><strong>Item / Specs:</strong> {item_name}</p>"
                f"<p><strong>Quantity:</strong> {quantity}</p>"
                f"<p><strong>Target Price:</strong> {target_price or 'Open for quotation'}</p>"
                f"<p><strong>Buyer Name:</strong> {full_name}</p>"
                f"<p><strong>Email:</strong> {business_email}</p>"
                f"<p><strong>Phone:</strong> {phone}</p>"
                f"<p><strong>Notes:</strong> {notes}</p>"
                f"<p><a href='{admin_url}'>View in Regional Admin Desk</a></p>"
            )

        admin_subject = f"New Regional Quote [{country}] #REG-{enquiry_id:04d}: {item_name} [{full_name}]" if isinstance(enquiry_id, int) else f"New Regional Quote [{country}]: {item_name} [{full_name}]"
        results["admin_email"] = cls.send_email(admin_emails, admin_subject, admin_html, "RegionalAdminAlert", context=context)

        # 2. Buyer Confirmation Email
        if business_email:
            try:
                user_html = render_to_string(
                    "FinalTemplates/partials/email_partials/email_regional_buyer_confirmation.html",
                    context
                )
            except Exception as e:
                logger.warning(f"Template rendering failed for regional buyer confirmation email, using fallback HTML: {e}")
                user_html = (
                    f"<h2>Your B2B Quote Request for {country} has been received</h2>"
                    f"<p>Hello {full_name},</p>"
                    f"<p>Thank you for submitting your regional quote request for <strong>{item_name}</strong> in {country}. Our regional procurement desk is reviewing stock availability and will contact you shortly with formal wholesale pricing.</p>"
                )

            user_subject = f"Your B2B Quote Request for {country} has been received - Surplus Market [Ref #REG-{enquiry_id:04d}]" if isinstance(enquiry_id, int) else f"Your B2B Quote Request for {country} has been received - Surplus Market"
            results["user_email"] = cls.send_email(business_email, user_subject, user_html, "RegionalBuyerConfirm", context=context)

        return results

    @classmethod
    def send_assistance_enquiry_emails(cls, enquiry) -> dict:
        """
        Sends admin alert email and requester confirmation email for an AssistanceEnquiry.
        """
        ticket_number = getattr(enquiry, "ticket_number", "") or "AST-PENDING"
        request_type = getattr(enquiry, "request_type", "") or ""
        type_label = enquiry.get_request_type_display() if hasattr(enquiry, "get_request_type_display") else request_type
        full_name = getattr(enquiry, "full_name", "") or "Valued User"
        email = getattr(enquiry, "email", "") or ""
        phone = getattr(enquiry, "phone", "") or ""
        product_name = getattr(enquiry, "product_name", "") or ""
        quantity = getattr(enquiry, "quantity", "") or ""
        location = getattr(enquiry, "location", "") or ""
        description = getattr(enquiry, "description", "") or ""
        attachments = getattr(enquiry, "attachments", []) or []

        backend_base = cls.get_backend_url()
        admin_url = f"{backend_base}/admin/enquiries/assistance/"
        admin_emails = cls.get_admin_notification_emails()

        details_rows = ""
        if request_type == "request-product":
            details_rows = (
                f"<p><strong>Product Name:</strong> {product_name}</p>"
                f"<p><strong>Quantity:</strong> {quantity}</p>"
                f"<p><strong>Location:</strong> {location}</p>"
            )
        else:
            details_rows = (
                f"<p><strong>Full Name:</strong> {full_name}</p>"
                f"<p><strong>Phone:</strong> {phone or 'N/A'}</p>"
            )

        att_note = f"<p><strong>Attachments:</strong> {len(attachments)} file(s) uploaded</p>" if attachments else ""
        admin_html = (
            f"<h2>New Assistance Desk Submission</h2>"
            f"<p><strong>Ticket:</strong> #{ticket_number}</p>"
            f"<p><strong>Type:</strong> {type_label}</p>"
            f"<p><strong>Email:</strong> {email}</p>"
            f"{details_rows}"
            f"<p><strong>Details / Comment:</strong><br>{description or 'None provided'}</p>"
            f"{att_note}"
            f"<p><a href='{admin_url}'>Open Assistance Desk in Admin</a></p>"
        )

        results = {"admin_email": False, "user_email": False}
        admin_subject = f"New Assistance Request #{ticket_number} [{type_label}]"
        results["admin_email"] = cls.send_email(admin_emails, admin_subject, admin_html, "AssistanceAdminAlert")

        if email:
            user_html = (
                f"<h2>Your Assistance Request Has Been Received</h2>"
                f"<p>Hello {full_name if request_type != 'request-product' and full_name != 'Valued User' else email},</p>"
                f"<p>Thank you for contacting the Surplus Market Assistance Desk. Your request (<strong>#{ticket_number}</strong> &bull; {type_label}) has been logged and assigned to our operations team.</p>"
                f"<p>We typically respond within 2 business hours (Sun – Thu, 8:00 AM – 6:00 PM AST).</p>"
            )
            user_subject = f"Assistance Request Received #{ticket_number} - Surplus Market"
            results["user_email"] = cls.send_email(email, user_subject, user_html, "AssistanceUserConfirm")

        return results

    @classmethod
    def send_contact_form_email(cls, user_data: dict, form_type="query") -> bool:
        """Dispatches contact/partnership queries to admins."""
        if str(form_type).lower() in ("partnership", "partnership_enquiry"):
            res = cls.send_partnership_emails(user_data)
            return res.get("admin_email", False)
        res = cls.send_contact_us_emails(user_data)
        return res.get("admin_email", False)

    @classmethod
    def send_prize_email(cls, to_email: str, prize_name: str, certificate_path=None) -> bool:
        """Dispatches prize reward email with optional PDF certificate attachment."""
        html_content = f"<h2>Congratulations!</h2><p>You won: <strong>{prize_name}</strong> on Surplus Market!</p>"
        file_paths = [certificate_path] if certificate_path else None
        return cls.send_email_with_attachments(
            to_email, f"Surplus Reward: You won {prize_name}!", html_content, file_paths=file_paths
        )

    @classmethod
    def notify_admin_user_registered(cls, vendor) -> bool:
        """
        Notifies admin when a new user completes registration on the marketplace.
        Accepts VendorDetails instance or dict.
        """
        backend_base = cls.get_backend_url()
        vendor_id = getattr(vendor, "vendor_id", None) or (vendor.get("vendor_id") if isinstance(vendor, dict) else "")
        raw_id = getattr(vendor, "id", None) or (vendor.get("id") if isinstance(vendor, dict) else "")
        if not vendor_id and raw_id:
            vendor_id = f"USR-{int(raw_id):04d}"

        email = getattr(vendor, "email", None) or (vendor.get("email") if isinstance(vendor, dict) else "")
        username = getattr(vendor, "username", None) or (vendor.get("username") if isinstance(vendor, dict) else "")
        full_name = getattr(vendor, "full_name", None) or (vendor.get("full_name") if isinstance(vendor, dict) else "") or username or "New User"
        phone = getattr(vendor, "mobile_number", None) or (vendor.get("mobile_number") if isinstance(vendor, dict) else "")
        user_type = getattr(vendor, "user_type", None) or (vendor.get("user_type") if isinstance(vendor, dict) else "BUYER")
        account_entity_type = getattr(vendor, "account_entity_type", None) or (vendor.get("account_entity_type") if isinstance(vendor, dict) else "COMPANY")
        company_name = getattr(vendor, "company_name", None) or (vendor.get("company_name") if isinstance(vendor, dict) else "")
        country = getattr(vendor, "country", None) or (vendor.get("country") if isinstance(vendor, dict) else "United Arab Emirates")
        business_location = getattr(vendor, "business_location", None) or (vendor.get("business_location") if isinstance(vendor, dict) else "")
        business_address = getattr(vendor, "business_address", None) or (vendor.get("business_address") if isinstance(vendor, dict) else "")
        business_type = getattr(vendor, "business_type", None) or (vendor.get("business_type") if isinstance(vendor, dict) else "")
        tax_registration_number = getattr(vendor, "tax_registration_number", None) or (vendor.get("tax_registration_number") if isinstance(vendor, dict) else "")

        cats = getattr(vendor, "category_interested_list", None) or []
        if not cats and hasattr(vendor, "category_interested"):
            cats = vendor.category_interested if isinstance(vendor.category_interested, list) else [str(vendor.category_interested)]
        elif isinstance(vendor, dict):
            cats = vendor.get("category_interested", [])
            if isinstance(cats, str):
                cats = [c.strip() for c in cats.split(",") if c.strip()]
        categories_str = ", ".join(cats) if cats else ""

        from django.utils import timezone
        registered_at = getattr(vendor, "created_at", None)
        if registered_at:
            reg_time_str = registered_at.strftime("%b %d, %Y %I:%M %p UTC")
        else:
            reg_time_str = timezone.now().strftime("%b %d, %Y %I:%M %p UTC")

        admin_url = f"{backend_base}/admin/users/?q={email}" if email else f"{backend_base}/admin/users/"
        admin_emails = cls.get_admin_notification_emails()

        context = {
            "vendor": vendor,
            "vendor_id": vendor_id,
            "username": username,
            "full_name": full_name,
            "email": email,
            "phone": phone,
            "user_type": user_type,
            "account_entity_type": account_entity_type,
            "company_name": company_name,
            "country": country,
            "business_location": business_location,
            "business_address": business_address,
            "business_type": business_type,
            "tax_registration_number": tax_registration_number,
            "categories_str": categories_str,
            "registered_at": reg_time_str,
            "admin_url": admin_url,
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_admin_user_registered.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for admin user registration alert: {e}")
            html_content = (
                f"<h2>New User Registered: {full_name}</h2>"
                f"<p>User ID: <strong>{vendor_id}</strong> | Username: <strong>@{username}</strong></p>"
                f"<p>Email: <strong>{email}</strong> | Phone: <strong>{phone}</strong></p>"
                f"<p>User Type: <strong>{user_type}</strong> | Entity Type: <strong>{account_entity_type}</strong></p>"
                f"<p>Company: <strong>{company_name or '-'}</strong> | Business Type: <strong>{business_type or '-'}</strong></p>"
                f"<p>Country: <strong>{country}</strong> | Location: <strong>{business_location or '-'}</strong></p>"
                f"<p>Address: <strong>{business_address or '-'}</strong></p>"
                f"<p>TRN: <strong>{tax_registration_number or '-'}</strong></p>"
                f"<p>Categories: <strong>{categories_str or '-'}</strong></p>"
                f"<p><a href='{admin_url}'>View User in Admin Portal</a></p>"
            )

        subject = f"New User Registration: {full_name} [{vendor_id}]"
        return cls.send_email(admin_emails, subject, html_content, "AdminUserRegistered", context=context)

    @classmethod
    def send_profile_completion_reminder_email(cls, vendor) -> bool:
        """
        Sends an email reminder to a vendor with an incomplete profile (low completion score)
        instructing them to complete missing details so their products can be listed live.
        """
        email = getattr(vendor, "email", "")
        if not email or email.endswith(".local"):
            return False

        frontend_base = cls.get_frontend_url()
        profile_url = f"{frontend_base}/profile"
        user_name = getattr(vendor, "full_name", "") or getattr(vendor, "company_name", "") or "Valued Seller"
        company_name = getattr(vendor, "company_name", "")

        details = vendor.get_profile_completion_details() if hasattr(vendor, "get_profile_completion_details") else {}
        percentage = details.get("percentage", 65)
        raw_missing = details.get("missing_fields_labels", [])
        excluded_labels = {
            "tax / gst registration number", "tax registration number", "tax registration number (trn)", "trn",
            "interested categories", "category interested",
            "company name"
        }
        missing_fields_labels = [
            lbl for lbl in raw_missing
            if lbl.strip().lower() not in excluded_labels
        ]

        context = {
            "user_name": user_name,
            "company_name": company_name,
            "profile_completion_percentage": percentage,
            "missing_fields_labels": missing_fields_labels,
            "profile_url": profile_url,
            "support_email": "contact@surplusmarket.com",
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_vendor_profile_completion_reminder.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for profile completion reminder email, using fallback: {e}")
            missing_html = "".join([f"<li>{f}</li>" for f in missing_fields_labels])
            html_content = (
                f"<h2>Action Required: Complete Your Vendor Profile</h2>"
                f"<p>Hello {user_name},</p>"
                f"<p>Your profile is currently {percentage}% complete. In order to list and publish your inventory for corporate buyers on Surplus Market, please complete the following details:</p>"
                f"<ul>{missing_html}</ul>"
                f"<p><a href='{profile_url}' style='background:#2563eb;color:#fff;padding:10px 20px;text-decoration:none;border-radius:6px;font-weight:bold;'>Complete My Profile</a></p>"
            )

        subject = "Action Required: Complete Your Vendor Profile to List Your Products - Surplus Market"
        return cls.send_email(email, subject, html_content, "ProfileCompletionReminder", context=context)

    @classmethod
    def send_product_info_incomplete_email(cls, vendor, incomplete_products: list, total_count: int = 0) -> bool:
        """
        Sends an email notice to a vendor indicating their products have missing/incomplete specifications
        (such as Model Number, Brand, Dimensions, Origin Country).
        """
        email = getattr(vendor, "email", "")
        if not email or email.endswith(".local") or not incomplete_products:
            return False

        frontend_base = cls.get_frontend_url()
        action_url = f"{frontend_base}/profile"
        user_name = getattr(vendor, "full_name", "") or getattr(vendor, "company_name", "") or "Valued Seller"
        company_name = getattr(vendor, "company_name", "")

        context = {
            "user_name": user_name,
            "company_name": company_name,
            "incomplete_products": incomplete_products,
            "total_incomplete_count": len(incomplete_products),
            "total_products_count": total_count or len(incomplete_products),
            "action_url": action_url,
            "support_email": "contact@surplusmarket.com",
        }

        try:
            html_content = render_to_string(
                "FinalTemplates/partials/email_partials/email_vendor_product_info_incomplete.html",
                context
            )
        except Exception as e:
            logger.warning(f"Template rendering failed for product info incomplete email, using fallback: {e}")
            items_html = "".join([
                f"<li><strong>{p.get('product_name')}</strong> ({p.get('product_id')}) - Missing: {', '.join(p.get('missing_fields', []))}</li>"
                for p in incomplete_products[:8]
            ])
            html_content = (
                f"<h2>Action Needed: Complete Missing Product Specifications</h2>"
                f"<p>Hello {user_name},</p>"
                f"<p>We noticed that {len(incomplete_products)} of your product listings are missing essential technical specifications:</p>"
                f"<ul>{items_html}</ul>"
                f"<p><a href='{action_url}' style='background:#0f766e;color:#fff;padding:10px 20px;text-decoration:none;border-radius:6px;font-weight:bold;'>Update Product Specifications</a></p>"
            )

        subject = "Action Needed: Complete Missing Product Information for Your Listings - Surplus Market"
        return cls.send_email(email, subject, html_content, "ProductInfoIncomplete", context=context)

    @classmethod
    def _format_newsletter_blog(cls, b, fallback_cat="Market Insights", fallback_img=None):
        """Format a BlogPost instance into the context dict expected by surplus_insider_newsletter.html."""
        import re
        from django.utils.html import strip_tags

        backend_base = cls.get_backend_url()
        raw_text = re.sub(r"\s+", " ", strip_tags(b.content or "")).strip()
        raw_excerpt = (
            b.excerpt
            or b.meta_description
            or raw_text
            or "Practical insights and market intelligence from Surplus Market."
        )
        if len(raw_excerpt) > 130:
            truncated = raw_excerpt[:125].rsplit(" ", 1)[0]
            excerpt = f"{truncated}..."
        else:
            excerpt = raw_excerpt

        def _abs_url(raw_val):
            val = str(raw_val or "").strip()
            if not val:
                return ""
            if val.startswith(("http://", "https://")):
                return val.replace(" ", "%20")
            clean_p = val if val.startswith("/") else f"/{val}"
            return f"{backend_base}{clean_p}".replace(" ", "%20")

        img_url = ""
        if getattr(b, "newsletter_image", None):
            try:
                if b.newsletter_image and b.newsletter_image.url:
                    img_url = _abs_url(b.newsletter_image.url)
            except Exception:
                pass

        if not img_url and b.image:
            try:
                img_url = _abs_url(b.image.url)
            except Exception:
                pass

        if not img_url and b.featured_image_url:
            img_url = _abs_url(b.featured_image_url)

        if not img_url:
            img_url = fallback_img or f"{backend_base}/static/images/newsletter_hero_bg.jpg"

        raw_img_url = img_url
        # Serve Outlook-compatible JPEG (avoids WebP failures and multi-MB PNG timeouts in Outlook)
        if getattr(b, "id", None):
            img_url = f"{backend_base}/api/newsletter/blog-image/{b.id}.jpg"

        featured_w, featured_h = cls._fit_newsletter_image_box(
            raw_img_url, img_url, max_w=240, max_h=235, blog_id=getattr(b, "id", None)
        )
        thumb_w, thumb_h = cls._fit_newsletter_image_box(
            raw_img_url, img_url, max_w=130, max_h=96, blog_id=getattr(b, "id", None)
        )

        return {
            "id": b.id,
            "title": b.title,
            "excerpt": excerpt,
            "url": f"{cls.get_frontend_url()}/blog/{b.slug}",
            "category": b.category_name or fallback_cat,
            "category_name": b.category_name or fallback_cat,
            "image_url": img_url,
            "featured_width": featured_w,
            "featured_height": featured_h,
            "thumb_width": thumb_w,
            "thumb_height": thumb_h,
            "read_time": getattr(b, "read_time", 4) or 4,
        }

    @classmethod
    def _fit_newsletter_image_box(
        cls,
        raw_img_url: str,
        served_img_url: str,
        max_w: int,
        max_h: int,
        blog_id=None,
    ) -> tuple:
        """
        Compute exact proportional (width, height) attributes fitting within (max_w, max_h)
        so email clients that strip `object-fit: contain` (Gmail, Classic Outlook) show the
        entire image uncropped and undistorted.
        """
        import io
        from django.core.cache import cache

        cache_key = f"newsletter_blog_dims_v1_{blog_id or 'x'}_{raw_img_url or served_img_url}"
        dims = cache.get(cache_key)
        if dims is None:
            asset = None
            for candidate_url in (raw_img_url, served_img_url):
                if candidate_url:
                    asset = cls._load_email_image_asset(
                        candidate_url, prefer_jpeg=True, max_size=(640, 520)
                    )
                    if asset:
                        break
            if asset:
                try:
                    from PIL import Image
                    with Image.open(io.BytesIO(asset[0])) as im:
                        dims = im.size
                except Exception:
                    dims = None
            if dims:
                cache.set(cache_key, dims, timeout=3600)

        if not dims or not dims[0] or not dims[1]:
            return (max_w, None)

        src_w, src_h = dims
        scale = min(max_w / src_w, max_h / src_h)
        return max(1, round(src_w * scale)), max(1, round(src_h * scale))

    @classmethod
    def get_newsletter_sent_blog_ids(cls, to_email: str, subscriber=None) -> set:
        """
        Return all BlogPost IDs previously dispatched (status='SENT') to this email.
        Ignores orphaned logs (subscriber=None) from earlier deleted subscriptions when a
        newer subscriber record exists.
        """
        from .models import NewsletterDispatchLog

        clean_email = (to_email or "").strip().lower()
        if not clean_email:
            return set()

        qs = NewsletterDispatchLog.objects.filter(email__iexact=clean_email, status="SENT")
        if subscriber is not None and getattr(subscriber, "created_at", None):
            qs = qs.exclude(subscriber__isnull=True, sent_at__lt=subscriber.created_at)

        sent_ids = set()
        for blog_list in qs.values_list("blog_ids", flat=True):
            if isinstance(blog_list, list):
                for bid in blog_list:
                    try:
                        sent_ids.add(int(bid))
                    except (TypeError, ValueError):
                        pass
        return sent_ids

    @classmethod
    def get_newsletter_issue_metadata(cls, now=None) -> dict:
        """Compute zero-padded issue number and month identifiers for the target dispatch date."""
        from django.utils import timezone
        from .models import NewsletterDispatchLog

        local_now = timezone.localtime(now) if now else timezone.localtime()
        issue_month_key = local_now.strftime("%Y-%m")
        issue_month_label = local_now.strftime("%B %Y").upper()

        existing_issue = (
            NewsletterDispatchLog.objects.filter(
                issue_month=issue_month_key, status="SENT", issue_number__gt=0
            )
            .values_list("issue_number", flat=True)
            .first()
        )
        if existing_issue:
            issue_num_int = int(existing_issue)
        else:
            prior_months = (
                NewsletterDispatchLog.objects.filter(status="SENT")
                .exclude(issue_month=issue_month_key)
                .values("issue_month")
                .distinct()
                .count()
            )
            issue_num_int = prior_months + 1

        return {
            "issue_number": f"{issue_num_int:03d}",
            "issue_number_int": issue_num_int,
            "issue_month_key": issue_month_key,
            "issue_month_label": issue_month_label,
        }

    @classmethod
    def build_newsletter_unsubscribe_url(cls, to_email=None) -> str:
        """
        Builds a tamper-proof signed unsubscribe URL pointing to the backend unsubscribe endpoint.
        """
        from urllib.parse import quote
        from django.core.signing import Signer

        backend_base = cls.get_backend_url().rstrip("/")
        clean_email = (to_email or "").strip().lower()
        if not clean_email or clean_email == "subscriber@example.com":
            return f"{backend_base}/api/newsletter/unsubscribe/"
        token = Signer(salt="newsletter-unsubscribe-v1").sign(clean_email)
        return f"{backend_base}/api/newsletter/unsubscribe/?token={quote(token, safe='')}"

    @classmethod
    def get_newsletter_context(cls, to_email=None, subject=None, now=None, exclude_blog_ids=None) -> dict:
        """
        Build the Surplus Insider newsletter template context using the latest 4 active
        published blogs that have NOT yet been sent to `to_email`.
        """
        from .models import BlogPost

        excluded = set(exclude_blog_ids or [])
        if to_email and exclude_blog_ids is None:
            excluded = cls.get_newsletter_sent_blog_ids(to_email)

        qs = BlogPost.objects.filter(status="published", is_active=True)
        if excluded:
            qs = qs.exclude(id__in=excluded)
        latest_4 = list(qs.order_by("-created_at", "-id")[:4])

        backend_base = cls.get_backend_url()
        frontend_base = cls.get_frontend_url()
        fallback_cats = ["Market Insights", "Wholesale Sourcing", "Wholesale Lots", "Liquidation Guides"]
        fallback_imgs = [
            f"{backend_base}/static/images/newsletter_hero_bg.jpg",
            f"{backend_base}/static/images/newsletter_hero_bg.jpg",
            f"{backend_base}/static/images/newsletter_hero_bg.jpg",
            f"{backend_base}/static/images/newsletter_hero_bg.jpg",
        ]

        formatted_blogs = [
            cls._format_newsletter_blog(
                post,
                fallback_cats[i] if i < len(fallback_cats) else "Market Insights",
                fallback_imgs[i] if i < len(fallback_imgs) else fallback_imgs[0],
            )
            for i, post in enumerate(latest_4)
        ]

        issue_meta = cls.get_newsletter_issue_metadata(now=now)
        sub = subject or (
            f"Surplus Market Bites · {issue_meta['issue_month_label'].title()} "
            f"(Edition #{issue_meta['issue_number_int']})"
        )

        return {
            "email": to_email or "subscriber@example.com",
            "subject": sub,
            "issue_number": issue_meta["issue_number"],
            "issue_number_int": issue_meta["issue_number_int"],
            "issue_month": issue_meta["issue_month_label"],
            "issue_month_key": issue_meta["issue_month_key"],
            "logo_url": f"{backend_base}/static/images/surplus_main_logo.png",
            "hero_bg_url": f"{backend_base}/static/images/newsletter_hero_bg.jpg",
            "pallet_icon_url": f"{backend_base}/static/images/icon_pallet_white.png",
            "icon_youtube_url": f"{backend_base}/static/images/icon_youtube.png",
            "icon_linkedin_url": f"{backend_base}/static/images/icon_linkedin.png",
            "icon_instagram_url": f"{backend_base}/static/images/icon_instagram.png",
            "icon_facebook_url": f"{backend_base}/static/images/icon_facebook.png",
            "frontend_url": frontend_base,
            "inventory_url": f"{frontend_base}/buy/lot",
            "contact_url": f"{frontend_base}/contact",
            "blog_list_url": f"{frontend_base}/blog",
            "unsubscribe_url": cls.build_newsletter_unsubscribe_url(to_email),
            "blog": formatted_blogs[0] if len(formatted_blogs) > 0 else {},
            "blog_1": formatted_blogs[0] if len(formatted_blogs) > 0 else {},
            "featured_blog": formatted_blogs[0] if len(formatted_blogs) > 0 else {},
            "blog_2": formatted_blogs[1] if len(formatted_blogs) > 1 else {},
            "blog_3": formatted_blogs[2] if len(formatted_blogs) > 2 else {},
            "blog_4": formatted_blogs[3] if len(formatted_blogs) > 3 else {},
            "blogs": formatted_blogs,
            "latest_blogs": formatted_blogs[1:],
        }

    @classmethod
    def _load_email_image_asset(cls, url_or_path: str, prefer_jpeg: bool = False, max_size=(640, 640)):
        """
        Loads an image from local static/media storage (or HTTP fallback) and converts
        it to universal email-safe PNG or JPEG bytes (no WebP/oversized blobs).
        Returns (image_bytes, subtype, filename) or None if unavailable.
        """
        import io
        from urllib.parse import urlparse, unquote
        from django.core.cache import cache

        raw_ref = str(url_or_path or "").strip()
        if not raw_ref or raw_ref.startswith("cid:"):
            return None

        cache_key = f"newsletter_inline_img_v1_{prefer_jpeg}_{max_size[0]}x{max_size[1]}_{raw_ref}"
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        raw_bytes = None
        parsed_path = unquote(urlparse(raw_ref).path or "")

        # 1. Try local static files directory first
        if parsed_path.startswith("/static/"):
            rel_static = parsed_path[len("/static/"):].lstrip("/")
            static_dirs = list(getattr(settings, "STATICFILES_DIRS", []) or [])
            if getattr(settings, "STATIC_ROOT", None):
                static_dirs.append(settings.STATIC_ROOT)
            for sdir in static_dirs:
                cand = os.path.join(str(sdir), rel_static)
                if os.path.isfile(cand):
                    with open(cand, "rb") as fp:
                        raw_bytes = fp.read()
                    break

        # 2. Try local MEDIA_ROOT or default_storage
        if raw_bytes is None and parsed_path.startswith("/media/"):
            rel_media = parsed_path[len("/media/"):].lstrip("/")
            media_root = getattr(settings, "MEDIA_ROOT", None)
            if media_root:
                cand = os.path.join(str(media_root), rel_media)
                if os.path.isfile(cand):
                    with open(cand, "rb") as fp:
                        raw_bytes = fp.read()
            if raw_bytes is None:
                try:
                    from django.core.files.storage import default_storage
                    if default_storage.exists(rel_media):
                        with default_storage.open(rel_media, "rb") as fp:
                            raw_bytes = fp.read()
                except Exception:
                    pass

        # 3. Fallback to HTTP fetch for remote media/URLs
        if raw_bytes is None and raw_ref.startswith(("http://", "https://")):
            try:
                resp = requests.get(raw_ref, timeout=8)
                if resp.status_code == 200 and resp.content:
                    raw_bytes = resp.content
            except Exception as exc:
                logger.warning("Failed fetching email image %s: %s", raw_ref, exc)

        if not raw_bytes:
            return None

        base_name = os.path.basename(parsed_path) or "image.png"
        stem = os.path.splitext(base_name)[0] or "image"
        ext = os.path.splitext(base_name)[1].lower()

        try:
            from PIL import Image
            with Image.open(io.BytesIO(raw_bytes)) as im:
                has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                use_jpeg = prefer_jpeg or ext in (".webp", ".jpg", ".jpeg") or (len(raw_bytes) > 120_000 and not has_alpha)

                if use_jpeg:
                    if has_alpha:
                        bg = Image.new("RGB", im.size, (255, 255, 255))
                        rgba = im.convert("RGBA")
                        bg.paste(rgba, mask=rgba.split()[3])
                        out_im = bg
                    else:
                        out_im = im.convert("RGB")
                    out_im.thumbnail(max_size, Image.Resampling.LANCZOS)
                    buf = io.BytesIO()
                    out_im.save(buf, format="JPEG", quality=84, optimize=True)
                    result = (buf.getvalue(), "jpeg", f"{stem}.jpg")
                else:
                    # Keep transparent PNGs light and crisp without unnecessary re-encoding if already small
                    if ext == ".png" and im.width <= max_size[0] and im.height <= max_size[1] and len(raw_bytes) <= 120_000:
                        result = (raw_bytes, "png", f"{stem}.png")
                    else:
                        out_im = im.convert("RGBA") if has_alpha else im.convert("RGB")
                        out_im.thumbnail(max_size, Image.Resampling.LANCZOS)
                        buf = io.BytesIO()
                        out_im.save(buf, format="PNG", optimize=True)
                        result = (buf.getvalue(), "png", f"{stem}.png")
        except Exception as exc:
            logger.debug("Pillow optimization skipped for %s (%s)", raw_ref, exc)
            fallback_sub = "jpeg" if ext in (".jpg", ".jpeg") else "png"
            result = (raw_bytes, fallback_sub, base_name)

        cache.set(cache_key, result, timeout=300)
        return result

    @classmethod
    def _prepare_newsletter_inline_assets(cls, context: dict) -> tuple:
        """
        Converts newsletter image references into inline CID attachments when a CID-capable
        transport (SMTP relay or ZeptoMail) is active so images render in Outlook/Gmail
        even when external images or dev-domain proxies are blocked.
        """
        can_send_cid = bool(cls.API_KEY) or bool(
            getattr(settings, "EMAIL_HOST_USER", "") and getattr(settings, "EMAIL_HOST_PASSWORD", "")
        )
        if not can_send_cid:
            return context, []

        send_ctx = dict(context)
        inline_images = []
        seen_cids = set()

        def _attach_cid(url_val: str, cid_name: str, prefer_jpeg: bool = False, max_size=(640, 640)) -> str:
            asset = cls._load_email_image_asset(url_val, prefer_jpeg=prefer_jpeg, max_size=max_size)
            if not asset:
                return url_val
            if cid_name not in seen_cids:
                seen_cids.add(cid_name)
                img_bytes, subtype, fname = asset
                inline_images.append((cid_name, img_bytes, subtype, fname))
            return f"cid:{cid_name}"

        static_slots = [
            ("logo_url", "surplus_logo", False, (360, 120)),
            ("hero_bg_url", "newsletter_hero_bg", True, (900, 380)),
            ("pallet_icon_url", "icon_pallet_white", False, (80, 80)),
            ("icon_youtube_url", "icon_youtube", False, (48, 48)),
            ("icon_linkedin_url", "icon_linkedin", False, (48, 48)),
            ("icon_instagram_url", "icon_instagram", False, (48, 48)),
            ("icon_facebook_url", "icon_facebook", False, (48, 48)),
        ]
        for ctx_key, cid_name, prefer_jpg, dims in static_slots:
            if send_ctx.get(ctx_key):
                send_ctx[ctx_key] = _attach_cid(send_ctx[ctx_key], cid_name, prefer_jpeg=prefer_jpg, max_size=dims)

        cloned_blogs = []
        for idx, b in enumerate(context.get("blogs") or [], start=1):
            b_copy = dict(b)
            if b_copy.get("image_url"):
                b_copy["image_url"] = _attach_cid(
                    b_copy["image_url"], f"newsletter_blog_{idx}", prefer_jpeg=True, max_size=(600, 500)
                )
            cloned_blogs.append(b_copy)

        send_ctx["blogs"] = cloned_blogs
        send_ctx["blog"] = cloned_blogs[0] if len(cloned_blogs) > 0 else {}
        send_ctx["blog_1"] = cloned_blogs[0] if len(cloned_blogs) > 0 else {}
        send_ctx["featured_blog"] = cloned_blogs[0] if len(cloned_blogs) > 0 else {}
        send_ctx["blog_2"] = cloned_blogs[1] if len(cloned_blogs) > 1 else {}
        send_ctx["blog_3"] = cloned_blogs[2] if len(cloned_blogs) > 2 else {}
        send_ctx["blog_4"] = cloned_blogs[3] if len(cloned_blogs) > 3 else {}
        send_ctx["latest_blogs"] = cloned_blogs[1:]

        return send_ctx, inline_images

    @classmethod
    def dispatch_newsletter_to_subscriber(
        cls,
        subscriber_or_email,
        subject=None,
        force: bool = False,
        now=None,
        dry_run: bool = False,
    ) -> tuple:
        """
        Dispatch this month's newsletter with up to 4 latest unsent blogs to a subscriber.
        Prevents sending duplicate issues in the same month and never repeats a blog ID.
        Returns `(ok: bool, info: dict)`.
        """
        from django.db.models import Q
        from django.template.loader import render_to_string
        from .models import ContactUsEnquiry, NewsletterDispatchLog

        subscriber = None
        if isinstance(subscriber_or_email, ContactUsEnquiry):
            subscriber = subscriber_or_email
            to_email = (subscriber.email or "").strip().lower()
        else:
            to_email = (str(subscriber_or_email or "")).strip().lower()
            if to_email:
                subscriber = (
                    ContactUsEnquiry.objects.filter(email__iexact=to_email)
                    .filter(Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter"))
                    .order_by("-created_at")
                    .first()
                )

        if not to_email:
            return False, {"status": "invalid", "message": "Subscriber email is empty."}

        if subscriber and (subscriber.is_blocked or (subscriber.status or "").upper() == "BLOCKED"):
            return False, {"status": "blocked", "message": f"Subscriber {to_email} is blocked."}

        issue_meta = cls.get_newsletter_issue_metadata(now=now)
        issue_month_key = issue_meta["issue_month_key"]

        # Purge any orphaned dispatch logs from an earlier deleted subscription for this email
        if subscriber is not None and getattr(subscriber, "created_at", None):
            NewsletterDispatchLog.objects.filter(
                email__iexact=to_email,
                subscriber__isnull=True,
                sent_at__lt=subscriber.created_at,
            ).delete()

        if not force and NewsletterDispatchLog.objects.filter(
            email__iexact=to_email, issue_month=issue_month_key, status="SENT"
        ).exists():
            return False, {
                "status": "already_sent_this_month",
                "issue_number": issue_meta["issue_number"],
                "issue_number_int": issue_meta["issue_number_int"],
                "issue_month": issue_month_key,
                "message": f"Edition #{issue_meta['issue_number_int']} ({issue_month_key}) already sent to {to_email}.",
            }

        sent_blog_ids = cls.get_newsletter_sent_blog_ids(to_email, subscriber=subscriber)
        context = cls.get_newsletter_context(
            to_email=to_email, subject=subject, now=now, exclude_blog_ids=sent_blog_ids
        )
        blogs = context["blogs"]
        if not blogs:
            return False, {
                "status": "no_unsent_blogs",
                "issue_number": context["issue_number"],
                "issue_number_int": context["issue_number_int"],
                "issue_month": issue_month_key,
                "message": f"All published blogs have already been sent to {to_email}.",
            }

        blog_ids = [b["id"] for b in blogs]
        blog_titles = [b["title"] for b in blogs]

        if dry_run:
            return True, {
                "status": "dry_run",
                "issue_number": context["issue_number"],
                "issue_number_int": context["issue_number_int"],
                "issue_month": issue_month_key,
                "blog_ids": blog_ids,
                "blog_titles": blog_titles,
                "message": f"[DRY RUN] Would send Edition #{context['issue_number_int']} ({len(blog_ids)} blogs) to {to_email}.",
            }

        html_content = render_to_string("emails/surplus_insider_newsletter.html", context)
        sent = cls.send_email(
            to_email,
            context["subject"],
            html_content,
            "Newsletter",
        )

        NewsletterDispatchLog.objects.create(
            subscriber=subscriber,
            email=to_email,
            issue_number=issue_meta["issue_number_int"],
            issue_month=issue_month_key,
            blog_ids=blog_ids,
            subject=context["subject"],
            status="SENT" if sent else "FAILED",
        )

        if sent:
            return True, {
                "status": "sent",
                "issue_number": context["issue_number"],
                "issue_number_int": context["issue_number_int"],
                "issue_month": issue_month_key,
                "blog_ids": blog_ids,
                "blog_titles": blog_titles,
                "message": f"Edition #{context['issue_number_int']} sent to {to_email} ({len(blog_ids)} latest unsent blog(s)).",
            }

        return False, {
            "status": "failed",
            "issue_number": context["issue_number"],
            "issue_number_int": context["issue_number_int"],
            "issue_month": issue_month_key,
            "blog_ids": blog_ids,
            "message": f"SMTP delivery failed while sending Edition #{context['issue_number_int']} to {to_email}.",
        }

    @classmethod
    def send_monthly_newsletter_batch(
        cls,
        email_filter=None,
        dry_run: bool = False,
        limit=None,
        delay: float = 0.4,
        force: bool = False,
        now=None,
    ) -> dict:
        """
        Send the monthly Surplus Insider newsletter to all CONTACTED, non-blocked
        newsletter subscribers, skipping anyone already sent this month or out of new blogs.
        """
        import time
        from django.db.models import Q
        from .models import ContactUsEnquiry

        qs = (
            ContactUsEnquiry.objects.filter(
                Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
            )
            .filter(status="CONTACTED", is_blocked=False)
            .order_by("id")
        )
        if email_filter:
            qs = qs.filter(email__iexact=email_filter.strip())

        # Deduplicate case-insensitively by email so a duplicate signup row never double-sends
        unique_subs = []
        seen_emails = set()
        for sub in qs:
            norm = (sub.email or "").strip().lower()
            if norm and norm not in seen_emails:
                seen_emails.add(norm)
                unique_subs.append(sub)

        if limit:
            unique_subs = unique_subs[:limit]

        issue_meta = cls.get_newsletter_issue_metadata(now=now)
        summary = {
            "issue_number": issue_meta["issue_number"],
            "issue_number_int": issue_meta["issue_number_int"],
            "issue_month": issue_meta["issue_month_key"],
            "issue_month_label": issue_meta["issue_month_label"],
            "total_eligible": len(unique_subs),
            "sent_count": 0,
            "dry_run_count": 0,
            "skipped_already_sent": 0,
            "skipped_no_blogs": 0,
            "failed_count": 0,
            "results": [],
        }

        for idx, sub in enumerate(unique_subs):
            ok, info = cls.dispatch_newsletter_to_subscriber(
                sub, force=force, now=now, dry_run=dry_run
            )
            status = info.get("status")
            if status == "sent":
                summary["sent_count"] += 1
                if delay and idx < len(unique_subs) - 1:
                    time.sleep(delay)
            elif status == "dry_run":
                summary["dry_run_count"] += 1
            elif status == "already_sent_this_month":
                summary["skipped_already_sent"] += 1
            elif status == "no_unsent_blogs":
                summary["skipped_no_blogs"] += 1
            else:
                summary["failed_count"] += 1

            summary["results"].append({"email": sub.email, "ok": ok, **info})

        return summary

    @classmethod
    def send_newsletter_email(cls, to_email: str, subject=None, force: bool = False) -> bool:
        """Dispatches the Surplus Insider Newsletter tracking sent blogs so none repeat."""
        ok, _ = cls.dispatch_newsletter_to_subscriber(to_email, subject=subject, force=force)
        return ok

    @classmethod
    def get_newyear_newsletter_context(
        cls,
        to_email=None,
        subject=None,
        recipient_name=None,
        year: int = 2027,
    ) -> dict:
        """Build template context for the Happy New Year newsletter email."""
        backend_base = cls.get_backend_url()
        frontend_base = cls.get_frontend_url()
        sub = subject or f"Happy New Year {year} from Surplus Market ✨"

        return {
            "email": to_email or "subscriber@example.com",
            "recipient_name": (recipient_name or "").strip(),
            "year": year,
            "subject": sub,
            "logo_url": f"{backend_base}/static/images/surplus_main_logo.png",
            "hero_bg_url": f"{backend_base}/static/images/newsletter_hero_bg.jpg",
            "pallet_icon_url": f"{backend_base}/static/images/icon_pallet_white.png",
            "icon_youtube_url": f"{backend_base}/static/images/icon_youtube.png",
            "icon_linkedin_url": f"{backend_base}/static/images/icon_linkedin.png",
            "icon_instagram_url": f"{backend_base}/static/images/icon_instagram.png",
            "icon_facebook_url": f"{backend_base}/static/images/icon_facebook.png",
            "frontend_url": frontend_base,
            "inventory_url": f"{frontend_base}/buy/lot",
            "contact_url": f"{frontend_base}/contact",
            "blog_list_url": f"{frontend_base}/blog",
            "unsubscribe_url": cls.build_newsletter_unsubscribe_url(to_email),
        }

    @classmethod
    def send_newyear_newsletter_email(
        cls,
        to_email: str,
        subject=None,
        recipient_name=None,
        year: int = 2027,
    ) -> bool:
        """Render and dispatch the New Year newsletter email using direct HTTPS image URLs."""
        clean_email = (str(to_email or "")).strip()
        if not clean_email:
            logger.warning("[EmailService] New Year newsletter skipped: empty recipient email.")
            return False

        context = cls.get_newyear_newsletter_context(
            to_email=clean_email,
            subject=subject,
            recipient_name=recipient_name,
            year=year,
        )
        html_content = render_to_string("emails/newyear_2027_newsletter.html", context)
        return cls.send_email(
            clean_email,
            context["subject"],
            html_content,
            "NewYearNewsletter",
        )

    @classmethod
    def get_eligible_newsletter_subscribers(cls):
        """
        Returns deduplicated active (non-blocked / non-unsubscribed) newsletter subscribers
        from ContactUsEnquiry with valid routable email addresses.
        """
        from django.db.models import Q
        from .models import ContactUsEnquiry

        excluded_emails = {"super@gmail.com", "mithun.coralbees@gmail.com"}
        subscribers_qs = (
            ContactUsEnquiry.objects.filter(
                Q(enquiry_type__icontains="Newsletter") | Q(message__icontains="Newsletter")
            )
            .filter(is_blocked=False)
            .exclude(status__iexact="BLOCKED")
            .order_by("id")
        )
        eligible = []
        seen_emails = set()

        for sub in subscribers_qs:
            clean_email = (getattr(sub, "email", "") or "").strip().lower()
            if (
                not clean_email
                or "@" not in clean_email
                or clean_email.endswith(".local")
                or clean_email in excluded_emails
                or clean_email in seen_emails
            ):
                continue
            seen_emails.add(clean_email)
            eligible.append(sub)

        return eligible

    @classmethod
    def send_newyear_newsletter_to_subscribers(
        cls,
        year: int = 2027,
        subject=None,
        delay: float = 0.15,
        limit=None,
        dry_run: bool = False,
    ) -> dict:
        """
        Dispatches the New Year newsletter email to all eligible active newsletter subscribers.
        Returns a summary dict with counts and per-subscriber outcomes.
        """
        import time

        subscribers = cls.get_eligible_newsletter_subscribers()
        if limit:
            subscribers = subscribers[:limit]

        summary = {
            "year": year,
            "total_eligible": len(subscribers),
            "sent_count": 0,
            "dry_run_count": 0,
            "failed_count": 0,
            "results": [],
        }

        for idx, sub in enumerate(subscribers):
            to_email = sub.email.strip()
            recipient_name = (getattr(sub, "full_name", "") or "").strip()

            if dry_run:
                summary["dry_run_count"] += 1
                summary["results"].append({
                    "email": to_email,
                    "name": recipient_name,
                    "status": "dry_run",
                })
                continue

            ok = cls.send_newyear_newsletter_email(
                to_email=to_email,
                subject=subject,
                recipient_name=recipient_name,
                year=year,
            )
            if ok:
                summary["sent_count"] += 1
                summary["results"].append({
                    "email": to_email,
                    "name": recipient_name,
                    "status": "sent",
                })
            else:
                summary["failed_count"] += 1
                summary["results"].append({
                    "email": to_email,
                    "name": recipient_name,
                    "status": "failed",
                })

            if delay and idx < len(subscribers) - 1:
                time.sleep(delay)

        return summary


# Backwards compatibility alias
EmailNotificationService = EmailService


def create_vendor_notification(vendor, title, message, notification_type="SYSTEM", action_url=""):
    """
    Creates a VendorNotification record for the vendor and logs the event.
    Supports vendor instance, vendor_id ('USR-xxxx' or int), or email string.
    """
    from .models import VendorDetails, VendorNotification
    import logging
    _logger = logging.getLogger(__name__)

    target_vendor = None
    if isinstance(vendor, VendorDetails):
        target_vendor = vendor
    elif vendor:
        v_str = str(vendor).strip()
        v_clean = v_str[4:].strip() if v_str.upper().startswith("USR-") else v_str
        if v_clean.isdigit():
            target_vendor = VendorDetails.objects.filter(id=int(v_clean)).first()
        if not target_vendor:
            target_vendor = VendorDetails.objects.filter(email__iexact=v_str).first()
        if not target_vendor:
            target_vendor = VendorDetails.objects.filter(username__iexact=v_str).first()

    if not target_vendor:
        _logger.warning(f"create_vendor_notification skipped: could not resolve vendor for {vendor}")
        return None

    valid_types = ("LISTING", "RFQ", "AUCTION", "SYSTEM", "ORDER")
    n_type = str(notification_type).upper()
    if n_type not in valid_types:
        n_type = "SYSTEM"

    notification = VendorNotification.objects.create(
        vendor=target_vendor,
        title=title,
        message=message,
        notification_type=n_type,
        action_url=action_url or "",
        is_read=False
    )
    _logger.info(f"[VendorNotification] Created ID {notification.id} for {target_vendor.vendor_id}: {title}")
    return notification


def create_admin_notification(
    title,
    message,
    notification_type="SYSTEM",
    action_url="",
    target_admin=None,
    for_superadmins_only=False,
):
    """
    Creates an AdminNotification record for admin staff or SuperAdmins.
    - target_admin: Specific AdminDetails instance or None (broadcast)
    - for_superadmins_only: Boolean flag to restrict visibility to SuperAdmins
    - notification_type: ADMIN_REGISTRATION, APPROVAL, ENQUIRY, LISTING, SYSTEM
    """
    from .models import AdminDetails, AdminNotification
    import logging
    _logger = logging.getLogger(__name__)

    admin_obj = None
    if isinstance(target_admin, AdminDetails):
        admin_obj = target_admin
    elif target_admin:
        adm_str = str(target_admin).strip()
        if adm_str.isdigit():
            admin_obj = AdminDetails.objects.filter(id=int(adm_str)).first()
        elif adm_str.upper().startswith("ADM-") and adm_str[4:].isdigit():
            admin_obj = AdminDetails.objects.filter(id=int(adm_str[4:])).first()
        if not admin_obj:
            admin_obj = AdminDetails.objects.filter(email__iexact=adm_str).first()
        if not admin_obj:
            admin_obj = AdminDetails.objects.filter(username__iexact=adm_str).first()

    valid_types = ("ADMIN_REGISTRATION", "USER_REGISTRATION", "APPROVAL", "ENQUIRY", "LISTING", "RFQ", "SYSTEM")
    n_type = str(notification_type).upper()
    if n_type not in valid_types:
        n_type = "SYSTEM"

    notification = AdminNotification.objects.create(
        admin=admin_obj,
        for_superadmins_only=for_superadmins_only,
        title=title,
        message=message,
        notification_type=n_type,
        action_url=action_url or "",
        is_read=False,
    )
    _logger.info(f"[AdminNotification] Created ID {notification.id} ({n_type}): {title}")
    return notification


def notify_new_user_registration(vendor):
    """
    Central handler triggered whenever a new user registers:
    1. Creates in-app AdminNotification for SuperAdmins and admin staff.
    2. Sends admin alert email to ADMIN_NOTIFICATION_EMAIL.
    3. Sends welcome email to the newly registered user.
    4. Creates in-app VendorNotification welcoming user.
    """
    import logging
    logger = logging.getLogger(__name__)

    vendor_id = getattr(vendor, "vendor_id", "") or (f"USR-{vendor.id:04d}" if getattr(vendor, "id", None) else "")
    full_name = getattr(vendor, "full_name", "").strip() or getattr(vendor, "username", "User")
    user_type = getattr(vendor, "user_type", "BUYER")
    email = getattr(vendor, "email", "")
    country = getattr(vendor, "country", "") or "UAE"
    company_name = getattr(vendor, "company_name", "") or ""
    business_location = getattr(vendor, "business_location", "") or ""

    # 1. In-app Admin Notification
    try:
        company_tag = f" ({company_name})" if company_name else ""
        location_tag = country
        if business_location and business_location != country:
            location_tag = f"{country} - {business_location}"

        create_admin_notification(
            title=f"New User Registration: {full_name}{company_tag}",
            message=f"New {user_type} account ({vendor_id}) registered: {email} from {location_tag}.",
            notification_type="USER_REGISTRATION",
            action_url=f"/admin/users/?q={email}" if email else "/admin/users/",
            for_superadmins_only=False
        )
    except Exception as e:
        logger.error(f"Failed to create AdminNotification for new user {getattr(vendor, 'id', '')}: {e}")

    # 2. Admin Alert Email
    try:
        EmailService.notify_admin_user_registered(vendor)
    except Exception as e:
        logger.error(f"Failed to send admin email alert for new user {getattr(vendor, 'id', '')}: {e}")

    # 3. User Welcome Email
    try:
        if email:
            first_name = getattr(vendor, "first_name", "") or full_name
            EmailService.send_signup_welcome(to_email=email, first_name=first_name, vendor=vendor)
    except Exception as e:
        logger.error(f"Failed to send welcome email to user {email}: {e}")

    # 4. In-app Vendor Notification
    try:
        create_vendor_notification(
            vendor=vendor,
            title="Welcome to Surplus Market!",
            message=f"Your account {vendor_id} has been registered successfully. You can now explore surplus listings, RFQs, and auctions.",
            notification_type="SYSTEM",
            action_url="/profile"
        )
    except Exception as e:
        logger.error(f"Failed to create VendorNotification for user {getattr(vendor, 'id', '')}: {e}")


def align_vendor_sequence():
    """
    Ensures postgres vendor_details_id_seq matches the current state of VendorDetails:
    - If 0 vendors exist, resets sequence to 1 with is_called=False (so next insert gets 1).
    - If vendors exist, sets sequence to max(id) with is_called=True (so next insert gets max(id)+1).
    """
    import logging
    logger = logging.getLogger(__name__)
    try:
        from django.db import connection
        from .models import VendorDetails
        with connection.cursor() as cursor:
            max_id = VendorDetails.objects.order_by("-id").values_list("id", flat=True).first()
            if not max_id:
                cursor.execute("SELECT setval('vendor_details_id_seq', 1, false);")
                logger.info("[Sequence] vendor_details_id_seq reset to 1 (table empty).")
                return 1
            else:
                cursor.execute("SELECT setval('vendor_details_id_seq', %s, true);", [max_id])
                logger.info(f"[Sequence] vendor_details_id_seq aligned to {max_id}.")
                return max_id
    except Exception as e:
        logger.error(f"Failed to align vendor_details_id_seq: {e}")
        return None


def notify_rfq_status_change(rfq, updated_by_admin=None):
    """
    Centralized dispatcher when an RFQ quotation status changes (QUOTED, ACCEPTED, DECLINED, CLOSED, PENDING).
    Ensures:
    1. In-app notification to the frontend user (buyer)
    2. Official status update email to the frontend user (buyer)
    3. In-app notification to Admin staff for audit trail & notification dropdown
    """
    from .models import VendorDetails

    status_val = (getattr(rfq, "status", "") or "PENDING").upper()
    ref = getattr(rfq, "reference", "") or f"RFQ #{rfq.id}"
    buyer_target = getattr(rfq, "buyer", None) or VendorDetails.objects.filter(email__iexact=getattr(rfq, "email", "")).first()

    proforma_amt = None
    if getattr(rfq, "proforma_amount", None):
        try:
            proforma_amt = f"{rfq.currency or 'USD'} {float(rfq.proforma_amount):,.2f}"
        except (ValueError, TypeError):
            proforma_amt = str(rfq.proforma_amount)

    # 1. User In-app Notification Message
    if status_val == "QUOTED":
        notif_title = f"Proforma Quotation Issued: {ref}"
        if proforma_amt:
            notif_msg = f"A proforma quotation of {proforma_amt} has been issued for your RFQ {ref}. Please review the terms in your profile."
        else:
            notif_msg = f"Your quotation request {ref} has been quoted. Please review the proforma details in your profile."
    elif status_val == "ACCEPTED":
        notif_title = f"Quotation Accepted: {ref}"
        notif_msg = f"Your quotation order {ref} has been accepted. Our commercial team will coordinate payment confirmation & fulfillment."
    elif status_val == "DECLINED":
        notif_title = f"Quotation Declined: {ref}"
        notes = getattr(rfq, "admin_notes", "")
        notif_msg = f"Your RFQ {ref} was declined." + (f" Note: {notes}" if notes else " Please explore alternative wholesale lots.")
    elif status_val == "CLOSED":
        notif_title = f"Quotation Closed: {ref}"
        notif_msg = f"Your quotation request {ref} has been closed."
    else:  # PENDING
        notif_title = f"RFQ {ref} Under Commercial Review"
        notif_msg = f"Your quotation request {ref} is currently under review by our sourcing desk."

    # Dispatch in-app notification to buyer
    if buyer_target:
        try:
            create_vendor_notification(
                vendor=buyer_target,
                title=notif_title,
                message=notif_msg,
                notification_type="RFQ",
                action_url="/profile"
            )
        except Exception as e:
            logger.warning(f"Error creating buyer in-app notification for RFQ {ref}: {e}")

    # Dispatch official status update email to buyer
    try:
        EmailService.send_rfq_status_update_email(rfq)
    except Exception as e:
        logger.warning(f"Error sending buyer status update email for RFQ {ref}: {e}")

    # 2. Admin In-app Notification for Audit / Notification Dropdown
    try:
        admin_actor = getattr(updated_by_admin, "email", None) or getattr(updated_by_admin, "username", None) or "Admin"
        status_display = getattr(rfq, "get_status_display", lambda: status_val)()
        create_admin_notification(
            title=f"RFQ {ref} Status Updated to {status_display}",
            message=f"RFQ {ref} ({rfq.contact_person or rfq.email}) was updated to '{status_display}' by {admin_actor}." + (f" Proforma: {proforma_amt}" if proforma_amt else ""),
            notification_type="RFQ",
            action_url=f"/admin/rfq-requests/{rfq.id}/detail/"
        )
    except Exception as e:
        logger.warning(f"Error creating admin notification for RFQ {ref}: {e}")




