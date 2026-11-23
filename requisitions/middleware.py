"""Middleware enforcing mandatory password reset and site metadata/indexing headers."""

from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from rest_framework import permissions


_PUBLIC_INDEXABLE_PATHS = {
    "/login/",
    "/robots.txt",
    "/sitemap.xml",
    "/site.webmanifest",
    "/favicon.ico",
}


def is_preview_or_default_vercel_host(request) -> bool:
    """Return True when serving on a Vercel preview env or default *.vercel.app host."""
    if getattr(settings, "IS_VERCEL_PREVIEW", False):
        return True
    try:
        host = request.get_host().split(":", 1)[0].lower()
    except Exception:
        return False
    return host.endswith(".vercel.app")


class PasswordResetCompletedPermission(permissions.BasePermission):
    """Block API access until a user with temporary credentials resets their password."""

    message = "You must change your temporary password before accessing the system."

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and not getattr(request.user, "must_change_password", False)
        )


class ForcePasswordChangeMiddleware:
    """Redirect authenticated users with temporary credentials to the password reset page."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        # Intercept authenticated sessions whose account is flagged for first-login password reset.
        if user and user.is_authenticated and getattr(user, "must_change_password", False):
            # Allow only health probes, metadata endpoints, sign-in/sign-out, and password reset.
            allowed_paths = {
                reverse("favicon"),
                reverse("robots-txt"),
                reverse("sitemap-xml"),
                reverse("web-manifest"),
                reverse("healthz"),
                reverse("readyz"),
                reverse("password-change"),
                reverse("logout"),
                reverse("login"),
                reverse("api-login"),
                reverse("api-logout"),
                reverse("api-password-change"),
            }
            static_prefix = "/" + getattr(settings, "STATIC_URL", "static/").lstrip("/")
            path = request.path
            if path not in allowed_paths and not path.startswith(static_prefix):
                # API callers receive an explicit 403 JSON payload; browsers are redirected to the reset form.
                if path.startswith("/api/"):
                    return JsonResponse(
                        {
                            "detail": "You must change your temporary password before accessing the system.",
                            "must_change_password": True,
                        },
                        status=403,
                    )
                return redirect("password-change")
        return self.get_response(request)


class SiteMetadataHeadersMiddleware:
    """Prevent search indexing of preview domains and private authenticated pages."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        static_prefix = "/" + getattr(settings, "STATIC_URL", "static/").lstrip("/")
        if request.path.startswith(static_prefix):
            return response
        if "X-Robots-Tag" not in response:
            is_private_route = request.path not in _PUBLIC_INDEXABLE_PATHS
            if is_preview_or_default_vercel_host(request) or is_private_route:
                response["X-Robots-Tag"] = "noindex, nofollow"
        return response
