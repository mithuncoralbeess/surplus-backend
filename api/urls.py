from django.urls import path, include
from rest_framework.routers import DefaultRouter
from . import views_auction
from AdminApp.alert_views import (
    alert_action_view,
    alert_click_redirect_view,
    alert_notify_buyers_view,
)
from AdminApp.views import whatsapp_public_subscribe_api
from .seller_insights import seller_insights_view
from .views import (
    api_root,
    health_check,
    health_live,
    health_ready,
    get_maintenance_status,
    ItemViewSet,
    get_public_pages_list,
    get_public_page_detail,
    get_public_navigation_menu,
    get_public_blogs_list,
    get_public_blog_detail,
    get_public_blog_categories,
    submit_seller_enquiry,
    submit_lot_enquiry,
    submit_partnership_enquiry,
    submit_contact_us_enquiry,
    submit_sourcing_enquiry,
    submit_regional_enquiry,
    submit_assistance_enquiry,
    subscribe_newsletter,
    unsubscribe_newsletter,
    submit_rfq_enquiry,
    send_registration_otp,
    verify_registration_otp,
    complete_profile,
    send_login_otp,
    verify_login_otp,
    google_auth,
    submit_product_request,
    submit_lot_request,
    public_lot_detail_api,
    lot_warehouse_explorer_api,
    get_public_categories,
    get_vendor_notifications,
    get_vendor_unread_count,
    mark_notification_read,
    mark_all_notifications_read,
    delete_vendor_notification,
    clear_all_vendor_notifications,
    get_public_products_list,
    get_homepage_collections,
    semantic_search_products,
    typesense_search_view,
    typesense_suggestions_view,
    newsletter_blog_image_view,
)

router = DefaultRouter()
router.register(r"items", ItemViewSet, basename="item")

urlpatterns = [
    path("", api_root, name="api-root"),
    path("health/", health_check, name="health-check"),
    path("health/live/", health_live, name="health-live"),
    path("health/ready/", health_ready, name="health-ready"),
    path("maintenance-status/", get_maintenance_status, name="public_maintenance_status"),
    
    # Public Products & Showcase Collections REST API
    path("products/", get_public_products_list, name="public_products_list"),
    path("products/collections/", get_homepage_collections, name="public_homepage_collections"),

    # Typesense Intelligent Search & Suggestions API (with PostgreSQL Fallback)
    path("search/", typesense_search_view, name="public_search_direct"),
    path("search/suggestions/", typesense_suggestions_view, name="public_search_suggestions"),
    path("search/semantic/", typesense_search_view, name="public_search_semantic"),
    path("products/semantic-search/", typesense_search_view, name="public_products_semantic_search"),
    path("products/search/semantic/", typesense_search_view, name="public_products_semantic_search_alias"),
    path("lots/semantic-search/", typesense_search_view, name="public_lots_semantic_search"),

    # Public Category & Subcategory REST API
    path("categories/", get_public_categories, name="public_categories_list"),

    
    # Headless CMS Public REST APIs for Frontend Server
    path("pages/", get_public_pages_list, name="public_pages_list"),
    path("pages/navigation/", get_public_navigation_menu, name="public_pages_navigation"),
    path("pages/<slug:slug>/", get_public_page_detail, name="public_page_detail"),

    # Public Blog REST APIs
    path("blogs/", get_public_blogs_list, name="public_blogs_list"),
    path("blogs/<slug:slug>/", get_public_blog_detail, name="public_blog_detail"),
    path("blog-categories/", get_public_blog_categories, name="public_blog_categories"),

    # Public Enquiry Submissions
    path("enquiries/seller/", submit_seller_enquiry, name="public_seller_enquiry_submit"),
    path("enquiries/lots/", submit_lot_enquiry, name="public_lot_enquiry_submit"),
    path("enquiries/contact-us/", submit_contact_us_enquiry, name="public_contact_us_enquiry_submit"),
    path("enquiries/sourcing/", submit_sourcing_enquiry, name="public_sourcing_enquiry_submit"),
    path("sourcing/", submit_sourcing_enquiry, name="public_sourcing_enquiry_submit_alt"),
    path("enquiries/regional/", submit_regional_enquiry, name="public_regional_enquiry_submit"),
    path("regional/", submit_regional_enquiry, name="public_regional_enquiry_submit_alt"),
    path("enquiries/assistance/", submit_assistance_enquiry, name="public_assistance_enquiry_submit"),
    path("enquiries/partnership/", submit_partnership_enquiry, name="public_partnership_enquiry_submit"),
    path("enquiries/partnership-enquiry/", submit_partnership_enquiry, name="public_partnership_enquiry_submit_alias"),
    path("partnership-enquiry/", submit_partnership_enquiry, name="public_partnership_enquiry_submit_legacy"),
    path("contact-us/", submit_contact_us_enquiry, name="public_contact_us_enquiry_submit_alt"),
    path("newsletter/subscribe/", subscribe_newsletter, name="public_newsletter_subscribe"),
    path("newsletter/unsubscribe/", unsubscribe_newsletter, name="public_newsletter_unsubscribe"),
    path("newsletter/blog-image/<int:blog_id>.jpg", newsletter_blog_image_view, name="newsletter_blog_image"),

    # Public RFQ / Quotation Requests (Frontend Cart & RFQ Basket)
    path("enquiries/rfq/", submit_rfq_enquiry, name="public_rfq_enquiry_submit"),
    path("enquiries/rfqs/", submit_rfq_enquiry, name="public_rfq_enquiry_submit_alias"),
    path("rfq-requests/", submit_rfq_enquiry, name="public_rfq_enquiry_submit_alt"),

    # Public WhatsApp Liquidation Alert Subscription
    path("whatsapp/subscribe/", whatsapp_public_subscribe_api, name="public_whatsapp_subscribe"),

    # Buyer Alerts (P4) & Seller Insights (P2)
    path("alerts/action/", alert_action_view, name="buyer_alert_action"),
    path("alerts/click/", alert_click_redirect_view, name="buyer_alert_click"),
    path("alerts/notify/", alert_notify_buyers_view, name="buyer_alert_notify"),
    path("insights/seller/", seller_insights_view, name="seller_insights"),



    # Vendor Registration and Login OTP flows
    path("auth/register/send-otp/", send_registration_otp, name="send_registration_otp"),
    path("auth/register/verify-otp/", verify_registration_otp, name="verify_registration_otp"),
    path("auth/register/complete-profile/", complete_profile, name="complete_profile"),
    path("auth/login/send-otp/", send_login_otp, name="send_login_otp"),
    path("auth/login/verify-otp/", verify_login_otp, name="verify_login_otp"),
    path("auth/google/", google_auth, name="google_auth"),

    # Submissions & Lot Management
    path("lots/", submit_lot_request, name="public_lots_api"),
    path("lots/create/", submit_lot_request, name="create_lot_api"),
    path("lots/<str:lot_id>/", public_lot_detail_api, name="public_lot_detail_api"),
    path("lots/<str:lot_id>/explorer/", lot_warehouse_explorer_api, name="lot_warehouse_explorer_api"),
    path("submit-product-request/", submit_product_request, name="submit_product_request"),
    path("submit-lot-request/", submit_lot_request, name="submit_lot_request"),

    # Public Auction REST API (Model-Agnostic Engine)
    path("auctions/", views_auction.list_auctions, name="public_auctions_list"),
    path("auctions/my-bids/", views_auction.my_bids, name="public_auctions_my_bids"),
    path("auctions/<str:auction_id>/", views_auction.auction_detail, name="public_auction_detail"),
    path("auctions/<str:auction_id>/bid/", views_auction.place_bid, name="public_auction_place_bid"),
    path("auctions/<str:auction_id>/live-feed/", views_auction.live_auction_feed, name="public_auction_live_feed"),
    path("auctions/<str:auction_id>/buy-now/", views_auction.buy_now, name="public_auction_buy_now"),
    path("auctions/<str:auction_id>/watchlist/", views_auction.toggle_watchlist, name="public_auction_toggle_watchlist"),

    # Vendor In-App Notifications REST API
    path("notifications/", get_vendor_notifications, name="vendor_notifications_list"),
    path("notifications/unread-count/", get_vendor_unread_count, name="vendor_notifications_unread_count"),
    path("notifications/<int:pk>/mark-read/", mark_notification_read, name="vendor_notification_mark_read"),
    path("notifications/mark-all-read/", mark_all_notifications_read, name="vendor_notifications_mark_all_read"),
    path("notifications/clear-all/", clear_all_vendor_notifications, name="vendor_notifications_clear_all"),
    path("notifications/delete-all/", clear_all_vendor_notifications, name="vendor_notifications_delete_all"),
    path("notifications/<int:pk>/", delete_vendor_notification, name="vendor_notification_delete_direct"),
    path("notifications/<int:pk>/delete/", delete_vendor_notification, name="vendor_notification_delete"),

    # Reports API Module (Endpoints, Drill-downs & Command Center Summary)
    path("reports/", include("reports.urls")),

    # Additional user endpoints (Wishlist, RFQ) will be added here
    path("", include(router.urls)),
]
