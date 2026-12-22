from django.core.cache import cache
from django.db import connection
from django.db.models import Q
from .models import (
    SystemSettings,
    PopupSetting,
    AdminDetails,
    AdminNotification,
)


def _get_system_and_popup_settings():
    """
    Cached for 1 hour (3600s). Fast memory lookup.
    """
    key = "ctx_sys_popup_settings_v4"
    data = cache.get(key)
    if data is None:
        try:
            sys_settings = SystemSettings.objects.filter(id=1).first()
            if not sys_settings:
                sys_settings, _ = SystemSettings.objects.get_or_create(id=1)

            popup_setting = None
            if sys_settings.is_maintenance_mode:
                popup_setting = PopupSetting.objects.filter(id=1).first()
                if not popup_setting:
                    popup_setting, _ = PopupSetting.objects.get_or_create(id=1)

            data = {
                "is_maintenance_mode": sys_settings.is_maintenance_mode,
                "maintenance_message": sys_settings.maintenance_message or "Website is under maintenance. Please check back later.",
                "popup_setting": popup_setting,
            }
        except Exception:
            data = {
                "is_maintenance_mode": False,
                "maintenance_message": "Website is under maintenance. Please check back later.",
                "popup_setting": None,
            }
        cache.set(key, data, timeout=3600)
    return data


def _get_global_pending_counts():
    """
    Consolidates 4 separate count queries into a single index-accelerated subquery SQL call.
    Uses exact indexed status lookups instead of un-indexed LOWER() function scans.
    Cached for 300s (5 minutes).
    """
    key = "ctx_pending_counts_v7"
    counts = cache.get(key)
    if counts is None:
        try:
            with connection.cursor() as cur:
                cur.execute("""
                    WITH contact_counts AS (
                        SELECT
                            COUNT(*) FILTER (
                                WHERE status IN ('pending', 'PENDING')
                                  AND enquiry_type NOT ILIKE '%Newsletter%'
                                  AND message NOT ILIKE '%Newsletter%'
                            ) AS pending_general,
                            COUNT(*) FILTER (
                                WHERE enquiry_type ILIKE '%Newsletter%'
                                   OR message ILIKE '%Newsletter%'
                            ) AS total_newsletter
                        FROM contact_us_enquiries
                    )
                    SELECT 
                        (SELECT COUNT(*) FROM lots WHERE enquiry_status IN ('pending', 'PENDING')),
                        (SELECT COUNT(*) FROM products WHERE enquiry_status IN ('pending', 'PENDING')),
                        (SELECT COUNT(*) FROM rfq_enquiries WHERE status IN ('pending', 'PENDING')),
                        (SELECT pending_general FROM contact_counts),
                        (SELECT COUNT(*) FROM sourcing_enquiries WHERE status IN ('pending', 'PENDING')),
                        (SELECT COUNT(*) FROM regional_enquiries WHERE status IN ('pending', 'PENDING')),
                        (SELECT total_newsletter FROM contact_counts),
                        (SELECT COUNT(*) FROM assistance_enquiries WHERE status IN ('pending', 'PENDING'))
                """)
                row = cur.fetchone()
                counts = {
                    "pending_lots_count": row[0] or 0,
                    "pending_seller_enquiries_count": row[1] or 0,
                    "pending_rfqs_count": row[2] or 0,
                    "pending_general_enquiries_count": row[3] or 0,
                    "pending_sourcing_count": row[4] or 0,
                    "pending_regional_count": row[5] or 0,
                    "pending_newsletter_count": row[6] or 0,
                    "pending_assistance_count": row[7] or 0,
                }
        except Exception:
            counts = {
                "pending_lots_count": 0,
                "pending_seller_enquiries_count": 0,
                "pending_rfqs_count": 0,
                "pending_general_enquiries_count": 0,
                "pending_sourcing_count": 0,
                "pending_regional_count": 0,
                "pending_newsletter_count": 0,
                "pending_assistance_count": 0,
            }
        cache.set(key, counts, timeout=300)
    return counts


def _get_admin_notifications_context(admin_user, is_super):
    """
    Fetches recent notifications and unread badge for the current admin.
    Cached for 300s (5 minutes).
    """
    key = f"ctx_admin_notifs_v5_{admin_user.id}"
    data = cache.get(key)
    if data is None:
        try:
            if is_super:
                notif_qs = AdminNotification.objects.filter(
                    Q(admin=admin_user) | Q(for_superadmins_only=True) | Q(admin__isnull=True)
                )
            else:
                notif_qs = AdminNotification.objects.filter(
                    Q(admin=admin_user) | (Q(admin__isnull=True) & Q(for_superadmins_only=False))
                )

            recent_notifs = list(notif_qs.only('id', 'title', 'message', 'is_read', 'created_at', 'action_url', 'notification_type').order_by("-created_at")[:12])
            unread_count = sum(1 for n in recent_notifs if not n.is_read)
            if unread_count == 0 and len(recent_notifs) == 12:
                unread_count = notif_qs.filter(is_read=False).count()

            data = {
                "pending_admins_count": 0,
                "admin_unread_notifications_count": unread_count,
                "admin_recent_notifications": recent_notifs,
            }
        except Exception:
            data = {
                "pending_admins_count": 0,
                "admin_unread_notifications_count": 0,
                "admin_recent_notifications": [],
            }
        cache.set(key, data, timeout=300)
    return data


def maintenance_mode_context(request):
    """
    Context processor to pass maintenance mode status, popup settings,
    sidebar pending counts, and admin session context to all templates.
    Optimized to eliminate multi-query latency on every page request.
    """
    context_data = {
        "is_maintenance_mode": False,
        "maintenance_message": "Website is under maintenance. Please check back later.",
        "popup_setting": None,
        "pending_admins_count": 0,
        "pending_lots_count": 0,
        "pending_seller_enquiries_count": 0,
        "pending_rfqs_count": 0,
        "pending_general_enquiries_count": 0,
        "pending_newsletter_count": 0,
        "pending_sourcing_count": 0,
        "admin_unread_notifications_count": 0,
        "admin_recent_notifications": [],
    }

    try:
        # 1. System & popup settings (1 hr cache)
        context_data.update(_get_system_and_popup_settings())

        # 2. Admin session & notifications (skip admin sidebar/notif queries on anonymous routes)
        admin_user = getattr(request, "_cached_admin_user", None)
        if not admin_user:
            admin_id = request.session.get("adminid")
            if admin_id:
                admin_user = cache.get(f"admin_obj_{admin_id}")
                if admin_user is None:
                    admin_user = AdminDetails.objects.filter(id=admin_id, status=True).first()
                    if admin_user:
                        cache.set(f"admin_obj_{admin_id}", admin_user, timeout=300)

        if admin_user:
            is_super = (admin_user.account_type == "SuperAdmin" or admin_user.email == "super@gmail.com")
            context_data["current_admin"] = admin_user
            context_data["is_super_admin"] = is_super
            context_data.update(_get_global_pending_counts())
            context_data.update(_get_admin_notifications_context(admin_user, is_super))
    except Exception:
        pass

    return context_data
