"""
API Views for P4 Buyer Alerts & P1 Admin Insights "Notify these buyers" trigger.

Routes (mounted in api/urls.py):
  - GET/POST /api/alerts/action/   -> handle I'm interested / Not interested / Stop
  - GET      /api/alerts/click/    -> track click & redirect to product/lot
  - POST     /api/alerts/notify/   -> admin-only 1-click notify matched buyers
"""

import html as html_lib
from django.http import HttpResponse, HttpResponseRedirect
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from AdminApp.buyer_alerts import handle_alert_action, notify_buyers_for_item
from AdminApp.models import Lot, Product
from reports.base import IsReportsAdminUser


def _wants_html(request) -> bool:
    accept = request.headers.get("Accept", "")
    return request.method == "GET" and "text/html" in accept and "application/json" not in accept


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def alert_action_view(request):
    """
    Handles interactive alert button actions (`interested`, `stop`, `stop_category`, `view`).
    """
    token = request.query_params.get("token") or (request.data.get("token") if hasattr(request, "data") else "")
    action = request.query_params.get("act") or request.query_params.get("action") or (
        request.data.get("action") if hasattr(request, "data") else "interested"
    )
    res = handle_alert_action(str(token or ""), str(action or ""))

    if res.get("redirect_url"):
        return HttpResponseRedirect(res["redirect_url"])

    if _wants_html(request):
        title = "Surplus Market Alert" if res.get("success") else "Alert Action Error"
        msg = html_lib.escape(str(res.get("message") or ""))
        ref_line = (
            f"<p><strong>Reference:</strong> {html_lib.escape(str(res['rfq_reference']))}</p>"
            if res.get("rfq_reference")
            else ""
        )
        return HttpResponse(
            f"<html><body style='font-family:Segoe UI,Arial,sans-serif;max-width:520px;margin:60px auto;padding:24px;border:1px solid #e2e8f0;border-radius:10px;'>"
            f"<h2 style='color:#062d23;margin-top:0;'>{title}</h2>"
            f"<p style='color:#334155;'>{msg}</p>{ref_line}</body></html>",
            status=res.get("status", 200),
            content_type="text/html; charset=utf-8",
        )

    return Response(res, status=res.get("status", 200))


@api_view(["GET"])
@permission_classes([AllowAny])
def alert_click_redirect_view(request):
    """
    Tracks a buyer alert link click and redirects to the product/lot listing.
    """
    token = request.query_params.get("token") or ""
    res = handle_alert_action(str(token), "view")
    if res.get("redirect_url"):
        return HttpResponseRedirect(res["redirect_url"])
    return Response(res, status=res.get("status", 400))


@api_view(["POST"])
@permission_classes([IsReportsAdminUser])
def alert_notify_buyers_view(request):
    """
    Admin-gated endpoint behind P1 Insights' 1-click "Notify these buyers" button.
    Body: {"item_type": "product"|"lot", "item_id": <int>, "threshold": 60, "dry_run": false, "force": false}
    """
    data = request.data if isinstance(request.data, dict) else {}
    item_type = str(data.get("item_type") or "product").strip().lower()
    item_id = data.get("item_id")
    threshold = int(data.get("threshold") or 60)
    dry_run = bool(data.get("dry_run", False))
    force = bool(data.get("force", False))

    if not item_id:
        return Response({"success": False, "message": "item_id is required."}, status=400)

    item = Lot.objects.filter(id=item_id).first() if item_type == "lot" else Product.objects.select_related("category", "subcategory").filter(id=item_id).first()
    if not item:
        return Response({"success": False, "message": f"{item_type} #{item_id} not found."}, status=404)

    result = notify_buyers_for_item(
        item,
        threshold=threshold,
        triggered_by=getattr(request, "admin_user", None),
        dry_run=dry_run,
        force=force,
    )
    return Response(result, status=200 if result.get("success") else 400)
