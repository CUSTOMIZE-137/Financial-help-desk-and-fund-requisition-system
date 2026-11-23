"""Top-level routes for the web interface, metadata endpoints, admin site, and REST API."""

from django.conf import settings
from django.contrib import admin
from django.urls import include, path
from django.views.generic.base import RedirectView

from requisitions import views

urlpatterns = [
    path(
        "favicon.ico",
        RedirectView.as_view(
            url="/" + settings.STATIC_URL.lstrip("/") + "images/favicon.ico",
            permanent=False,
        ),
        name="favicon",
    ),
    path("robots.txt", views.robots_txt_view, name="robots-txt"),
    path("sitemap.xml", views.sitemap_xml_view, name="sitemap-xml"),
    path("site.webmanifest", views.web_manifest_view, name="web-manifest"),
    path("healthz/", views.healthz_view, name="healthz"),
    path("readyz/", views.readyz_view, name="readyz"),
    path("admin/login/", views.protected_admin_login_view, name="admin-login"),
    path("admin/", admin.site.urls),
    path("", views.dashboard_view, name="dashboard"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("password-change/", views.password_change_view, name="password-change"),
    path("users/enroll/", views.user_enrollment_view, name="user-enrollment"),
    path("signature/", views.signature_settings_view, name="signature-settings"),
    path("approval-queue/", views.approval_queue_view, name="approval-queue"),
    path("reports/internal-audit/", views.internal_audit_report_view, name="internal-audit-report"),
    path("requisitions/", include("requisitions.web_urls")),
    path("api/", include("requisitions.urls")),
]

handler400 = "requisitions.views.bad_request_view"
handler403 = "requisitions.views.permission_denied_view"
handler404 = "requisitions.views.page_not_found_view"
handler500 = "requisitions.views.server_error_view"
