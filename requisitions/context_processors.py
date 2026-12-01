"""Template context for role-aware navigation, canonical SEO metadata, and UI configuration."""

from django.conf import settings
from django.templatetags.static import static

from requisitions.middleware import is_preview_or_default_vercel_host
from requisitions.workflow import can_access_approval_queue


_NAV_URL_MAP = {
    "dashboard": "dashboard",
    "requisition-detail": "dashboard",
    "requisition-edit": "dashboard",
    "accountability-create": "dashboard",
    "approval-queue": "approval-queue",
    "internal-audit-report": "internal-audit-report",
    "user-enrollment": "user-enrollment",
    "signature-settings": "signature-settings",
    "requisition-create": "requisition-create",
    "password-change": "password-change",
}


def resolve_canonical_origin(request) -> str:
    """Return the canonical scheme+host origin for metadata, canonical links, and sitemaps."""
    configured = getattr(settings, "CANONICAL_SITE_URL", "").strip().rstrip("/")
    if configured:
        return configured
    try:
        return request.build_absolute_uri("/").rstrip("/")
    except Exception:
        return getattr(settings, "SITE_URL", "http://127.0.0.1:8000").rstrip("/")


def role_navigation(request):
    """Expose navigation flags, active route, upload limits, and SEO/social preview metadata."""
    origin = resolve_canonical_origin(request)
    canonical_path = request.path or "/"
    canonical_url = f"{origin}{canonical_path}"
    og_image_path = static("images/og-preview.png")
    if og_image_path.startswith(("http://", "https://")):
        og_image_url = og_image_path
    else:
        og_image_url = f"{origin}/{og_image_path.lstrip('/')}"

    resolver_match = getattr(request, "resolver_match", None)
    url_name = getattr(resolver_match, "url_name", "") or ""
    active_nav = _NAV_URL_MAP.get(url_name, "")

    is_public_login = url_name == "login"
    is_noindex_page = is_preview_or_default_vercel_host(request) or not is_public_login

    user = getattr(request, "user", None)
    show_approval_queue = (
        can_access_approval_queue(user) if user is not None else False
    )

    return {
        "show_approval_queue": show_approval_queue,
        "active_nav": active_nav,
        "max_upload_size_mb": getattr(settings, "MAX_UPLOAD_SIZE_MB", 15),
        "enable_vercel_speed_insights": getattr(
            settings, "ENABLE_VERCEL_SPEED_INSIGHTS", False
        ),
        "site_name": getattr(settings, "SITE_NAME", "FinanceDesk"),
        "organization_name": getattr(
            settings, "ORGANIZATION_NAME", "Mukisa Foundation"
        ),
        "canonical_origin": origin,
        "canonical_url": canonical_url,
        "og_image_url": og_image_url,
        "is_noindex_page": is_noindex_page,
    }
