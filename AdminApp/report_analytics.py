"""
Report and Business Intelligence Analytics Engine.
Implements the 4 core pillars defined in 'Report and Analysis.docx':
  1. Products & Lots Inventory Intelligence (Available by Cat/Subcat, Pending Approvals, Comparative Submissions)
  2. Category & Sub-Category Rankings (Quantity, Valuation, Most Viewed, RFQs, Submissions, Sales)
  3. Users, Companies & Partnerships Intelligence (Comparative Registrations, Demographics, Category Interests)
  4. Geography & Regional Analytics (Catalog by Country, Regional Demand, Sales, Buyer/Seller Densities)
"""

import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List

from django.core.cache import cache
from django.db.models import Avg, Count, F, Q, Sum, Value, DecimalField
from django.db.models.functions import Coalesce
from django.utils import timezone

from AdminApp.models import (
    ContactUsEnquiry,
    Lot,
    LotProduct,
    MainCategory,
    PartnershipEnquiry,
    Product,
    RfqEnquiry,
    RfqEnquiryItem,
    SubCategory,
    VendorDetails,
)

logger = logging.getLogger(__name__)

# Regional Geographic Mapping
REGION_MAPPING = {
    "United Arab Emirates": "GCC / Middle East",
    "Saudi Arabia": "GCC / Middle East",
    "Qatar": "GCC / Middle East",
    "Oman": "GCC / Middle East",
    "Kuwait": "GCC / Middle East",
    "Bahrain": "GCC / Middle East",
    "Egypt": "GCC / Middle East",
    "Lebanon": "GCC / Middle East",
    "Jordan": "GCC / Middle East",
    "India": "South Asia",
    "Pakistan": "South Asia",
    "Bangladesh": "South Asia",
    "Sri Lanka": "South Asia",
    "United States": "North America",
    "Canada": "North America",
    "Mexico": "North America",
    "United Kingdom": "Europe",
    "Germany": "Europe",
    "France": "Europe",
    "Italy": "Europe",
    "Spain": "Europe",
    "Netherlands": "Europe",
    "New Zealand": "Asia Pacific",
    "Australia": "Asia Pacific",
    "Singapore": "Asia Pacific",
    "China": "Asia Pacific",
}

def get_region_for_country(country_name: str) -> str:
    if not country_name:
        return "Unspecified / Global"
    country_clean = country_name.strip()
    return REGION_MAPPING.get(country_clean, "Rest of World")


# ==============================================================================
# 1. Products & Lots Inventory Intelligence
# ==============================================================================
def get_products_comparative_analytics(now=None) -> Dict[str, Any]:
    """
    Computes products and lots availability, pending review status, and
    comparative submission activity across Last Week, Last Month, and Last Quarter.
    """
    if now is None:
        now = timezone.now()

    w_start = now - timedelta(days=7)
    m_start = now - timedelta(days=30)
    q_start = now - timedelta(days=90)

    # 1. Product Global KPI Metrics
    prod_kpis = Product.objects.aggregate(
        total_available=Count("id", filter=Q(is_active=True)),
        total_units_available=Coalesce(Sum("quantity", filter=Q(is_active=True)), Value(0)),
        pending_approval=Count("id", filter=Q(enquiry_status__in=["pending", "PENDING", "CORRECTION_NEEDED"])),
        sub_week=Count("id", filter=Q(created_at__gte=w_start)),
        sub_month=Count("id", filter=Q(created_at__gte=m_start)),
        sub_quarter=Count("id", filter=Q(created_at__gte=q_start)),
    )

    # 2. Lot Global KPI Metrics
    lot_kpis = Lot.objects.aggregate(
        total_available=Count("id", filter=Q(is_active=True)),
        total_units_available=Coalesce(Sum("total_units_quantity", filter=Q(is_active=True)), Value(0)),
        pending_approval=Count("id", filter=Q(enquiry_status__in=["pending", "PENDING"])),
        sub_week=Count("id", filter=Q(created_at__gte=w_start)),
        sub_month=Count("id", filter=Q(created_at__gte=m_start)),
        sub_quarter=Count("id", filter=Q(created_at__gte=q_start)),
    )

    # 3. Sub-Category Wise Breakdown for Products (Available & Comparative Submissions) in 1 Query
    prod_cat_subcat_qs = (
        Product.objects.filter(category__isnull=False)
        .filter(Q(is_active=True) | Q(created_at__gte=q_start))
        .values("category_id", "category__name", "subcategory_id", "subcategory__name")
        .annotate(
            available_count=Count("id", filter=Q(is_active=True)),
            total_units=Coalesce(Sum("quantity", filter=Q(is_active=True)), Value(0)),
            week_count=Count("id", filter=Q(created_at__gte=w_start)),
            month_count=Count("id", filter=Q(created_at__gte=m_start)),
            quarter_count=Count("id", filter=Q(created_at__gte=q_start)),
            pending_count=Count("id", filter=Q(enquiry_status__in=["pending", "PENDING", "CORRECTION_NEEDED"])),
        )
    )

    prod_breakdown = [
        {
            "category_id": item["category_id"],
            "category_name": item["category__name"] or "Uncategorized",
            "subcategory_id": item["subcategory_id"],
            "subcategory_name": item["subcategory__name"] or "General / All",
            "available_count": item["available_count"],
            "available_units": item["total_units"],
            "pending_approval": item["pending_count"],
            "submitted_week": item["week_count"],
            "submitted_month": item["month_count"],
            "submitted_quarter": item["quarter_count"],
        }
        for item in prod_cat_subcat_qs
    ]
    prod_breakdown.sort(key=lambda x: (x["available_count"], x["submitted_quarter"]), reverse=True)

    # 4. Category & Allocation Wise Breakdown for Lots (Available & Comparative Submissions)
    lot_category_map = {}
    for lot in Lot.objects.only("id", "is_active", "enquiry_status", "total_units_quantity", "category_allocations", "created_at"):
        # Extract category name
        cat_name = "Wholesale Lots / Mixed"
        sub_name = "General Surplus Pallets"
        allocs = lot.category_allocations or []
        if isinstance(allocs, list) and len(allocs) > 0 and isinstance(allocs[0], dict):
            first_alloc = allocs[0]
            cat_name = (
                first_alloc.get("category_name")
                or first_alloc.get("category")
                or first_alloc.get("main_category_name")
                or cat_name
            )
            sub_name = first_alloc.get("subcategory_name") or sub_name
        elif isinstance(allocs, str) and allocs.strip():
            cat_name = allocs.strip()

        key = (cat_name, sub_name)
        if key not in lot_category_map:
            lot_category_map[key] = {
                "category_id": None,
                "category_name": cat_name,
                "subcategory_id": None,
                "subcategory_name": sub_name,
                "available_count": 0,
                "available_quantity": 0,
                "pending_approval": 0,
                "submitted_week": 0,
                "submitted_month": 0,
                "submitted_quarter": 0,
            }

        entry = lot_category_map[key]
        if lot.is_active:
            entry["available_count"] += 1
            entry["available_quantity"] += (lot.total_units_quantity or 0)
        if (lot.enquiry_status or "").lower() in ["pending", "correction_needed"]:
            entry["pending_approval"] += 1
        if lot.created_at:
            if lot.created_at >= w_start:
                entry["submitted_week"] += 1
            if lot.created_at >= m_start:
                entry["submitted_month"] += 1
            if lot.created_at >= q_start:
                entry["submitted_quarter"] += 1

    lot_breakdown = list(lot_category_map.values())
    lot_breakdown.sort(key=lambda x: (x["available_count"], x["submitted_quarter"]), reverse=True)

    return {
        "prod_kpis": prod_kpis,
        "lot_kpis": lot_kpis,
        "products_breakdown": prod_breakdown,
        "lots_breakdown": lot_breakdown,
    }


# ==============================================================================
# 2. Category & Sub-Category Rankings (6 Dimensions)
# ==============================================================================
def get_category_rankings_analytics() -> Dict[str, Any]:
    """
    Computes top-to-bottom rankings across categories and sub-categories for:
      1. Quantity Ranking (Highest quantity / unit volume)
      2. Valuation Ranking (Highest inventory dollar value)
      3. Engagement / Views Ranking (Highest views / clicks)
      4. RFQ Demand Ranking (Highest buyer RFQ demand)
      5. Submission Activity Ranking (Highest new listings)
      6. Sales Ranking (Highest accepted deal volume / proforma value)
    Optimized: Consolidates 7 sequential queries into 2 queries.
    """
    now = timezone.now()
    sub_window = now - timedelta(days=90)

    # 1. Product Dimensions (Quantity, Valuation, Views, Submissions, Category Summary) in 1 query
    prod_grouped = list(
        Product.objects.filter(category__isnull=False)
        .values("category_id", "category__name", "subcategory_id", "subcategory__name")
        .annotate(
            active_count=Count("id", filter=Q(is_active=True)),
            total_units=Coalesce(Sum("quantity", filter=Q(is_active=True)), Value(0)),
            total_val=Coalesce(Sum(
                Coalesce("current_price", "liquidating_price", Value(0), output_field=DecimalField()) * F("quantity"),
                filter=Q(is_active=True)
            ), Value(Decimal("0.00"), output_field=DecimalField())),
            total_views=Coalesce(Sum("views_count"), Value(0)),
            recent_submissions=Count("id", filter=Q(created_at__gte=sub_window)),
            total_submissions=Count("id"),
        )
    )

    qty_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "total_units": x["total_units"],
                "listings_count": x["active_count"],
            }
            for x in prod_grouped if x["active_count"] > 0
        ],
        key=lambda x: x["total_units"],
        reverse=True
    )[:15]

    val_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "total_val": x["total_val"],
                "listings_count": x["active_count"],
            }
            for x in prod_grouped if x["active_count"] > 0
        ],
        key=lambda x: x["total_val"],
        reverse=True
    )[:15]

    views_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "total_views": x["total_views"],
                "listings_count": x["total_submissions"],
            }
            for x in prod_grouped
        ],
        key=lambda x: x["total_views"],
        reverse=True
    )[:15]

    sub_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "recent_submissions": x["recent_submissions"],
                "total_submissions": x["total_submissions"],
            }
            for x in prod_grouped
        ],
        key=lambda x: x["recent_submissions"],
        reverse=True
    )[:15]

    # Category summary aggregated in-memory
    cat_summary_map = {}
    for x in prod_grouped:
        if x["active_count"] <= 0 and x["total_submissions"] <= 0:
            continue
        c_id = x["category_id"]
        c_name = x["category__name"] or "Uncategorized"
        if c_id not in cat_summary_map:
            cat_summary_map[c_id] = {
                "category_id": c_id,
                "category__name": c_name,
                "total_products": 0,
                "total_units": 0,
                "total_value": Decimal("0.00"),
                "total_views": 0,
            }
        cat_summary_map[c_id]["total_products"] += x["active_count"]
        cat_summary_map[c_id]["total_units"] += x["total_units"]
        cat_summary_map[c_id]["total_value"] += x["total_val"]
        cat_summary_map[c_id]["total_views"] += x["total_views"]

    category_summary = sorted(cat_summary_map.values(), key=lambda x: x["total_value"], reverse=True)[:12]

    # 2. RFQ Demand & Sales Ranking in 1 Query
    rfq_grouped = list(
        RfqEnquiryItem.objects.filter(product__isnull=False, product__category__isnull=False)
        .values(
            category_id=F("product__category_id"),
            category__name=F("product__category__name"),
            subcategory_id=F("product__subcategory_id"),
            subcategory__name=F("product__subcategory__name"),
        )
        .annotate(
            rfq_count=Count("id"),
            total_rfq_qty=Coalesce(Sum("quantity"), Value(0)),
            deal_count=Count("id", filter=Q(rfq__status__in=["ACCEPTED", "QUOTED", "accepted", "quoted"])),
            accepted_amount=Coalesce(Sum("rfq__proforma_amount", filter=Q(rfq__status__in=["ACCEPTED", "QUOTED", "accepted", "quoted"])), Value(Decimal("0.00"), output_field=DecimalField())),
        )
    )

    rfq_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "rfq_count": x["rfq_count"],
                "total_rfq_qty": x["total_rfq_qty"],
            }
            for x in rfq_grouped
        ],
        key=lambda x: x["rfq_count"],
        reverse=True
    )[:15]

    sales_ranking = sorted(
        [
            {
                "category_id": x["category_id"],
                "category__name": x["category__name"],
                "subcategory_id": x["subcategory_id"],
                "subcategory__name": x["subcategory__name"],
                "deal_count": x["deal_count"],
                "accepted_amount": x["accepted_amount"],
            }
            for x in rfq_grouped if x["deal_count"] > 0
        ],
        key=lambda x: x["deal_count"],
        reverse=True
    )[:15]

    return {
        "quantity_ranking": qty_ranking,
        "valuation_ranking": val_ranking,
        "views_ranking": views_ranking,
        "rfq_ranking": rfq_ranking,
        "submission_ranking": sub_ranking,
        "sales_ranking": sales_ranking,
        "category_summary": category_summary,
    }


# ==============================================================================
# 3. Users, Companies & Partnerships Intelligence
# ==============================================================================
PLACEHOLDER_COMPANY_REGEX = r"^\s*(?:n/?a|n\.a\.|none|null|nil|-+|individual(?:\s+(?:buyer|seller))?|personal|self)?\s*$"

# Strictly classify Companies vs Individuals:
# - Individuals (account_entity_type='INDIVIDUAL') never count as a company.
# - Placeholder/empty company names ('', 'N/A', 'NA', '-', 'None', 'Individual', etc.) are not valid companies.
VALID_COMPANY_Q = (
    Q(account_entity_type__iexact="COMPANY")
    & Q(company_name__isnull=False)
    & ~Q(company_name__iregex=PLACEHOLDER_COMPANY_REGEX)
)


def is_valid_company(account_entity_type: str, company_name: str) -> bool:
    """Return True only if entity is not INDIVIDUAL and company_name is non-empty and non-placeholder."""
    if str(account_entity_type or "").strip().upper() == "INDIVIDUAL":
        return False
    comp = str(company_name or "").strip().lower()
    if not comp or comp in (
        "n/a", "na", "n.a.", "-", "--", "none", "null", "nil",
        "individual", "individual buyer", "individual seller", "personal", "self",
    ):
        return False
    return True


def get_users_comparative_analytics(now=None) -> Dict[str, Any]:
    """
    Computes user registration totals, buyer/seller/both splits, comparative growth
    (week vs month vs quarter), company registrations, partnership requests, and
    buyer/seller category interest rankings.
    Individuals (account_entity_type='INDIVIDUAL') are never counted as companies.
    """
    if now is None:
        now = timezone.now()

    w_start = now - timedelta(days=7)
    m_start = now - timedelta(days=30)
    q_start = now - timedelta(days=90)

    # 1. Total Counts & Role Breakdown
    u_agg = VendorDetails.objects.aggregate(
        total_users=Count("id"),
        total_buyers=Count("id", filter=Q(user_type__iexact="BUYER")),
        total_sellers=Count("id", filter=Q(user_type__iexact="SELLER")),
        total_both=Count("id", filter=Q(user_type__iexact="BOTH")),
        # Comparative Signups
        reg_week=Count("id", filter=Q(created_at__gte=w_start)),
        reg_month=Count("id", filter=Q(created_at__gte=m_start)),
        reg_quarter=Count("id", filter=Q(created_at__gte=q_start)),
        # Companies vs Individuals
        total_companies=Count("id", filter=VALID_COMPANY_Q),
        total_individuals=Count("id", filter=Q(account_entity_type__iexact="INDIVIDUAL")),
        # Companies Comparative
        companies_week=Count("id", filter=VALID_COMPANY_Q & Q(created_at__gte=w_start)),
        companies_month=Count("id", filter=VALID_COMPANY_Q & Q(created_at__gte=m_start)),
        companies_quarter=Count("id", filter=VALID_COMPANY_Q & Q(created_at__gte=q_start)),
        # Companies as Buyer vs Seller
        company_buyers_week=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["BUYER", "BOTH"]) & Q(created_at__gte=w_start)),
        company_buyers_month=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["BUYER", "BOTH"]) & Q(created_at__gte=m_start)),
        company_buyers_quarter=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["BUYER", "BOTH"]) & Q(created_at__gte=q_start)),
        company_sellers_week=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["SELLER", "BOTH"]) & Q(created_at__gte=w_start)),
        company_sellers_month=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["SELLER", "BOTH"]) & Q(created_at__gte=m_start)),
        company_sellers_quarter=Count("id", filter=VALID_COMPANY_Q & Q(user_type__in=["SELLER", "BOTH"]) & Q(created_at__gte=q_start)),
    )

    # 2. Partnership Requests Comparative
    part_agg = PartnershipEnquiry.objects.aggregate(
        total_partnerships=Count("id"),
        part_week=Count("id", filter=Q(created_at__gte=w_start)),
        part_month=Count("id", filter=Q(created_at__gte=m_start)),
        part_quarter=Count("id", filter=Q(created_at__gte=q_start)),
    )

    # 3. Category Interest Rankings (Buyers & Sellers)
    # Parse category_interested JSON field across vendors
    category_interest_counts = {}
    for user in VendorDetails.objects.only("user_type", "category_interested"):
        cats = user.category_interested or []
        if isinstance(cats, str):
            cats = [cats]
        for cat_item in cats:
            if not cat_item:
                continue
            c_name = str(cat_item).strip()
            if c_name not in category_interest_counts:
                category_interest_counts[c_name] = {"category": c_name, "buyers": 0, "sellers": 0, "total": 0}
            u_role = (user.user_type or "").upper()
            if u_role in ["BUYER", "BOTH"]:
                category_interest_counts[c_name]["buyers"] += 1
            if u_role in ["SELLER", "BOTH"]:
                category_interest_counts[c_name]["sellers"] += 1
            category_interest_counts[c_name]["total"] += 1

    category_interest_rankings = sorted(
        category_interest_counts.values(), key=lambda x: x["total"], reverse=True
    )[:10]

    return {
        "user_kpis": u_agg,
        "partnership_kpis": part_agg,
        "category_interest_rankings": category_interest_rankings,
    }


# ==============================================================================
# 4. Geography & Regional Analytics
# ==============================================================================
def get_geography_analytics() -> Dict[str, Any]:
    """
    Computes geographic and regional distributions:
      - Available products & lots by country
      - Most viewed categories per country
      - Submission rankings country-wise and region-wise
      - RFQ demand rankings country-wise and region-wise
      - Sales rankings country-wise and region-wise
      - Buyers vs sellers distribution across countries and regions
    """
    # 1. Products & Units by Country
    prod_country_qs = (
        Product.objects.filter(is_active=True)
        .exclude(inventory_country__isnull=True)
        .exclude(inventory_country="")
        .values("inventory_country")
        .annotate(
            product_count=Count("id"),
            total_units=Coalesce(Sum("quantity"), Value(0)),
            total_views=Coalesce(Sum("views_count"), Value(0)),
        )
        .order_by("-product_count")
    )

    # 2. Lots by Country
    lot_country_map = {}
    for lc in (
        Lot.objects.filter(is_active=True)
        .exclude(inventory_country__isnull=True)
        .exclude(inventory_country="")
        .values("inventory_country")
        .annotate(lot_count=Count("id"), lot_units=Coalesce(Sum("total_units_quantity"), Value(0)))
    ):
        lot_country_map[lc["inventory_country"]] = lc

    # 3. User distribution (Buyers vs Sellers) & category interests by Country in 1 query
    user_country_map = {}
    cat_by_country = {}
    for c, u_type_raw, cats_raw in (
        VendorDetails.objects.exclude(country__isnull=True)
        .exclude(country="")
        .values_list("country", "user_type", "category_interested")
    ):
        if c not in user_country_map:
            user_country_map[c] = {"country": c, "buyers": 0, "sellers": 0, "total_users": 0}
        user_country_map[c]["total_users"] += 1
        u_type = str(u_type_raw or "").upper()
        if u_type in ("BUYER", "BOTH"):
            user_country_map[c]["buyers"] += 1
        if u_type in ("SELLER", "BOTH"):
            user_country_map[c]["sellers"] += 1

        cats = cats_raw or []
        if isinstance(cats, str):
            cats = [cats]
        if c not in cat_by_country:
            cat_by_country[c] = {}
        for cat in cats:
            if cat:
                cat_by_country[c][cat] = cat_by_country[c].get(cat, 0) + 1

    # 3b. RFQ & Sales Demand by Country
    rfq_country_map = {}
    for rc in (
        RfqEnquiry.objects.exclude(country__isnull=True)
        .exclude(country="")
        .values("country")
        .annotate(
            rfq_count=Count("id"),
            rfq_units=Coalesce(Sum("total_units"), Value(0)),
            deals_closed=Count("id", filter=Q(status__iexact="ACCEPTED")),
            sales_amount=Coalesce(Sum("proforma_amount", filter=Q(status__iexact="ACCEPTED")), Value(Decimal("0.00"), output_field=DecimalField())),
        )
    ):
        rfq_country_map[rc["country"]] = rc

    # 4. Country Level Aggregations
    country_analytics = []
    seen_countries = set()
    for pc in prod_country_qs:
        c_name = pc["inventory_country"]
        seen_countries.add(c_name)
        lc_data = lot_country_map.get(c_name, {})
        uc_data = user_country_map.get(c_name, {})
        rc_data = rfq_country_map.get(c_name, {})
        reg_name = get_region_for_country(c_name)

        # Top category by user preference
        user_cats = cat_by_country.get(c_name, {})
        top_user_cat = max(user_cats.items(), key=lambda x: x[1])[0] if user_cats else "General"

        country_analytics.append({
            "country": c_name,
            "region": reg_name,
            "products_count": pc["product_count"],
            "product_units": pc["total_units"],
            "views_count": pc["total_views"],
            "lots_count": lc_data.get("lot_count", 0),
            "lot_units": lc_data.get("lot_units", 0),
            "buyers_count": uc_data.get("buyers", 0),
            "sellers_count": uc_data.get("sellers", 0),
            "total_users": uc_data.get("total_users", 0),
            "rfq_count": rc_data.get("rfq_count", 0),
            "rfq_units": rc_data.get("rfq_units", 0),
            "deals_closed": rc_data.get("deals_closed", 0),
            "sales_amount": rc_data.get("sales_amount", Decimal("0.00")),
            "top_user_category": top_user_cat,
        })

    # Include countries that have users, lots, or RFQs but no single products yet
    all_other_countries = set(user_country_map.keys()) | set(lot_country_map.keys()) | set(rfq_country_map.keys())
    for c_name in all_other_countries:
        if c_name not in seen_countries:
            seen_countries.add(c_name)
            lc_data = lot_country_map.get(c_name, {})
            uc_data = user_country_map.get(c_name, {})
            rc_data = rfq_country_map.get(c_name, {})
            reg_name = get_region_for_country(c_name)

            user_cats = cat_by_country.get(c_name, {})
            top_user_cat = max(user_cats.items(), key=lambda x: x[1])[0] if user_cats else "General"

            country_analytics.append({
                "country": c_name,
                "region": reg_name,
                "products_count": 0,
                "product_units": 0,
                "views_count": 0,
                "lots_count": lc_data.get("lot_count", 0),
                "lot_units": lc_data.get("lot_units", 0),
                "buyers_count": uc_data.get("buyers", 0),
                "sellers_count": uc_data.get("sellers", 0),
                "total_users": uc_data.get("total_users", 0),
                "rfq_count": rc_data.get("rfq_count", 0),
                "rfq_units": rc_data.get("rfq_units", 0),
                "deals_closed": rc_data.get("deals_closed", 0),
                "sales_amount": rc_data.get("sales_amount", Decimal("0.00")),
                "top_user_category": top_user_cat,
            })

    country_analytics.sort(key=lambda x: (x["products_count"] + x["lots_count"], x["total_users"]), reverse=True)

    # 5. Region-wise Aggregations
    region_summary = {}
    for ca in country_analytics:
        reg = ca["region"]
        if reg not in region_summary:
            region_summary[reg] = {
                "region": reg,
                "countries_count": 0,
                "products_count": 0,
                "product_units": 0,
                "lots_count": 0,
                "lot_units": 0,
                "views_count": 0,
                "buyers_count": 0,
                "sellers_count": 0,
                "total_users": 0,
                "rfq_count": 0,
                "rfq_units": 0,
                "deals_closed": 0,
                "sales_amount": Decimal("0.00"),
            }
        region_summary[reg]["countries_count"] += 1
        region_summary[reg]["products_count"] += ca["products_count"]
        region_summary[reg]["product_units"] += ca["product_units"]
        region_summary[reg]["lots_count"] += ca["lots_count"]
        region_summary[reg]["lot_units"] += ca.get("lot_units", 0)
        region_summary[reg]["views_count"] += ca["views_count"]
        region_summary[reg]["buyers_count"] += ca["buyers_count"]
        region_summary[reg]["sellers_count"] += ca["sellers_count"]
        region_summary[reg]["total_users"] += ca["total_users"]
        region_summary[reg]["rfq_count"] += ca["rfq_count"]
        region_summary[reg]["rfq_units"] += ca["rfq_units"]
        region_summary[reg]["deals_closed"] += ca["deals_closed"]
        region_summary[reg]["sales_amount"] += ca["sales_amount"]

    region_analytics = sorted(region_summary.values(), key=lambda x: x["products_count"], reverse=True)

    # 5b. Document Geography Rankings (Submissions, RFQ, Sales country-wise & region-wise)
    submission_ranking_country = sorted(country_analytics, key=lambda x: (x["products_count"] + x["lots_count"]), reverse=True)
    submission_ranking_region = sorted(region_analytics, key=lambda x: (x["products_count"] + x["lots_count"]), reverse=True)
    rfq_ranking_country = sorted(country_analytics, key=lambda x: (x["rfq_count"], x["rfq_units"]), reverse=True)
    rfq_ranking_region = sorted(region_analytics, key=lambda x: (x["rfq_count"], x["rfq_units"]), reverse=True)
    sales_ranking_country = sorted(country_analytics, key=lambda x: (x["deals_closed"], x["sales_amount"]), reverse=True)
    sales_ranking_region = sorted(region_analytics, key=lambda x: (x["deals_closed"], x["sales_amount"]), reverse=True)

    # Category with highest users geography-wise
    category_highest_users_geo = []
    for c_name, u_dict in cat_by_country.items():
        if u_dict:
            top_c = max(u_dict.items(), key=lambda x: x[1])
            category_highest_users_geo.append({
                "country": c_name,
                "region": get_region_for_country(c_name),
                "category": top_c[0],
                "users_count": top_c[1],
            })
    category_highest_users_geo.sort(key=lambda x: x["users_count"], reverse=True)

    # 6. Top Viewed Category per Country
    top_cat_by_country = list(
        Product.objects.filter(is_active=True, category__isnull=False)
        .exclude(inventory_country__isnull=True)
        .exclude(inventory_country="")
        .values("inventory_country", "category__name")
        .annotate(
            cat_views=Sum("views_count"),
            cat_products=Count("id")
        )
        .order_by("inventory_country", "-cat_views", "-cat_products")
    )
    # Deduplicate to pick top category for each country
    country_top_categories = {}
    for row in top_cat_by_country:
        c = row["inventory_country"]
        if c not in country_top_categories:
            country_top_categories[c] = {
                "country": c,
                "category_name": row["category__name"],
                "views": row["cat_views"] or 0,
                "products": row["cat_products"],
            }

    # 7. Products of each Category & Sub-Category from each Country
    products_by_country_category = list(
        Product.objects.filter(is_active=True, category__isnull=False)
        .exclude(inventory_country__isnull=True)
        .exclude(inventory_country="")
        .values("inventory_country", "category__name", "subcategory__name")
        .annotate(
            products_count=Count("id"),
            total_units=Coalesce(Sum("quantity"), Value(0)),
        )
        .order_by("inventory_country", "-products_count")
    )

    # 8. Country-wise Where Are Most Sellers & Buyers From (extracted in-memory from user_country_map)
    top_seller_countries = sorted(
        [{"country": c, "seller_count": d.get("sellers", 0)} for c, d in user_country_map.items() if d.get("sellers", 0) > 0],
        key=lambda x: x["seller_count"],
        reverse=True
    )[:10]

    top_buyer_countries = sorted(
        [{"country": c, "buyer_count": d.get("buyers", 0)} for c, d in user_country_map.items() if d.get("buyers", 0) > 0],
        key=lambda x: x["buyer_count"],
        reverse=True
    )[:10]

    return {
        "country_analytics": country_analytics,
        "region_analytics": region_analytics,
        "country_top_categories": list(country_top_categories.values())[:12],
        "products_by_country_category": products_by_country_category,
        "top_seller_countries": top_seller_countries,
        "top_buyer_countries": top_buyer_countries,
        "submission_ranking_country": submission_ranking_country[:15],
        "submission_ranking_region": submission_ranking_region,
        "rfq_ranking_country": rfq_ranking_country[:15],
        "rfq_ranking_region": rfq_ranking_region,
        "sales_ranking_country": sales_ranking_country[:15],
        "sales_ranking_region": sales_ranking_region,
        "category_highest_users_geo": category_highest_users_geo[:15],
    }


# ==============================================================================
# 5. Master Aggregator Bundle
# ==============================================================================
def get_full_report_and_analysis_bundle(period: str = "30d", force_refresh: bool = False) -> Dict[str, Any]:
    """
    Consolidates Products, Category Rankings, Users, and Geography into one
    master analytics bundle with multi-threaded parallel execution and intelligent caching
    for instant dashboard loads.
    """
    from concurrent.futures import ThreadPoolExecutor
    from django.db import close_old_connections

    cache_key = "report_and_analysis_core_v4"
    core = None if force_refresh else cache.get(cache_key)
    if core is None:
        now = timezone.now()

        def _run_db(fn, *fn_args):
            try:
                return fn(*fn_args)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as executor:
            f_prod = executor.submit(_run_db, get_products_comparative_analytics, now)
            f_cat = executor.submit(_run_db, get_category_rankings_analytics)
            f_usr = executor.submit(_run_db, get_users_comparative_analytics, now)
            f_geo = executor.submit(_run_db, get_geography_analytics)

            core = {
                "products": f_prod.result(),
                "categories": f_cat.result(),
                "users": f_usr.result(),
                "geography": f_geo.result(),
                "generated_at": now.strftime("%Y-%m-%d %H:%M:%S UTC"),
            }
        cache.set(cache_key, core, timeout=1800)  # 30 minutes cache; invalidated on Product/Lot mutations

    return {**core, "period": period}
