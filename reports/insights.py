"""
P1 Admin Insights & Intel Endpoint: GET /api/reports/insights

Admin-gated (IsReportsAdminUser) endpoint turning catalog & user data into
actionable supply/demand leads using AdminApp/matching.py:
  1. potential_buyers_for_supply  -> approved products/lots + top matched buyers + notify CTA
  2. potential_sellers_for_demand -> under-supplied / open-RFQ categories + matching sellers
  3. hot_leads                    -> high-interest buyers without recent RFQs & high-demand sellers
"""

from datetime import timedelta
from django.core.cache import cache
from django.db.models import Count
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from AdminApp import matching
from AdminApp.models import Lot, Product, RfqEnquiry, RfqEnquiryItem, VendorDetails
from reports.base import IsReportsAdminUser


class AdminInsightsReportView(APIView):
    permission_classes = [IsReportsAdminUser]

    def get(self, request):
        range_param = (request.query_params.get("range") or "30d").strip().lower()
        days = 7 if range_param == "7d" else (90 if range_param == "90d" else 30)
        try:
            limit = max(1, min(25, int(request.query_params.get("limit", 8))))
        except (TypeError, ValueError):
            limit = 8
        try:
            min_score = max(0, min(100, int(request.query_params.get("min_score", 40))))
        except (TypeError, ValueError):
            min_score = 40

        force_refresh = str(request.query_params.get("refresh") or "").lower() in ("1", "true", "yes")
        cache_key = f"admin_insights_payload_v1_{days}_{limit}_{min_score}"
        if not force_refresh:
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached)

        data = self.build_insights(days=days, limit=limit, min_score=min_score)
        cache.set(cache_key, data, timeout=120)
        return Response(data)

    @staticmethod
    def build_insights(days: int = 30, limit: int = 8, min_score: int = 40) -> dict:
        now = timezone.now()
        cutoff = now - timedelta(days=days)

        # 1. Potential buyers for supply (recently approved active Products + Lots)
        recent_products = list(
            Product.objects.filter(enquiry_status="APPROVED", is_active=True)
            .select_related("category", "subcategory", "vendor")
            .only(
                "id", "product_id", "product_name", "category__name", "subcategory__name",
                "brand_name", "inventory_country", "manufacturing_country", "inventory_location",
                "msrp", "liquidating_price", "current_price", "offer", "currency",
                "enquiry_status", "is_active", "date_approved", "created_at",
                "vendor__company_name", "vendor__full_name", "vendor__username",
            )
            .order_by("-date_approved", "-created_at")[:limit]
        )
        recent_lots = list(
            Lot.objects.filter(enquiry_status="approved", is_active=True)
            .defer("raw_data")
            .select_related("vendor")
            .order_by("-created_at")[: max(2, limit // 2)]
        )

        potential_buyers_for_supply = []
        for item in list(recent_products) + list(recent_lots):
            profile = matching.extract_item_profile(item)
            matched_buyers = matching.top_buyers_for(item, n=5, min_score=min_score, opt_in_only=False)
            potential_buyers_for_supply.append({
                "item_type": profile["item_type"],
                "item_id": profile["item_id"],
                "code": profile["code"],
                "title": profile["title"],
                "category": profile["category_name"],
                "region": profile["region"],
                "offer_pct": profile["offer"],
                "price": profile["price"],
                "currency": profile["currency"],
                "notify_endpoint": "/api/alerts/notify/",
                "opt_in_buyers_count": sum(1 for b in matched_buyers if b.get("opt_in")),
                "matched_buyers": [
                    {
                        "kind": b["kind"],
                        "subscriber_id": b["subscriber_id"],
                        "vendor_id": b["vendor_id"],
                        "name": b["name"],
                        "company_name": b["company_name"],
                        "email": b["email"],
                        "phone": b["phone"],
                        "opt_in": b["opt_in"],
                        "score": b["score"],
                        "reasons": b["reasons"],
                    }
                    for b in matched_buyers
                ],
            })

        # 2. Potential sellers for demand (under-supplied or open-RFQ categories)
        demand_rows = list(
            RfqEnquiryItem.objects.filter(rfq__created_at__gte=cutoff)
            .exclude(category="")
            .values("category")
            .annotate(demand_count=Count("id"))
            .order_by("-demand_count")[:limit]
        )
        supply_by_cat = {
            (r["category__name"] or "").strip().lower(): r["cnt"]
            for r in Product.objects.filter(enquiry_status="APPROVED", is_active=True, category__isnull=False)
            .values("category__name")
            .annotate(cnt=Count("id"))
        }

        potential_sellers_for_demand = []
        for dr in demand_rows:
            cat_name = dr["category"].strip()
            sup_cnt = supply_by_cat.get(cat_name.lower(), 0)
            sellers = matching.top_sellers_for(cat_name, n=5)
            potential_sellers_for_demand.append({
                "category": cat_name,
                "demand_rfq_items": dr["demand_count"],
                "active_supply_count": sup_cnt,
                "gap_signal": "Undersupplied" if sup_cnt < dr["demand_count"] else "Balanced",
                "matched_sellers": sellers,
            })

        # 3. Hot leads (active buyers with matching category interests who haven't RFQd in 30d)
        live_cat_tokens = matching._category_tokens(supply_by_cat.keys())
        recent_rfq_emails = {
            str(e).strip().lower()
            for e in RfqEnquiry.objects.filter(created_at__gte=now - timedelta(days=30)).values_list("email", flat=True)
            if e
        }
        recent_rfq_buyer_ids = set(
            RfqEnquiry.objects.filter(created_at__gte=now - timedelta(days=30), buyer_id__isnull=False)
            .values_list("buyer_id", flat=True)
        )

        hot_buyer_leads = []
        for v in VendorDetails.objects.filter(status=True, user_type__in=["BUYER", "BOTH"]).only(
            "id", "username", "full_name", "company_name", "email", "mobile_number",
            "country", "category_interested", "updated_at",
        ).order_by("-updated_at")[:120]:
            if v.id in recent_rfq_buyer_ids or (v.email and v.email.strip().lower() in recent_rfq_emails):
                continue
            b_cats = v.category_interested_list
            overlap = matching._category_tokens(b_cats).intersection(live_cat_tokens)
            if not overlap:
                continue
            hot_buyer_leads.append({
                "vendor_id": v.id,
                "user_code": v.vendor_id,
                "name": v.company_name or v.full_name or v.username,
                "email": v.email,
                "phone": v.mobile_number,
                "country": v.country,
                "matched_categories": sorted(overlap),
                "reason": "Interested in live stock categories, no RFQ in last 30 days",
            })
            if len(hot_buyer_leads) >= limit:
                break

        top_demand_cats = [d["category"] for d in demand_rows[:5]]
        hot_seller_leads = []
        if top_demand_cats:
            seen_sellers = set()
            for d_cat in top_demand_cats:
                for s in matching.top_sellers_for(d_cat, n=3):
                    if s["vendor_id"] in seen_sellers:
                        continue
                    seen_sellers.add(s["vendor_id"])
                    hot_seller_leads.append({
                        **s,
                        "demand_category": d_cat,
                        "reason": f"Supplies high-demand category '{d_cat}'",
                    })
                    if len(hot_seller_leads) >= limit:
                        break
                if len(hot_seller_leads) >= limit:
                    break

        return {
            "generated_at": now.isoformat(),
            "range": f"{days}d",
            "potential_buyers_for_supply": potential_buyers_for_supply,
            "potential_sellers_for_demand": potential_sellers_for_demand,
            "hot_leads": {
                "buyers": hot_buyer_leads,
                "sellers": hot_seller_leads,
            },
        }
