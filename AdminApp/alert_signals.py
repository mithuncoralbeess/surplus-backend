"""
Approval hooks for P4 Buyer Alerts.

Activated from AdminApp/apps.py (`AdminappConfig.ready()`):
  - Captures previous `enquiry_status` on pre_save for Product and Lot.
  - When status transitions to APPROVED / approved with is_active=True, triggers
    AdminApp.buyer_alerts.notify_buyers_for_item via `transaction.on_commit`.

Guardrails:
  - Skipped during loaddata (`raw=True`) or when `ALERT_SIGNALS_ENABLED` is False.
  - Errors inside notification dispatch are logged and never roll back approvals.
"""

import logging
from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from AdminApp.models import Lot, Product

logger = logging.getLogger(__name__)


def _capture_prev_status(sender, instance, **kwargs):
    if not instance.pk:
        instance._alert_prev_status = None
        return
    try:
        prev = sender.objects.filter(pk=instance.pk).values_list("enquiry_status", flat=True).first()
        instance._alert_prev_status = prev
    except Exception:
        instance._alert_prev_status = None


@receiver(pre_save, sender=Product)
def product_capture_prev_status(sender, instance, **kwargs):
    _capture_prev_status(sender, instance, **kwargs)


@receiver(pre_save, sender=Lot)
def lot_capture_prev_status(sender, instance, **kwargs):
    _capture_prev_status(sender, instance, **kwargs)


@receiver(post_save, sender=Product)
def product_approval_buyer_alert(sender, instance, created, raw=False, **kwargs):
    if raw or not getattr(settings, "ALERT_SIGNALS_ENABLED", True):
        return
    curr_status = str(getattr(instance, "enquiry_status", "") or "").upper()
    prev_status = str(getattr(instance, "_alert_prev_status", "") or "").upper()
    if curr_status != "APPROVED" or not getattr(instance, "is_active", False):
        return
    if not created and prev_status == "APPROVED":
        return

    prod_id = instance.id

    def _dispatch():
        try:
            from AdminApp.buyer_alerts import notify_buyers_for_item
            prod = Product.objects.select_related("category", "subcategory").filter(id=prod_id).first()
            if prod:
                notify_buyers_for_item(prod)
        except Exception as exc:
            logger.warning("Buyer alert signal failed for Product #%s: %s", prod_id, exc)

    transaction.on_commit(_dispatch)


@receiver(post_save, sender=Lot)
def lot_approval_buyer_alert(sender, instance, created, raw=False, **kwargs):
    if raw or not getattr(settings, "ALERT_SIGNALS_ENABLED", True):
        return
    curr_status = str(getattr(instance, "enquiry_status", "") or "").lower()
    prev_status = str(getattr(instance, "_alert_prev_status", "") or "").lower()
    if curr_status != "approved" or not getattr(instance, "is_active", False):
        return
    if not created and prev_status == "approved":
        return

    lot_id = instance.id

    def _dispatch():
        try:
            from AdminApp.buyer_alerts import notify_buyers_for_item
            lot = Lot.objects.filter(id=lot_id).first()
            if lot:
                notify_buyers_for_item(lot)
        except Exception as exc:
            logger.warning("Buyer alert signal failed for Lot #%s: %s", lot_id, exc)

    transaction.on_commit(_dispatch)
