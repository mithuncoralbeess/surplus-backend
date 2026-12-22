"""
Reports Module Views.
Implements:
  - ProductsReportView (/api/reports/products)
  - LotsReportView (/api/reports/lots) + LotItemsDrilldownView (/api/reports/lots/<id>/items)
  - UsersReportView (/api/reports/users)
  - RfqsReportView (/api/reports/rfqs) + RfqItemsDrilldownView (/api/reports/rfqs/<id>/items)
  - AuctionsReportView (/api/reports/auctions)
  - EnquiriesReportView (/api/reports/enquiries) - unified cross-table leads inbox
  - SummaryReportView (/api/reports/summary) - Command Center with 60s cache
"""

import csv
import io
import logging
from datetime import timedelta
from decimal import Decimal
from typing import Any, Dict, List

from django.core.cache import cache
from django.db import connection
from django.db.models import (
    Avg, BooleanField, Case, Count, DecimalField, F, Min, Q, Sum, TextField, Value, When,
)
from django.db.models.functions import Cast, Coalesce, NullIf
from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.views import APIView

from AdminApp.models import (
    Auction,
    ContactUsEnquiry,
    Lot,
    LotBatchEnquiry,
    LotProduct,
    PartnershipEnquiry,
    Product,
    RfqEnquiry,
    RfqEnquiryItem,
    SellerProductEnquiry,
    VendorDetails,
)
from .base import (
    IsReportsAdminUser,
    ReportListView,
    ReportsPagination,
    parse_report_date_bound,
    since,
)
from .serializers import (
    AuctionReportSerializer,
    LotProductDrilldownSerializer,
    LotReportSerializer,
    ProductReportSerializer,
    RfqEnquiryItemSerializer,
    RfqReportSerializer,
    UserReportSerializer,
)

logger = logging.getLogger(__name__)


# ==============================================================================
# 1. Products Report
# ==============================================================================
class ProductsReportView(ReportListView):
    """
    Products Report Endpoint: GET /api/reports/products
    Segments: needs_approval, live, declined, all
    """

    model = Product
    serializer_class = ProductReportSerializer
    DATE_FIELDS = ["created_at", "date_approved"]

    SEGMENTS = {
        "needs_approval": {
            "q": Q(enquiry_status__in=["PENDING", "CORRECTION_NEEDED"]),
            "sort": "created_at",
        },
        "live": {
            "q": Q(enquiry_status="APPROVED", is_active=True),
            "sort": "-created_at",
        },
        "declined": {
            "q": Q(enquiry_status="DECLINED"),
            "sort": "-created_at",
        },
        "all": {
            "sort": "-created_at",
        },
    }

    FILTERS = {
        "search": lambda v: (
            Q(product_name__icontains=v)
            | Q(product_id__icontains=v)
            | Q(brand_name__icontains=v)
            | Q(model_no__icontains=v)
            | Q(product_code__icontains=v)
        ),
        "category": lambda v: Q(category_id=v),
        "subcategory": lambda v: Q(subcategory_id=v),
        "brand": lambda v: Q(brand_name__iexact=v),
        "country": lambda v: Q(inventory_country=v) | Q(manufacturing_country=v),
        "price_min": lambda v: Q(current_price__gte=v),
        "price_max": lambda v: Q(current_price__lte=v),
        "qty_min": lambda v: Q(quantity__gte=v),
        "qty_max": lambda v: Q(quantity__lte=v),
        "intake": lambda v: Q(intake_channel=v),
        "flag": lambda v: Q(**{f"is_{v}": True}),
        "msrp_min": lambda v: Q(msrp__gte=v),
        "msrp_max": lambda v: Q(msrp__lte=v),
        "offer_min": lambda v: Q(offer__gte=v),
        "currency": lambda v: Q(currency=v),
        "vendor": lambda v: Q(vendor_id=v),
        "certificate": lambda v: Q(third_party_certificate=(v.lower() in ("yes", "true", "1"))),
    }

    export_fields = [
        ("ID", "id"),
        ("Product ID", "product_id"),
        ("Name", "name"),
        ("Category", "category"),
        ("Subcategory", "subcategory"),
        ("Brand", "brand"),
        ("Quantity", "qty"),
        ("Buyer Price", "buyer_price"),
        ("MSRP", "msrp"),
        ("Offer", "offer"),
        ("Currency", "currency"),
        ("Country", "inventory_country"),
        ("Age (Days)", "age_days"),
        ("Status", "status"),
        ("Vendor", "vendor"),
        ("Created At", "created_at"),
    ]

    def base_qs(self):
        return (
            Product.objects.select_related("vendor", "category", "subcategory")
            .prefetch_related("images")
        )


# ==============================================================================
# 2. Lots Report & Drilldown
# ==============================================================================
class LotsReportView(ReportListView):
    """
    Lots Report Endpoint: GET /api/reports/lots
    Segments: pending, live, declined, all
    """

    model = Lot
    serializer_class = LotReportSerializer
    DATE_FIELDS = ["created_at"]

    SEGMENTS = {
        "pending": {
            "q": Q(enquiry_status="pending"),
            "sort": "created_at",
        },
        "live": {
            "q": Q(enquiry_status="approved", is_active=True),
            "sort": "-created_at",
        },
        "declined": {
            "q": Q(enquiry_status="declined"),
            "sort": "-created_at",
        },
        "all": {
            "sort": "-created_at",
        },
    }

    FILTERS = {
        "search": lambda v: (
            Q(title__icontains=v)
            | Q(lot_number__icontains=v)
            | Q(key_brands_included__icontains=v)
        ),
        "condition": lambda v: Q(condition__icontains=v),
        "source": lambda v: Q(source_type__icontains=v),
        "sale_method": lambda v: Q(sale_method=v),
        "load_type": lambda v: Q(load_type=v),
        "country": lambda v: Q(inventory_country=v),
        "value_min": lambda v: Q(total_est_retail_value_msrp__gte=v),
        "value_max": lambda v: Q(total_est_retail_value_msrp__lte=v),
        "ask_min": lambda v: Q(ask_price_surplus_payout__gte=v),
        "ask_max": lambda v: Q(ask_price_surplus_payout__lte=v),
        "units_min": lambda v: Q(total_units_quantity__gte=v),
        "skus_min": lambda v: Q(number_of_distinct_skus__gte=v),
        "pallet_min": lambda v: Q(pallet_count__gte=v),
        "stock_age": lambda v: Q(inventory_stock_age=v),
        "vendor": lambda v: Q(vendor_id=v),
        "certificate": lambda v: Q(third_party_certificate_available=(v.lower() in ("yes", "true", "1"))),
    }

    export_fields = [
        ("ID", "id"),
        ("Lot Number", "lot_number"),
        ("Title", "title"),
        ("Condition", "condition"),
        ("Source", "source_type"),
        ("Sale Method", "sale_method"),
        ("Load Type", "load_type"),
        ("Country", "inventory_country"),
        ("Est MSRP Value", "total_est_retail_value_msrp"),
        ("Surplus Ask Price", "ask_price_surplus_payout"),
        ("% of Retail", "pct_of_retail"),
        ("Units", "total_units_quantity"),
        ("SKUs", "number_of_distinct_skus"),
        ("Pallets", "pallet_count"),
        ("Vendor", "vendor"),
        ("Status", "enquiry_status"),
        ("Created At", "created_at"),
    ]

    def base_qs(self):
        return Lot.objects.select_related("vendor").defer(
            "raw_data",
            "category_allocations",
            "description",
            "key_brands_included",
            "warehouse_images",
            "third_party_documents",
        )


class LotItemsDrilldownView(ListAPIView):
    """
    Manifest Drill-down: GET /api/reports/lots/<id>/items
    Returns paginated items within a lot.
    """

    permission_classes = [IsReportsAdminUser]
    pagination_class = ReportsPagination
    serializer_class = LotProductDrilldownSerializer

    def get_queryset(self):
        lot_id = self.kwargs.get("pk")
        return LotProduct.objects.filter(Q(lot_id=lot_id) | Q(lot__lot_number=str(lot_id))).order_by("id")


# ==============================================================================
# 3. Users / Vendors Report
# ==============================================================================
class UsersReportView(ReportListView):
    """
    Users & Vendors Report Endpoint: GET /api/reports/users
    Segments: new, buyers, sellers, all
    """

    model = VendorDetails
    serializer_class = UserReportSerializer
    DATE_FIELDS = ["created_at"]

    SEGMENTS = {
        "new": {
            "q": Q(created_at__gte=since(30)),
            "sort": "-created_at",
        },
        "buyers": {
            "q": Q(user_type__in=["BUYER", "BOTH"]),
            "sort": "-created_at",
        },
        "sellers": {
            "q": Q(user_type__in=["SELLER", "BOTH"]),
            "sort": "-created_at",
        },
        "all": {
            "sort": "-created_at",
        },
    }

    FILTERS = {
        "search": lambda v: (
            Q(full_name__icontains=v)
            | Q(email__icontains=v)
            | Q(company_name__icontains=v)
            | Q(username__icontains=v)
            | Q(mobile_number__icontains=v)
        ),
        "user_type": lambda v: Q(user_type=v),
        "entity": lambda v: Q(account_entity_type=v),
        "country": lambda v: Q(country=v),
        "business_type": lambda v: Q(business_type__icontains=v),
        "category": lambda v: Q(category_interested__contains=v),
        "status": lambda v: Q(status=(v.lower() in ("active", "true", "1"))),
        "has_company": lambda v: (
            Q(company_name__isnull=False) & ~Q(company_name="")
            if v.lower() in ("yes", "true", "1")
            else (Q(company_name__isnull=True) | Q(company_name=""))
        ),
    }

    export_fields = [
        ("ID", "id"),
        ("Username", "username"),
        ("Full Name", "full_name"),
        ("Email", "email"),
        ("Mobile", "mobile_number"),
        ("Company", "company_name"),
        ("Role / User Type", "user_type"),
        ("Entity", "entity"),
        ("Country", "country"),
        ("Business Type", "business_type"),
        ("Status", "status"),
        ("Registered At", "created_at"),
    ]


# ==============================================================================
# 4. RFQs Report & Drilldown
# ==============================================================================
class RfqsReportView(ReportListView):
    """
    RFQs Demand Report Endpoint: GET /api/reports/rfqs
    Segments: open, pending, accepted, all
    """

    model = RfqEnquiry
    serializer_class = RfqReportSerializer
    DATE_FIELDS = ["created_at"]

    SEGMENTS = {
        "open": {
            "q": Q(status__in=["PENDING", "QUOTED"]),
            "sort": "created_at",
        },
        "pending": {
            "q": Q(status="PENDING"),
            "sort": "created_at",
        },
        "accepted": {
            "q": Q(status="ACCEPTED"),
            "sort": "-created_at",
        },
        "all": {
            "sort": "-created_at",
        },
    }

    FILTERS = {
        "search": lambda v: (
            Q(reference__icontains=v)
            | Q(company_name__icontains=v)
            | Q(email__icontains=v)
            | Q(contact_person__icontains=v)
            | Q(phone__icontains=v)
        ),
        "country": lambda v: Q(country=v),
        "dest_port": lambda v: Q(destination_port__icontains=v),
        "incoterm": lambda v: Q(incoterm=v),
        "payment": lambda v: Q(payment_method=v),
        "item_type": lambda v: Q(items__item_type=v),
        "category": lambda v: Q(items__category__icontains=v),
        "value_min": lambda v: Q(estimated_value__gte=v),
        "value_max": lambda v: Q(estimated_value__lte=v),
        "units_min": lambda v: Q(total_units__gte=v),
        "buyer": lambda v: Q(buyer_id=v) | Q(company_name__icontains=v),
    }

    export_fields = [
        ("ID", "id"),
        ("RFQ Reference", "reference"),
        ("Buyer", "buyer"),
        ("Company", "company_name"),
        ("Email", "email"),
        ("Phone", "phone"),
        ("Country", "country"),
        ("Destination Port", "destination_port"),
        ("Incoterm", "incoterm"),
        ("Payment Method", "payment_method"),
        ("Est Value", "estimated_value"),
        ("Units", "total_units"),
        ("Items Count", "item_count"),
        ("Status", "status"),
        ("Created At", "created_at"),
    ]

    def base_qs(self):
        return (
            RfqEnquiry.objects.select_related("buyer")
            .annotate(item_count=Count("items", distinct=True))
            .distinct()
        )


class RfqItemsDrilldownView(ListAPIView):
    """
    Items Drill-down: GET /api/reports/rfqs/<id>/items
    Returns paginated items associated with an RFQ request.
    """

    permission_classes = [IsReportsAdminUser]
    pagination_class = ReportsPagination
    serializer_class = RfqEnquiryItemSerializer

    def get_queryset(self):
        rfq_id = self.kwargs.get("pk")
        return RfqEnquiryItem.objects.filter(Q(rfq_id=rfq_id) | Q(rfq__reference=str(rfq_id))).order_by("id")


# ==============================================================================
# 5. Auctions Report
# ==============================================================================
class AuctionsReportView(ReportListView):
    """
    Auctions Report Endpoint: GET /api/reports/auctions
    Segments: live, scheduled, closed, all
    """

    model = Auction
    serializer_class = AuctionReportSerializer
    DATE_FIELDS = ["created_at", "start_time", "end_time"]

    SEGMENTS = {
        "live": {
            "q": Q(status="live"),
            "sort": "end_time",
        },
        "scheduled": {
            "q": Q(status="scheduled"),
            "sort": "start_time",
        },
        "closed": {
            "q": Q(status__in=["ended", "sold", "reserve_not_met"]),
            "sort": "-end_time",
        },
        "all": {
            "sort": "-created_at",
        },
    }

    FILTERS = {
        "search": lambda v: Q(title__icontains=v) | Q(auction_id__icontains=v),
        "item_type": lambda v: Q(item_type=v),
        "category": lambda v: Q(category_id=v),
        "bid_min": lambda v: Q(current_bid__gte=v),
        "bid_max": lambda v: Q(current_bid__lte=v),
        "reserve_min": lambda v: Q(reserve_price__gte=v),
        "buy_now": lambda v: (
            Q(buy_now_price__isnull=False)
            if v.lower() in ("yes", "true", "1")
            else Q(buy_now_price__isnull=True)
        ),
        "vendor": lambda v: Q(vendor_id=v),
    }

    export_fields = [
        ("ID", "id"),
        ("Auction ID", "auction_id"),
        ("Title", "title"),
        ("Item Type", "item_type"),
        ("Category", "category"),
        ("Vendor", "vendor"),
        ("Currency", "currency"),
        ("Starting Bid", "starting_bid"),
        ("Current Bid", "current_bid"),
        ("Reserve Price", "reserve_price"),
        ("Buy Now Price", "buy_now_price"),
        ("Total Bids", "total_bids"),
        ("Status", "status"),
        ("Start Time", "start_time"),
        ("End Time", "end_time"),
        ("Created At", "created_at"),
    ]

    def base_qs(self):
        return Auction.objects.select_related("category", "vendor")


# ==============================================================================
# 6. Enquiries & Leads Report (SQL UNION ALL normalized & paginated at DB layer)
# ==============================================================================
class EnquiriesReportView(APIView):
    """
    Enquiries & Leads Report Endpoint: GET /api/reports/enquiries
    Normalises six underlying source queries via SQL UNION ALL so filtering,
    sorting, counting, and pagination stay in the database:
      1. SellerProductEnquiry
      2. Product (pending / correction_needed)
      3. LotBatchEnquiry
      4. Lot (pending)
      5. PartnershipEnquiry
      6. ContactUsEnquiry
    """

    permission_classes = [IsReportsAdminUser]
    MAX_EXPORT_ROWS = 50000
    EXPORT_CHUNK_SIZE = 1000

    @staticmethod
    def _build_normalized_branches(date_from=None, date_to=None):
        dec_field = DecimalField(max_digits=14, decimal_places=2)
        txt_field = TextField()
        bool_field = BooleanField()

        def _prep(qs, prefix, row_type, source_key, name_expr, email_expr, value_expr, status_expr, country_expr, category_expr, blocked_expr):
            if date_from is not None:
                qs = qs.filter(created_at__gte=date_from)
            if date_to is not None:
                qs = qs.filter(created_at__lte=date_to)
            return qs.order_by().annotate(
                _raw_id=F("id"),
                _prefix=Cast(Value(prefix), txt_field),
                _row_type=Cast(Value(row_type), txt_field),
                _source_key=Cast(Value(source_key), txt_field),
                _name=name_expr,
                _email=email_expr,
                _value=value_expr,
                _status=status_expr,
                _country=country_expr,
                _category=category_expr,
                _is_blocked=blocked_expr,
                _created=F("created_at"),
            )

        spe_qs = _prep(
            SellerProductEnquiry.objects.all(),
            prefix="spe_",
            row_type="Seller product",
            source_key="seller_product",
            name_expr=Coalesce(Cast("title", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("vendor__email", txt_field), Value(""), output_field=txt_field),
            value_expr=Cast("price", dec_field),
            status_expr=Coalesce(Cast("enquiry_status", txt_field), Value(""), output_field=txt_field),
            country_expr=Coalesce(Cast("manufacturing_country", txt_field), Value(""), output_field=txt_field),
            category_expr=Cast(Value(""), txt_field),
            blocked_expr=Cast(Value(False), bool_field),
        )

        prod_qs = _prep(
            Product.objects.filter(enquiry_status__in=["PENDING", "CORRECTION_NEEDED"]),
            prefix="prod_",
            row_type="Seller product",
            source_key="seller_product",
            name_expr=Coalesce(Cast("product_name", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("vendor__email", txt_field), Value(""), output_field=txt_field),
            value_expr=Coalesce(
                NullIf(Cast("current_price", dec_field), Value(Decimal("0.00"), output_field=dec_field)),
                Cast("liquidating_price", dec_field),
                output_field=dec_field,
            ),
            status_expr=Coalesce(Cast("enquiry_status", txt_field), Value(""), output_field=txt_field),
            country_expr=Case(
                When(~Q(inventory_country=""), then=Cast("inventory_country", txt_field)),
                default=Coalesce(Cast("manufacturing_country", txt_field), Value(""), output_field=txt_field),
                output_field=txt_field,
            ),
            category_expr=Coalesce(Cast("category__name", txt_field), Value(""), output_field=txt_field),
            blocked_expr=Cast(Value(False), bool_field),
        )

        lbe_qs = _prep(
            LotBatchEnquiry.objects.all(),
            prefix="lbe_",
            row_type="Lot batch",
            source_key="lot_batch",
            name_expr=Coalesce(Cast("title", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("uploaded_by__email", txt_field), Value(""), output_field=txt_field),
            value_expr=Coalesce(
                NullIf(Cast("total_price", dec_field), Value(Decimal("0.00"), output_field=dec_field)),
                Cast("ask_price_surplus_payout", dec_field),
                output_field=dec_field,
            ),
            status_expr=Coalesce(Cast("enquiry_status", txt_field), Value(""), output_field=txt_field),
            country_expr=Coalesce(Cast("inventory_location", txt_field), Value(""), output_field=txt_field),
            category_expr=Cast(Value(""), txt_field),
            blocked_expr=Cast(Value(False), bool_field),
        )

        lot_qs = _prep(
            Lot.objects.filter(enquiry_status="pending"),
            prefix="lot_",
            row_type="Lot batch",
            source_key="lot_batch",
            name_expr=Coalesce(Cast("title", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("vendor__email", txt_field), Value(""), output_field=txt_field),
            value_expr=Coalesce(
                NullIf(Cast("ask_price_surplus_payout", dec_field), Value(Decimal("0.00"), output_field=dec_field)),
                Cast("total_est_retail_value_msrp", dec_field),
                output_field=dec_field,
            ),
            status_expr=Coalesce(Cast("enquiry_status", txt_field), Value(""), output_field=txt_field),
            country_expr=Coalesce(Cast("inventory_country", txt_field), Value(""), output_field=txt_field),
            category_expr=Cast(Value(""), txt_field),
            blocked_expr=Cast(Value(False), bool_field),
        )

        part_qs = _prep(
            PartnershipEnquiry.objects.all(),
            prefix="part_",
            row_type="Partnership",
            source_key="partnership",
            name_expr=Coalesce(Cast("name", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("email", txt_field), Value(""), output_field=txt_field),
            value_expr=Cast(Value(None, output_field=dec_field), dec_field),
            status_expr=Coalesce(Cast("status", txt_field), Value(""), output_field=txt_field),
            country_expr=Coalesce(Cast("business_location", txt_field), Value(""), output_field=txt_field),
            category_expr=Coalesce(Cast("partnership_interest", txt_field), Value(""), output_field=txt_field),
            blocked_expr=Cast(Value(False), bool_field),
        )

        cont_qs = _prep(
            ContactUsEnquiry.objects.all(),
            prefix="cont_",
            row_type="Contact us",
            source_key="contact",
            name_expr=Coalesce(Cast("full_name", txt_field), Value(""), output_field=txt_field),
            email_expr=Coalesce(Cast("email", txt_field), Value(""), output_field=txt_field),
            value_expr=Cast(Value(None, output_field=dec_field), dec_field),
            status_expr=Coalesce(Cast("status", txt_field), Value(""), output_field=txt_field),
            country_expr=Cast(Value(""), txt_field),
            category_expr=Coalesce(Cast("enquiry_type", txt_field), Value(""), output_field=txt_field),
            blocked_expr=Cast("is_blocked", bool_field),
        )

        return {
            "seller_product": [spe_qs, prod_qs],
            "lot_batch": [lbe_qs, lot_qs],
            "partnership": [part_qs],
            "contact": [cont_qs],
        }

    def _iter_union_rows(self, ordered_qs):
        offset = 0
        while offset < self.MAX_EXPORT_ROWS:
            end = min(offset + self.EXPORT_CHUNK_SIZE, self.MAX_EXPORT_ROWS)
            batch = list(ordered_qs[offset:end])
            if not batch:
                break
            for r in batch:
                yield r
            if len(batch) < (end - offset):
                break
            offset = end

    def get(self, request):
        type_filter = (request.query_params.get("type") or "").strip().lower()
        search = (request.query_params.get("search") or "").strip()
        status_filter = (request.query_params.get("status") or "").strip()
        country_filter = (request.query_params.get("country") or "").strip()
        category_filter = (request.query_params.get("category") or "").strip()
        is_blocked_filter = (request.query_params.get("is_blocked") or "").strip().lower()

        date_from = parse_report_date_bound(
            request.query_params.get("date_from"), is_end=False, field_name="date_from"
        )
        date_to = parse_report_date_bound(
            request.query_params.get("date_to"), is_end=True, field_name="date_to"
        )

        branches_by_segment = self._build_normalized_branches(date_from=date_from, date_to=date_to)

        include_seller = type_filter in ("", "all", "seller_product", "product")
        include_lot = type_filter in ("", "all", "lot_batch", "lot")
        include_part = type_filter in ("", "all", "partnership")
        include_cont = type_filter in ("", "all", "contact")

        segment_flags = {
            "seller_product": include_seller,
            "lot_batch": include_lot,
            "partnership": include_part,
            "contact": include_cont,
        }

        segment_counts = {
            "all": 0,
            "seller_product": 0,
            "lot_batch": 0,
            "partnership": 0,
            "contact": 0,
        }
        active_branches = []

        filter_q = Q()
        has_facet_filter = False
        if search:
            has_facet_filter = True
            filter_q &= (
                Q(_name__icontains=search)
                | Q(_email__icontains=search)
                | Q(_country__icontains=search)
                | Q(_category__icontains=search)
            )
        if status_filter and status_filter.lower() != "all":
            has_facet_filter = True
            filter_q &= Q(_status__iexact=status_filter)
        if country_filter and country_filter.lower() != "all":
            has_facet_filter = True
            filter_q &= Q(_country__icontains=country_filter)
        if category_filter and category_filter.lower() != "all":
            has_facet_filter = True
            filter_q &= Q(_category__icontains=category_filter)
        if is_blocked_filter:
            has_facet_filter = True
            filter_q &= Q(_is_blocked=(is_blocked_filter in ("yes", "true", "1")))

        value_cols = (
            "_raw_id", "_prefix", "_row_type", "_source_key",
            "_name", "_email", "_value", "_status",
            "_country", "_category", "_is_blocked", "_created",
        )

        for seg_key, qs_list in branches_by_segment.items():
            if not segment_flags[seg_key]:
                continue
            for q in qs_list:
                fq = q.filter(filter_q) if has_facet_filter else q
                active_branches.append(fq.values(*value_cols))

        if not active_branches:
            union_qs = None
            ordered_qs = None
        elif len(active_branches) == 1:
            union_qs = active_branches[0]
            ordered_qs = active_branches[0].order_by("-_created", "-_raw_id")
        else:
            union_qs = active_branches[0].union(*active_branches[1:], all=True)
            ordered_qs = union_qs.order_by("-_created", "-_raw_id")

        # Handle export BEFORE running segment/total COUNT queries (exports stream directly)
        export_type = (request.query_params.get("export") or "").lower().strip()
        if export_type in ("csv", "xlsx", "excel"):
            headers = ["ID", "Type", "Name / Company", "Email", "Value", "Status", "Country", "Category", "Created"]
            timestamp = timezone.now().strftime("%Y%m%d_%H%M")
            row_iter = self._iter_union_rows(ordered_qs) if ordered_qs is not None else iter(())

            def _row_to_cells(r):
                return [
                    f"{r['_prefix']}{r['_raw_id']}",
                    r["_row_type"],
                    r["_name"],
                    r["_email"],
                    str(r["_value"]) if r["_value"] is not None else "",
                    r["_status"],
                    r["_country"],
                    r["_category"],
                    r["_created"].strftime("%Y-%m-%d %H:%M") if r["_created"] else "",
                ]

            if export_type == "csv":
                def csv_generator():
                    buffer = io.StringIO()
                    writer = csv.writer(buffer)
                    writer.writerow(headers)
                    yield buffer.getvalue()
                    buffer.seek(0)
                    buffer.truncate(0)
                    for r in row_iter:
                        writer.writerow(_row_to_cells(r))
                        yield buffer.getvalue()
                        buffer.seek(0)
                        buffer.truncate(0)

                resp = StreamingHttpResponse(csv_generator(), content_type="text/csv; charset=utf-8")
                resp["Content-Disposition"] = f'attachment; filename="enquiries_report_{timestamp}.csv"'
                return resp
            else:
                try:
                    import openpyxl
                    wb = openpyxl.Workbook(write_only=True)
                    ws = wb.create_sheet(title="Enquiries")
                    ws.append(headers)
                    for r in row_iter:
                        ws.append(_row_to_cells(r))
                    buf = io.BytesIO()
                    wb.save(buf)
                    buf.seek(0)
                    resp = HttpResponse(
                        buf.getvalue(),
                        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                    resp["Content-Disposition"] = f'attachment; filename="enquiries_report_{timestamp}.xlsx"'
                    return resp
                except ImportError:
                    pass

        # Compute/cache segment & filtered counts (30s TTL keyed by filter inputs)
        import hashlib
        count_key_raw = "|".join([
            type_filter, search, status_filter, country_filter, category_filter, is_blocked_filter,
            date_from.isoformat() if date_from else "",
            date_to.isoformat() if date_to else "",
        ])
        count_cache_key = "rpt_enq_counts_v1_" + hashlib.md5(count_key_raw.encode("utf-8")).hexdigest()
        cached_counts = cache.get(count_cache_key)
        if cached_counts is not None:
            segment_counts, total = cached_counts
        else:
            for seg_key, qs_list in branches_by_segment.items():
                if not segment_flags[seg_key]:
                    continue
                seg_total = sum(q.count() for q in qs_list)
                segment_counts[seg_key] = seg_total
                segment_counts["all"] += seg_total

            if union_qs is None:
                total = 0
            else:
                total = union_qs.count() if has_facet_filter else segment_counts["all"]
            cache.set(count_cache_key, (segment_counts, total), timeout=30)

        # SQL-level Pagination
        try:
            page_num = max(1, int(request.query_params.get("page", 1)))
        except (TypeError, ValueError):
            page_num = 1
        try:
            page_size = max(1, min(200, int(request.query_params.get("page_size", 50))))
        except (TypeError, ValueError):
            page_size = 50

        num_pages = max(1, (total + page_size - 1) // page_size)
        if page_num > num_pages:
            page_num = num_pages
        offset = (page_num - 1) * page_size

        paged_list = list(ordered_qs[offset : offset + page_size]) if ordered_qs is not None and total > 0 else []

        formatted_rows = [
            {
                "id": f"{r['_prefix']}{r['_raw_id']}",
                "type": r["_row_type"],
                "name": r["_name"],
                "email": r["_email"],
                "value": float(r["_value"]) if isinstance(r["_value"], (Decimal, int, float)) else r["_value"],
                "status": r["_status"],
                "country": r["_country"],
                "category": r["_category"],
                "is_blocked": bool(r["_is_blocked"]),
                "created": r["_created"].isoformat() if r["_created"] else None,
            }
            for r in paged_list
        ]

        return Response({
            "rows": formatted_rows,
            "total": total,
            "segment_counts": segment_counts,
        })


# ==============================================================================
# 7. Summary / Command Center Endpoint
# ==============================================================================
class SummaryReportView(APIView):
    """
    Command Center Summary Endpoint: GET /api/reports/summary?range=30d
    Cached ~60 seconds keyed by range window.
    Returns:
      - alerts: []
      - actions: {approvals: {count, oldest_days, products, lots}, rfqs_unquoted, outliers, stale_lots}
      - kpis: [{key, label, value, delta, trend}]
      - supply_demand: [{category, supply, demand, signal}]
      - activity: [{tone, type, title, sub, ts}]
    """

    permission_classes = [IsReportsAdminUser]

    def get(self, request):
        range_param = (request.query_params.get("range") or "30d").strip().lower()
        if range_param == "7d":
            days = 7
        elif range_param == "90d":
            days = 90
        else:
            days = 30
            range_param = "30d"

        cache_key = f"reports_command_center_summary_{range_param}"
        cached_data = cache.get(cache_key)
        if cached_data:
            return Response(cached_data)

        data = self.build_summary_data(days, range_param)
        cache.set(cache_key, data, timeout=60)
        return Response(data)

    def build_summary_data(self, days: int, range_label: str) -> dict:
        cache_key = f"reports_command_center_summary_data_{range_label}"
        cached_data = cache.get(cache_key)
        if cached_data:
            return cached_data

        now = timezone.now()
        cur_start = now - timedelta(days=days)
        prev_start = now - timedelta(days=days * 2)

        # ----------------------------------------------------------------------
        # 1. Consolidated Aggregates (Minimal Network Roundtrips)
        # ----------------------------------------------------------------------
        p_agg = Product.objects.aggregate(
            cur_live=Count("id", filter=Q(is_active=True)),
            prev_live=Count("id", filter=Q(is_active=True, created_at__lt=cur_start)),
            cur_avg_px=Avg("current_price", filter=Q(is_active=True)),
            prev_avg_px=Avg("current_price", filter=Q(is_active=True, created_at__lt=cur_start)),
            p_pending=Count("id", filter=Q(enquiry_status__in=["PENDING", "CORRECTION_NEEDED"])),
            p_min=Min("created_at", filter=Q(enquiry_status__in=["PENDING", "CORRECTION_NEEDED"])),
        )

        l_agg = Lot.objects.aggregate(
            cur_live=Count("id", filter=Q(is_active=True)),
            prev_live=Count("id", filter=Q(is_active=True, created_at__lt=cur_start)),
            l_pending=Count("id", filter=Q(enquiry_status="pending")),
            l_min=Min("created_at", filter=Q(enquiry_status="pending")),
            stale_lots=Count(
                "id",
                filter=Q(enquiry_status="declined") | Q(enquiry_status="pending", created_at__lt=since(14)),
            ),
        )

        v_agg = VendorDetails.objects.aggregate(
            cur_buyers=Count("id", filter=Q(user_type__in=["BUYER", "BOTH"])),
            prev_buyers=Count("id", filter=Q(user_type__in=["BUYER", "BOTH"], created_at__lt=cur_start)),
            cur_sellers=Count("id", filter=Q(user_type__in=["SELLER", "BOTH"])),
            prev_sellers=Count("id", filter=Q(user_type__in=["SELLER", "BOTH"], created_at__lt=cur_start)),
        )

        r_agg = RfqEnquiry.objects.aggregate(
            unquoted=Count("id", filter=Q(status="PENDING")),
            cur_rfqs=Count("id", filter=Q(created_at__gte=cur_start)),
            prev_rfqs=Count("id", filter=Q(created_at__gte=prev_start, created_at__lt=cur_start)),
        )

        p_count = p_agg["p_pending"] or 0
        l_count = l_agg["l_pending"] or 0
        p_min = p_agg["p_min"] if p_count > 0 else None
        l_min = l_agg["l_min"] if l_count > 0 else None
        oldest_dates = [x for x in [p_min, l_min] if x is not None]
        oldest_ts = min(oldest_dates) if oldest_dates else None
        oldest_days = max(0, (now - oldest_ts).days) if oldest_ts else 0

        rfqs_unquoted = r_agg["unquoted"] or 0
        stale_lots = l_agg["stale_lots"] or 0

        # Valuation Outliers (top 80% cumulative share of MSRP)
        outlier_count = 0
        try:
            with connection.cursor() as cursor:
                cursor.execute("""
                    WITH ranked AS (
                        SELECT id, product_name, msrp,
                        SUM(msrp) OVER (ORDER BY msrp DESC) AS cum,
                        SUM(msrp) OVER () AS total
                        FROM products WHERE is_active = true AND msrp IS NOT NULL
                    )
                    SELECT COUNT(*) FROM ranked WHERE cum <= 0.80 * total;
                """)
                outlier_row = cursor.fetchone()
                if outlier_row:
                    outlier_count = outlier_row[0]
        except Exception as e:
            logger.warning("Error computing valuation outliers: %s", e)
            outlier_count = 0

        actions = {
            "approvals": {
                "count": p_count + l_count,
                "oldest_days": oldest_days,
                "products": p_count,
                "lots": l_count,
            },
            "rfqs_unquoted": rfqs_unquoted,
            "outliers": outlier_count,
            "stale_lots": stale_lots,
        }

        # ----------------------------------------------------------------------
        # 2. KPIs with period-over-period delta
        # ----------------------------------------------------------------------
        cur_live = (p_agg["cur_live"] or 0) + (l_agg["cur_live"] or 0)
        prev_live = (p_agg["prev_live"] or 0) + (l_agg["prev_live"] or 0)

        cur_buyers = v_agg["cur_buyers"] or 0
        prev_buyers = v_agg["prev_buyers"] or 0

        cur_sellers = v_agg["cur_sellers"] or 0
        prev_sellers = v_agg["prev_sellers"] or 0

        cur_rfqs = r_agg["cur_rfqs"] or 0
        prev_rfqs = r_agg["prev_rfqs"] or 0

        cur_avg_px = p_agg["cur_avg_px"] or 0
        prev_avg_px = p_agg["prev_avg_px"] or cur_avg_px

        # SLA: average days from created_at to date_approved (using lightweight values_list)
        def calc_sla_days(qs):
            pairs = list(qs.values_list("created_at", "date_approved")[:100])
            if not pairs:
                return 0.0
            total_sec = sum(
                max(0, (da - ca).total_seconds())
                for ca, da in pairs
                if da and ca
            )
            return round(total_sec / (len(pairs) * 86400.0), 1)

        cur_approved = Product.objects.filter(
            enquiry_status="APPROVED", date_approved__isnull=False, date_approved__gte=cur_start
        )
        prev_approved = Product.objects.filter(
            enquiry_status="APPROVED",
            date_approved__isnull=False,
            date_approved__gte=prev_start,
            date_approved__lt=cur_start,
        )

        cur_sla = calc_sla_days(cur_approved)
        prev_sla = calc_sla_days(prev_approved) or cur_sla

        def compute_delta(cur_v, prev_v, unit=""):
            diff = cur_v - prev_v
            if prev_v > 0:
                pct = round((diff / float(prev_v)) * 100.0, 1)
            else:
                pct = 0.0
            trend = "up" if diff > 0 else ("down" if diff < 0 else "neutral")
            return f"{'+' if diff > 0 else ''}{pct}%" if unit == "%" else f"{'+' if diff > 0 else ''}{round(diff, 1)}", trend

        delta_live, trend_live = compute_delta(cur_live, prev_live, "%")
        delta_buyers, trend_buyers = compute_delta(cur_buyers, prev_buyers, "%")
        delta_sellers, trend_sellers = compute_delta(cur_sellers, prev_sellers, "%")
        delta_rfqs, trend_rfqs = compute_delta(cur_rfqs, prev_rfqs, "%")
        delta_px, trend_px = compute_delta(float(cur_avg_px), float(prev_avg_px), "%")
        delta_sla, trend_sla = compute_delta(cur_sla, prev_sla)

        kpis = [
            {
                "key": "live_listings",
                "label": "Live Listings",
                "value": cur_live,
                "delta": delta_live,
                "trend": trend_live,
            },
            {
                "key": "active_buyers",
                "label": "Active Buyers",
                "value": cur_buyers,
                "delta": delta_buyers,
                "trend": trend_buyers,
            },
            {
                "key": "verified_sellers",
                "label": "Verified Sellers",
                "value": cur_sellers,
                "delta": delta_sellers,
                "trend": trend_sellers,
            },
            {
                "key": "rfq_demand",
                "label": f"RFQ Inquiries ({range_label})",
                "value": cur_rfqs,
                "delta": delta_rfqs,
                "trend": trend_rfqs,
            },
            {
                "key": "avg_product_price",
                "label": "Avg Product Price",
                "value": f"${float(cur_avg_px):,.2f}",
                "delta": delta_px,
                "trend": trend_px,
            },
            {
                "key": "approval_sla",
                "label": "Approval SLA",
                "value": f"{cur_sla} days",
                "delta": delta_sla,
                "trend": "down" if cur_sla < prev_sla else "up",
            },
        ]

        # ----------------------------------------------------------------------
        # 3. Supply vs Demand (Per Category)
        # ----------------------------------------------------------------------
        supply_map: Dict[str, int] = {}
        demand_map: Dict[str, int] = {}

        prod_cats = (
            Product.objects.filter(is_active=True, category__isnull=False)
            .values("category__name")
            .annotate(n=Count("id"))
        )
        for row in prod_cats:
            cat_name = row["category__name"] or "General"
            supply_map[cat_name] = supply_map.get(cat_name, 0) + row["n"]

        rfq_cats = (
            RfqEnquiryItem.objects.exclude(category__isnull=True)
            .exclude(category="")
            .values("category")
            .annotate(n=Count("rfq", distinct=True))
        )
        for row in rfq_cats:
            cat_name = row["category"].strip()
            demand_map[cat_name] = demand_map.get(cat_name, 0) + row["n"]

        all_categories = sorted(list(set(list(supply_map.keys()) + list(demand_map.keys()))))
        supply_demand = []
        for cat in all_categories[:12]:
            s = supply_map.get(cat, 0)
            d = demand_map.get(cat, 0)
            if d > 0 and s <= d * 2:
                signal = "under_supplied"
            elif s >= 20 and (d / float(s)) < 0.1:
                signal = "over_supplied"
            else:
                signal = "balanced"
            supply_demand.append({
                "category": cat,
                "supply": s,
                "demand": d,
                "signal": signal,
            })

        # ----------------------------------------------------------------------
        # 4. Merged Activity Feed (Optimized with .only() and .select_related())
        # ----------------------------------------------------------------------
        feed = []
        for lot in (
            Lot.objects.filter(enquiry_status="pending")
            .only("id", "lot_number", "title", "created_at", "vendor_id")
            .select_related("vendor")
            .order_by("-created_at")[:5]
        ):
            feed.append({
                "tone": "amber",
                "type": "lot_pending",
                "title": f"New Lot Submitted: {lot.title or lot.lot_number}",
                "sub": f"Lot #{lot.lot_number} submitted by {lot.vendor.company_name if lot.vendor else 'Seller'}",
                "ts": lot.created_at.isoformat() if lot.created_at else now.isoformat(),
                "_dt": lot.created_at or now,
            })

        for rfq in (
            RfqEnquiry.objects.only("id", "reference", "total_units", "company_name", "created_at")
            .order_by("-created_at")[:5]
        ):
            feed.append({
                "tone": "red",
                "type": "rfq",
                "title": f"RFQ Received: {rfq.reference}",
                "sub": f"{rfq.total_units or 0} units requested by {rfq.company_name or 'Buyer'}",
                "ts": rfq.created_at.isoformat() if rfq.created_at else now.isoformat(),
                "_dt": rfq.created_at or now,
            })

        for v in (
            VendorDetails.objects.filter(user_type__in=["SELLER", "BOTH"])
            .only("id", "company_name", "full_name", "username", "country", "account_entity_type", "created_at")
            .order_by("-created_at")[:5]
        ):
            feed.append({
                "tone": "brand",
                "type": "seller",
                "title": f"New Seller Registered: {v.company_name or v.full_name or v.username}",
                "sub": f"{v.country or 'Global'} • {v.account_entity_type or 'Entity'}",
                "ts": v.created_at.isoformat() if v.created_at else now.isoformat(),
                "_dt": v.created_at or now,
            })

        feed.sort(key=lambda x: x["_dt"], reverse=True)
        for item in feed:
            item.pop("_dt", None)
        feed = feed[:10]

        # ----------------------------------------------------------------------
        # 5. Alerts
        # ----------------------------------------------------------------------
        alerts = []
        if actions["approvals"]["count"] > 0:
            alerts.append({
                "tone": "amber",
                "title": f"{actions['approvals']['count']} Pending Submissions Require Review",
                "body": (
                    f"{actions['approvals']['products']} products and {actions['approvals']['lots']} lots "
                    f"are awaiting admin approval. Oldest submission is {actions['approvals']['oldest_days']} days old."
                ),
            })
        if rfqs_unquoted > 0:
            alerts.append({
                "tone": "red",
                "title": f"{rfqs_unquoted} RFQ Inquiries Awaiting Proforma Quotation",
                "body": "Unquoted commercial demand inquiries require proforma preparation or allocation.",
            })
        if outlier_count > 0:
            alerts.append({
                "tone": "blue",
                "title": f"Valuation Concentration: {outlier_count} Items Represent Top 80% MSRP",
                "body": f"{outlier_count} active catalog items make up 80% of aggregate inventory retail valuation.",
            })

        result = {
            "alerts": alerts,
            "actions": actions,
            "kpis": kpis,
            "supply_demand": supply_demand,
            "activity": feed,
        }
        cache.set(cache_key, result, timeout=180)
        return result
