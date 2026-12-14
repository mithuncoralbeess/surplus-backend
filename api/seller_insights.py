"""
P2 Seller-Facing Insights Endpoint: GET /api/insights/seller/

Returns strictly aggregate, anonymised buyer demand counts, regional demand nudges,
and per-listing matching buyer counts for the authenticated/specified seller.
Never returns buyer names, emails, phones, or company names.
"""

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from AdminApp import matching
from api.views import _resolve_vendor_from_param


@api_view(["GET"])
@permission_classes([AllowAny])
def seller_insights_view(request):
    vendor_param = (
        request.query_params.get("vendor_id")
        or request.query_params.get("user_id")
        or request.query_params.get("email")
        or request.headers.get("X-Vendor-Id")
        or request.headers.get("X-User-Id")
        or request.headers.get("Vendor-Id")
        or request.headers.get("User-Id")
    )
    if not vendor_param and getattr(request, "user", None) and request.user.is_authenticated:
        vendor_param = request.user.email

    vendor = _resolve_vendor_from_param(vendor_param)
    if not vendor:
        return Response(
            {"success": False, "message": "Seller/vendor account could not be resolved."},
            status=400,
        )

    payload = matching.demand_for_seller(vendor)
    return Response({"success": True, **payload}, status=200)
