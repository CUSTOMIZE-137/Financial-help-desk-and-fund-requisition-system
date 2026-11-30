"""HTML views and authenticated REST endpoints for requisitions."""

import csv
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth import (
    REDIRECT_FIELD_NAME,
    authenticate,
    login,
    logout,
    update_session_auth_hash,
)
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Count, Q
from django.forms.forms import NON_FIELD_ERRORS
from django.forms.utils import ErrorDict
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.templatetags.static import static
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape as xml_escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import get_valid_filename
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from rest_framework import generics, permissions, status
from rest_framework.exceptions import PermissionDenied as DRFPermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from app.workflow import ROLE_STAGE_MAP
from requisitions.auth_security import (
    check_login_allowed,
    record_failed_login,
    record_successful_login,
)
from requisitions.cache import (
    get_cached_dashboard_counts,
    get_cached_requisition_pdf,
)
from requisitions.context_processors import resolve_canonical_origin
from requisitions.middleware import is_preview_or_default_vercel_host

from requisitions.enrollment import (
    enroll_user,
    enroll_users_from_csv,
    issue_temporary_credentials,
)
from requisitions.forms import (
    AccountabilityForm,
    BulkUserEnrollmentForm,
    FirstLoginPasswordChangeForm,
    RequisitionForm,
    UserEnrollmentForm,
    UserSignatureForm,
    normalize_numeric_string,
)
from requisitions.models import (
    AccountabilitySubmission,
    Attachment,
    Requisition,
    RequisitionItem,
    RequisitionLog,
    User,
)
from requisitions.pdf import build_requisition_pdf
from requisitions.serializers import (
    AccountabilitySubmissionSerializer,
    AttachmentSerializer,
    LoginSerializer,
    PasswordChangeSerializer,
    RequisitionActionSerializer,
    RequisitionLogSerializer,
    RequisitionSerializer,
    UserSerializer,
)
from requisitions.workflow import (
    active_delegate_roles,
    can_access_approval_queue,
    can_download_requisition_form,
    can_execute_action,
    filter_queryset_by_role,
    transition_requisition,
)


@require_GET
def robots_txt_view(request):
    """Serve robots.txt: block crawlers on preview/Vercel domains and private routes."""
    if is_preview_or_default_vercel_host(request):
        lines = [
            "User-agent: *",
            "Disallow: /",
        ]
    else:
        origin = resolve_canonical_origin(request)
        lines = [
            "User-agent: *",
            "Allow: /login/",
            "Disallow: /admin/",
            "Disallow: /api/",
            "Disallow: /requisitions/",
            "Disallow: /approval-queue/",
            "Disallow: /reports/",
            "Disallow: /users/",
            "Disallow: /signature/",
            "Disallow: /password-change/",
            "Disallow: /healthz/",
            "Disallow: /readyz/",
            f"Sitemap: {origin}{reverse('sitemap-xml')}",
        ]
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain; charset=utf-8")


@require_GET
def sitemap_xml_view(request):
    """Serve a valid XML sitemap for the canonical public entry point."""
    origin = resolve_canonical_origin(request)
    login_loc = xml_escape(f"{origin}{reverse('login')}")
    lastmod = timezone.localdate().isoformat()
    xml_body = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        "  <url>\n"
        f"    <loc>{login_loc}</loc>\n"
        f"    <lastmod>{lastmod}</lastmod>\n"
        "    <changefreq>monthly</changefreq>\n"
        "    <priority>1.0</priority>\n"
        "  </url>\n"
        "</urlset>\n"
    )
    return HttpResponse(xml_body, content_type="application/xml; charset=utf-8")


@require_GET
def web_manifest_view(request):
    """Serve the web app manifest for installable icons and theme metadata."""
    manifest = {
        "name": f"{getattr(settings, 'SITE_NAME', 'FinanceDesk')} — Financial Help Desk & Fund Requisition System",
        "short_name": getattr(settings, "SITE_NAME", "FinanceDesk"),
        "description": "Submit fund requisitions, route multi-stage approvals, track disbursements, and reconcile accountability.",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#faf7f0",
        "theme_color": "#292421",
        "icons": [
            {
                "src": static("images/apple-touch-icon.png"),
                "sizes": "180x180",
                "type": "image/png",
            },
            {
                "src": static("images/favicon-32x32.png"),
                "sizes": "32x32",
                "type": "image/png",
            },
            {
                "src": static("images/favicon-16x16.png"),
                "sizes": "16x16",
                "type": "image/png",
            },
        ],
    }
    return JsonResponse(manifest, content_type="application/manifest+json")


def bad_request_view(request, exception=None):
    """Render a helpful branded 400 Bad Request page."""
    return render(request, "400.html", status=400)


def permission_denied_view(request, exception=None):
    """Render a helpful branded 403 Access Denied page."""
    detail = str(exception) if exception else ""
    return render(request, "403.html", {"error_detail": detail}, status=403)


def page_not_found_view(request, exception=None):
    """Render a helpful branded 404 Not Found page."""
    return render(request, "404.html", {"requested_path": request.path}, status=404)


def server_error_view(request):
    """Render a standalone branded 500 Server Error page without querying the database."""
    return render(request, "500.html", status=500)


@require_GET
def healthz_view(request):
    """Lightweight liveness probe for container orchestrators and load balancers."""
    return JsonResponse({"status": "ok", "service": "financial-helpdesk"})


@require_GET
def readyz_view(request):
    """Readiness probe verifying database, cache, and file storage connectivity."""
    checks = {}
    healthy = True

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"error: {exc}"
        healthy = False

    try:
        probe_key = "fh:readyz_probe"
        cache.set(probe_key, "1", timeout=10)
        if cache.get(probe_key) == "1":
            checks["cache"] = "ok"
        else:
            checks["cache"] = "error: cache read mismatch"
            healthy = False
    except Exception as exc:
        checks["cache"] = f"error: {exc}"
        healthy = False

    try:
        _ = default_storage.__class__.__name__
        checks["storage"] = "ok"
    except Exception as exc:
        checks["storage"] = f"error: {exc}"
        healthy = False

    status_code = 200 if healthy else 503
    return JsonResponse(
        {"status": "ready" if healthy else "degraded", "checks": checks},
        status=status_code,
    )


_IN_REVIEW_STATUSES = (
    Requisition.STATUS_PENDING_SUPERVISOR,
    Requisition.STATUS_PENDING_ME,
    Requisition.STATUS_PENDING_PROGRAM_LEAD,
    Requisition.STATUS_PENDING_EXECUTIVE_DIRECTOR,
    Requisition.STATUS_PENDING_FINANCE,
)
_ACCOUNTABILITY_STATUSES = (
    Requisition.STATUS_DISBURSED,
    Requisition.STATUS_AWAITING_ACCOUNTABILITY,
)
_ACTION_NEEDED_OWN_STATUSES = (
    Requisition.STATUS_DRAFT,
    Requisition.STATUS_REVISION_REQUESTED,
    Requisition.STATUS_DISBURSED,
)
_VALID_DASHBOARD_FILTERS = frozenset(
    {"", "action_needed", "in_review", "accountability", "completed", "draft", "revision", "rejected"}
)
_DASHBOARD_PAGE_SIZE = 10


def _dashboard_context(user, *, status_filter="", search_query="", page_number=1):
    """Build role-scoped dashboard totals (in a single cached aggregate query) and paginated requests."""
    requisitions = filter_queryset_by_role(
        user, Requisition.objects.select_related("requestor")
    )

    def _compute_counts():
        role_stage = ROLE_STAGE_MAP.get(user.role)
        queue_q = Q(pk__isnull=True)
        if role_stage:
            if user.role == User.ROLE_SUPERVISOR:
                if user.department:
                    queue_q = Q(
                        status=role_stage,
                        activity_type=Requisition.ACTIVITY_NON_ADMINISTRATIVE,
                        department=user.department,
                    )
            else:
                queue_q = Q(status=role_stage)

        agg = requisitions.aggregate(
            total=Count("id", distinct=True),
            in_review=Count(
                "id",
                filter=Q(status__in=_IN_REVIEW_STATUSES),
                distinct=True,
            ),
            accountability=Count(
                "id",
                filter=Q(status__in=_ACCOUNTABILITY_STATUSES),
                distinct=True,
            ),
            completed=Count(
                "id",
                filter=Q(status=Requisition.STATUS_COMPLETED),
                distinct=True,
            ),
            own_drafts=Count(
                "id",
                filter=Q(requestor=user, status=Requisition.STATUS_DRAFT),
                distinct=True,
            ),
            own_revisions=Count(
                "id",
                filter=Q(requestor=user, status=Requisition.STATUS_REVISION_REQUESTED),
                distinct=True,
            ),
            own_disbursed=Count(
                "id",
                filter=Q(requestor=user, status=Requisition.STATUS_DISBURSED),
                distinct=True,
            ),
            action_needed=Count(
                "id",
                filter=Q(requestor=user, status__in=_ACTION_NEEDED_OWN_STATUSES),
                distinct=True,
            ),
            my_queue=Count("id", filter=queue_q, distinct=True),
        )
        return {
            "total": agg["total"] or 0,
            "in_review": agg["in_review"] or 0,
            "accountability": agg["accountability"] or 0,
            "completed": agg["completed"] or 0,
            "own_drafts": agg["own_drafts"] or 0,
            "own_revisions": agg["own_revisions"] or 0,
            "own_disbursed": agg["own_disbursed"] or 0,
            "action_needed": agg["action_needed"] or 0,
            "my_queue": agg["my_queue"] or 0,
        }

    counts = get_cached_dashboard_counts(user, _compute_counts)
    normalized_filter = status_filter if status_filter in _VALID_DASHBOARD_FILTERS else ""
    cleaned_query = (search_query or "").strip()

    filtered = requisitions
    if normalized_filter == "in_review":
        filtered = filtered.filter(status__in=_IN_REVIEW_STATUSES)
    elif normalized_filter == "accountability":
        filtered = filtered.filter(status__in=_ACCOUNTABILITY_STATUSES)
    elif normalized_filter == "completed":
        filtered = filtered.filter(status=Requisition.STATUS_COMPLETED)
    elif normalized_filter == "action_needed":
        filtered = filtered.filter(requestor=user, status__in=_ACTION_NEEDED_OWN_STATUSES)
    elif normalized_filter == "draft":
        filtered = filtered.filter(status=Requisition.STATUS_DRAFT)
    elif normalized_filter == "revision":
        filtered = filtered.filter(status=Requisition.STATUS_REVISION_REQUESTED)
    elif normalized_filter == "rejected":
        filtered = filtered.filter(status=Requisition.STATUS_REJECTED)

    if cleaned_query:
        query_filter = (
            Q(title__icontains=cleaned_query)
            | Q(requestor__first_name__icontains=cleaned_query)
            | Q(requestor__last_name__icontains=cleaned_query)
            | Q(requestor__username__icontains=cleaned_query)
            | Q(voucher_number__icontains=cleaned_query)
            | Q(department__icontains=cleaned_query)
        )
        numeric_id = cleaned_query.lstrip("#")
        if numeric_id.isdigit():
            query_filter |= Q(pk=int(numeric_id))
        filtered = filtered.filter(query_filter)

    is_filtered = bool(normalized_filter or cleaned_query)
    if not is_filtered:
        filtered_total = counts["total"]
    else:
        filtered_total = filtered.count()

    total_pages = max(1, (filtered_total + _DASHBOARD_PAGE_SIZE - 1) // _DASHBOARD_PAGE_SIZE)
    try:
        current_page = int(page_number)
    except (TypeError, ValueError):
        current_page = 1
    current_page = max(1, min(current_page, total_pages))

    offset = (current_page - 1) * _DASHBOARD_PAGE_SIZE
    page_items = list(filtered[offset : offset + _DASHBOARD_PAGE_SIZE])
    range_start = offset + 1 if page_items else 0
    range_end = offset + len(page_items)

    return {
        "requisitions": page_items,
        "can_download_form": can_download_requisition_form(user),
        "counts": counts,
        "status_filter": normalized_filter,
        "search_query": cleaned_query,
        "is_filtered": is_filtered,
        "filtered_total": filtered_total,
        "page_number": current_page,
        "total_pages": total_pages,
        "has_prev": current_page > 1,
        "has_next": current_page < total_pages,
        "prev_page": current_page - 1,
        "next_page": current_page + 1,
        "range_start": range_start,
        "range_end": range_end,
    }


@login_required
def dashboard_view(request):
    """Render the signed-in user's searchable, filterable, paginated request workspace."""
    status_filter = (request.GET.get("status") or "").strip().lower()
    search_query = (request.GET.get("q") or "").strip()
    page_number = request.GET.get("page", "1")
    return render(
        request,
        "requisitions/dashboard.html",
        _dashboard_context(
            request.user,
            status_filter=status_filter,
            search_query=search_query,
            page_number=page_number,
        ),
    )


def _report_period(period, year, month=None, quarter=None):
    """Return the inclusive start and exclusive end dates for a report period."""
    if period == "month":
        start = date(year, month, 1)
        end = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    elif period == "quarter":
        start_month = ((quarter - 1) * 3) + 1
        start = date(year, start_month, 1)
        end = date(year + (start_month == 10), 1 if start_month == 10 else start_month + 3, 1)
    else:
        start = date(year, 1, 1)
        end = date(year + 1, 1, 1)
    return start, end


@login_required
def internal_audit_report_view(request):
    """Generate a requisition report for Internal Audit by month, quarter, or year."""
    if request.user.role != User.ROLE_INTERNAL_AUDIT:
        raise PermissionDenied

    today = timezone.localdate()
    period = request.GET.get("period", "month")
    if period not in {"month", "quarter", "year"}:
        period = "month"
    invalid_period = False
    try:
        year = int(request.GET.get("year", today.year))
        month = int(request.GET.get("month", today.month))
        quarter = int(request.GET.get("quarter", ((today.month - 1) // 3) + 1))
        if not 2000 <= year <= 2100 or not 1 <= month <= 12 or not 1 <= quarter <= 4:
            raise ValueError
    except (TypeError, ValueError):
        invalid_period = True
        year = today.year
        month = today.month
        quarter = ((today.month - 1) // 3) + 1
        messages.error(
            request,
            "Invalid report period selected. Showing the current reporting period instead.",
        )

    start, end = _report_period(period, year, month=month, quarter=quarter)
    requisitions = list(
        Requisition.objects.filter(requested_at__date__gte=start, requested_at__date__lt=end)
        .select_related("requestor")
        .prefetch_related("accountability_submissions")
        .order_by("requested_at", "pk")
    )
    rows = []
    totals = {}
    for requisition in requisitions:
        accountability = requisition.accountability_submissions.first()
        spent = accountability.actual_amount_spent if accountability else Decimal("0.00")
        totals[requisition.currency] = totals.get(requisition.currency, Decimal("0.00")) + requisition.amount
        rows.append(
            {
                "requisition": requisition,
                "spent": spent,
                "unspent": requisition.amount - spent,
            }
        )

    period_label = {
        "month": start.strftime("%B %Y"),
        "quarter": f"Q{quarter} {year}",
        "year": str(year),
    }[period]
    if request.GET.get("format") == "csv":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = f'attachment; filename="internal-audit-{period_label.replace(" ", "-")}.csv"'
        writer = csv.writer(response)
        writer.writerow(["Request", "Requestor", "Department", "Currency", "Approved amount", "Actual spent", "Unspent", "Status", "Requested"])
        for row in rows:
            requisition = row["requisition"]
            writer.writerow(
                [
                    requisition.title,
                    requisition.requestor.get_full_name() or requisition.requestor.username,
                    requisition.department,
                    requisition.currency,
                    requisition.amount,
                    row["spent"],
                    row["unspent"],
                    requisition.get_status_display(),
                    requisition.requested_at.strftime("%Y-%m-%d"),
                ]
            )
        return response

    return render(
        request,
        "requisitions/internal_audit_report.html",
        {
            "rows": rows,
            "totals": totals,
            "period": period,
            "period_label": period_label,
            "selected_year": year,
            "selected_month": month,
            "selected_quarter": quarter,
            "year_choices": range(today.year - 5, today.year + 1),
            "month_choices": [
                (month_num, date(2000, month_num, 1).strftime("%B"))
                for month_num in range(1, 13)
            ],
            "quarter_choices": range(1, 5),
        },
        status=400 if invalid_period else 200,
    )


@login_required
def approval_queue_view(request):
    """Show requests on which the signed-in user can currently act."""
    if not can_access_approval_queue(request.user):
        raise PermissionDenied
    actionable_statuses = tuple(ROLE_STAGE_MAP.values())
    candidates = filter_queryset_by_role(
        request.user,
        Requisition.objects.filter(status__in=actionable_statuses).select_related(
            "requestor"
        ),
    )
    delegate_roles = active_delegate_roles(request.user)
    action_names = (
        "APPROVE",
        "REQUEST_REVISION",
        "REJECT",
        "FINALIZE_ACCOUNTABILITY",
    )
    queue = []
    can_download = can_download_requisition_form(request.user, delegate_roles=delegate_roles)
    for item in candidates:
        allowed_actions = [
            action
            for action in action_names
            if can_execute_action(request.user, item, action, delegate_roles=delegate_roles)
        ]
        if allowed_actions:
            queue.append({
                "requisition": item,
                "allowed_actions": allowed_actions,
                "can_download_form": can_download,
            })
    return render(request, "requisitions/approval_queue.html", {"requisitions": queue})


def _render_admin_login_blocked(request, protection, extra_context=None):
    """Render the Django admin login page with HTTP 429 and Retry-After when blocked."""
    submitted_username = request.POST.get("username", "").strip()
    form = AdminAuthenticationForm(request, initial={"username": submitted_username})
    # Populate non-field errors without invoking form.full_clean() / authenticate().
    form._errors = ErrorDict({NON_FIELD_ERRORS: form.error_class([protection.message])})
    context = {
        **admin.site.each_context(request),
        "title": "Log in",
        "subtitle": None,
        "app_path": request.get_full_path(),
        "username": submitted_username,
        "form": form,
        REDIRECT_FIELD_NAME: request.POST.get(
            REDIRECT_FIELD_NAME, request.GET.get(REDIRECT_FIELD_NAME, "")
        ),
        **(extra_context or {}),
    }
    response = render(
        request,
        admin.site.login_template or "admin/login.html",
        context,
        status=429,
    )
    response["Retry-After"] = str(protection.retry_after)
    return response


@require_http_methods(["GET", "POST"])
def protected_admin_login_view(request, extra_context=None):
    """Wrap Django's admin login with combined IP rate limiting and account lockout."""
    if request.method != "POST":
        return admin.site.login(request, extra_context=extra_context)

    username = request.POST.get("username", "").strip()
    precheck = check_login_allowed(request, username)
    if not precheck.allowed:
        return _render_admin_login_blocked(request, precheck, extra_context=extra_context)

    response = admin.site.login(request, extra_context=extra_context)
    if request.user.is_authenticated:
        record_successful_login(request.user, username=username)
        return response

    if username and request.POST.get("password"):
        failure = record_failed_login(request, username)
        if not failure.allowed:
            return _render_admin_login_blocked(request, failure, extra_context=extra_context)
    return response


@require_http_methods(["GET", "POST"])
def login_view(request):
    """Authenticate browser credentials with IP rate limiting, account lockout, and safe redirects."""
    if request.user.is_authenticated:
        if getattr(request.user, "must_change_password", False):
            return redirect("password-change")
        return redirect("dashboard")
    submitted_username = ""
    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        submitted_username = username
        password = request.POST.get("password", "")

        precheck = check_login_allowed(request, username)
        if not precheck.allowed:
            messages.error(request, precheck.message)
            response = render(
                request,
                "requisitions/login.html",
                {
                    "submitted_username": submitted_username,
                    "retry_after": precheck.retry_after,
                },
                status=429,
            )
            response["Retry-After"] = str(precheck.retry_after)
            return response

        user = authenticate(request, username=username, password=password)
        if user is not None:
            record_successful_login(user, username=username)
            login(request, user)
            if getattr(user, "must_change_password", False):
                messages.info(
                    request,
                    "Please set a new personal password to complete your account enrollment.",
                )
                return redirect("password-change")
            next_url = request.GET.get("next", "")
            if url_has_allowed_host_and_scheme(
                next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)
            return redirect("dashboard")

        failure = record_failed_login(request, username)
        if not failure.allowed:
            messages.error(request, failure.message)
            response = render(
                request,
                "requisitions/login.html",
                {
                    "submitted_username": submitted_username,
                    "retry_after": failure.retry_after,
                },
                status=429,
            )
            response["Retry-After"] = str(failure.retry_after)
            return response

        messages.error(request, "Invalid username or password. Please check your credentials and try again.")
    return render(request, "requisitions/login.html", {"submitted_username": submitted_username})


@require_POST
def logout_view(request):
    """End the browser session using a CSRF-protected POST."""
    logout(request)
    return redirect("login")


@login_required
@require_http_methods(["GET", "POST"])
def password_change_view(request):
    """Require users with temporary credentials (or any signed-in user) to set a new password."""
    is_first_login = bool(getattr(request.user, "must_change_password", False))
    form = FirstLoginPasswordChangeForm(request.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        messages.success(
            request,
            "Your password has been updated. Welcome to FinanceDesk!",
        )
        return redirect("dashboard")
    return render(
        request,
        "requisitions/password_change.html",
        {"form": form, "is_first_login": is_first_login},
    )


@login_required
@require_http_methods(["GET", "POST"])
def user_enrollment_view(request):
    """Allow administrators to enroll users, bulk-import CSV rosters, and re-issue invitations."""
    if not (request.user.is_superuser or request.user.role == User.ROLE_ADMIN):
        raise PermissionDenied

    if request.GET.get("format") == "csv-template":
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="staff-enrollment-template.csv"'
        writer = csv.writer(response)
        writer.writerow(["username", "email", "first_name", "last_name", "role", "department"])
        writer.writerow(["jdoe", "jdoe@example.org", "Jane", "Doe", "EMPLOYEE", "Programs"])
        writer.writerow(["msmith", "msmith@example.org", "Mark", "Smith", "SUPERVISOR", "Programs"])
        return response

    single_form = UserEnrollmentForm()
    bulk_form = BulkUserEnrollmentForm()
    enrolled_results = []
    bulk_errors = []

    if request.method == "POST":
        action = request.POST.get("enrollment_action", "single")
        if action == "single":
            single_form = UserEnrollmentForm(request.POST)
            if single_form.is_valid():
                try:
                    result = enroll_user(
                        username=single_form.cleaned_data["username"],
                        email=single_form.cleaned_data["email"],
                        first_name=single_form.cleaned_data["first_name"],
                        last_name=single_form.cleaned_data["last_name"],
                        role=single_form.cleaned_data["role"],
                        department=single_form.cleaned_data["department"],
                        send_invite=single_form.cleaned_data["send_invitation"],
                        request=request,
                    )
                except ValidationError as exc:
                    for error in exc.messages:
                        single_form.add_error(None, error)
                else:
                    enrolled_results = [result]
                    single_form = UserEnrollmentForm()
                    if result.email_sent:
                        messages.success(
                            request,
                            f"Enrolled '{result.user.username}' and sent an invitation to {result.user.email}.",
                        )
                    elif result.email_error:
                        messages.warning(
                            request,
                            f"Enrolled '{result.user.username}', but the invitation email could not be sent: {result.email_error}",
                        )
                    else:
                        messages.success(
                            request,
                            f"Enrolled '{result.user.username}' with temporary credentials.",
                        )
        elif action == "bulk_csv":
            bulk_form = BulkUserEnrollmentForm(request.POST, request.FILES)
            if bulk_form.is_valid():
                uploaded_csv = bulk_form.cleaned_data["csv_file"]
                enrolled_results, bulk_errors = enroll_users_from_csv(
                    uploaded_csv.read(),
                    send_invite=bulk_form.cleaned_data["send_invitation"],
                    reset_existing=bulk_form.cleaned_data["reset_existing"],
                    request=request,
                )
                if enrolled_results:
                    messages.success(
                        request,
                        f"Successfully enrolled {len(enrolled_results)} user account(s) from CSV.",
                    )
                    bulk_form = BulkUserEnrollmentForm()
                for err in bulk_errors:
                    messages.error(request, err)
        elif action == "reinvite":
            raw_user_id = (request.POST.get("user_id") or "").strip()
            if not raw_user_id.isdigit():
                messages.error(request, "Invalid user selection for re-invitation.")
            else:
                target_user = get_object_or_404(User, pk=int(raw_user_id))
                if target_user.pk == request.user.pk:
                    messages.warning(
                        request,
                        "To change your own password, use the Change password page instead of issuing a temporary password.",
                    )
                else:
                    result = issue_temporary_credentials(
                        target_user,
                        send_invite=True,
                        request=request,
                    )
                    enrolled_results = [result]
                    if result.email_sent:
                        messages.success(
                            request,
                            f"Issued a new temporary password for '{target_user.username}' and sent an invitation to {target_user.email}.",
                        )
                    elif result.email_error:
                        messages.warning(
                            request,
                            f"Issued a new temporary password for '{target_user.username}', but email delivery failed: {result.email_error}",
                        )
                    else:
                        messages.success(
                            request,
                            f"Issued a new temporary password for '{target_user.username}'.",
                        )

    users = User.objects.all().order_by("username")
    return render(
        request,
        "requisitions/user_enrollment.html",
        {
            "single_form": single_form,
            "bulk_form": bulk_form,
            "enrolled_results": enrolled_results,
            "users": users,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def signature_settings_view(request):
    """Allow the signed-in user to upload, replace, or remove their saved signature image."""
    if request.method == "POST" and request.POST.get("signature_action") == "remove":
        if request.user.signature_image:
            request.user.signature_image.delete(save=True)
            messages.success(request, "Your saved e-signature has been removed.")
        else:
            messages.info(request, "You do not have a saved e-signature to remove.")
        return redirect("signature-settings")

    if request.method == "POST":
        form = UserSignatureForm(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            form.save()
            messages.success(request, "Your e-signature image has been saved.")
            return redirect("signature-settings")
    else:
        form = UserSignatureForm(instance=request.user)
    return render(request, "requisitions/signature_form.html", {"form": form})


def _format_exception_message(exc) -> str:
    """Return a clean user-facing error message without raw Python list formatting."""
    if isinstance(exc, ValidationError):
        return " ".join(exc.messages)
    return str(exc)


def _next_stage_label(requisition) -> str:
    """Return a concise human-readable description of the requisition's next stage."""
    status_labels = {
        Requisition.STATUS_PENDING_SUPERVISOR: "Department Supervisor review",
        Requisition.STATUS_PENDING_ME: "M&E Officer review",
        Requisition.STATUS_PENDING_PROGRAM_LEAD: "Program Lead review",
        Requisition.STATUS_PENDING_EXECUTIVE_DIRECTOR: "Executive Director review",
        Requisition.STATUS_PENDING_FINANCE: "Finance review & disbursement",
        Requisition.STATUS_DISBURSED: "Accountability submission by requester",
        Requisition.STATUS_AWAITING_ACCOUNTABILITY: "Internal Audit verification",
        Requisition.STATUS_REVISION_REQUESTED: "Requester revision & resubmission",
        Requisition.STATUS_COMPLETED: "Completed & closed",
        Requisition.STATUS_REJECTED: "Rejected & closed",
        Requisition.STATUS_DRAFT: "Draft",
    }
    return status_labels.get(requisition.status, requisition.get_status_display())


def _build_workflow_progress(requisition) -> dict:
    """Build connected stage metadata for the visual lifecycle stepper on requisition detail."""
    if requisition.is_administrative:
        stages = [
            ("submit", "Submit", (Requisition.STATUS_DRAFT, Requisition.STATUS_REVISION_REQUESTED)),
            ("finance", "Finance", (Requisition.STATUS_PENDING_FINANCE,)),
            ("accountability", "Accountability", (Requisition.STATUS_DISBURSED, Requisition.STATUS_AWAITING_ACCOUNTABILITY)),
            ("completed", "Completed", (Requisition.STATUS_COMPLETED,)),
        ]
    else:
        stages = [
            ("submit", "Submit", (Requisition.STATUS_DRAFT, Requisition.STATUS_REVISION_REQUESTED)),
            ("supervisor", "Supervisor", (Requisition.STATUS_PENDING_SUPERVISOR,)),
            ("me", "M&E", (Requisition.STATUS_PENDING_ME,)),
            ("program_lead", "Program Lead", (Requisition.STATUS_PENDING_PROGRAM_LEAD,)),
            ("ed", "Exec. Director", (Requisition.STATUS_PENDING_EXECUTIVE_DIRECTOR,)),
            ("finance", "Finance", (Requisition.STATUS_PENDING_FINANCE,)),
            ("accountability", "Accountability", (Requisition.STATUS_DISBURSED, Requisition.STATUS_AWAITING_ACCOUNTABILITY)),
            ("completed", "Completed", (Requisition.STATUS_COMPLETED,)),
        ]

    total_steps = len(stages)
    is_rejected = requisition.status == Requisition.STATUS_REJECTED
    is_revision = requisition.status == Requisition.STATUS_REVISION_REQUESTED
    is_completed = requisition.status == Requisition.STATUS_COMPLETED

    current_index = 0
    if is_rejected:
        # Determine the stage at which the request was rejected from the latest log if available.
        latest_reject = None
        for log in requisition.logs.all():
            if log.action == "REJECT":
                latest_reject = log
                break
        reject_stage_status = latest_reject.previous_status if latest_reject else ""
        current_index = 1
        for idx, (_, _, statuses) in enumerate(stages):
            if reject_stage_status in statuses:
                current_index = idx
                break
    else:
        for idx, (_, _, statuses) in enumerate(stages):
            if requisition.status in statuses:
                current_index = idx
                break

    steps = []
    for idx, (key, label, _) in enumerate(stages):
        if is_completed:
            state = "done"
        elif is_rejected:
            if idx < current_index:
                state = "done"
            elif idx == current_index:
                state = "rejected"
            else:
                state = "upcoming"
        elif idx < current_index:
            state = "done"
        elif idx == current_index:
            state = "warning" if is_revision else "current"
        else:
            state = "upcoming"
        steps.append(
            {
                "key": key,
                "number": idx + 1,
                "label": label,
                "state": state,
                "is_current": idx == current_index and not is_completed,
            }
        )

    if is_completed:
        completed_count = total_steps
        percent = 100
        summary = f"All {total_steps} stages complete"
    elif is_rejected:
        completed_count = current_index
        percent = round((current_index / total_steps) * 100)
        summary = f"Stopped at stage {current_index + 1} of {total_steps} (Rejected)"
    elif is_revision:
        completed_count = 0
        percent = round((1 / total_steps) * 100)
        summary = f"Returned for revision · Stage 1 of {total_steps}"
    else:
        completed_count = current_index
        percent = round(((current_index + 1) / total_steps) * 100)
        summary = f"Stage {current_index + 1} of {total_steps} · {_next_stage_label(requisition)}"

    return {
        "steps": steps,
        "total_steps": total_steps,
        "completed_count": completed_count,
        "current_step_number": total_steps if is_completed else current_index + 1,
        "percent": percent,
        "summary": summary,
        "track_label": "Administrative fast-track" if requisition.is_administrative else "Program approval track",
        "is_rejected": is_rejected,
        "is_revision": is_revision,
        "is_completed": is_completed,
    }


def _save_requisition_items(requisition, post_data):
    """Save validated budget rows using a single bulk_create and recalculate the total."""
    descriptions = post_data.getlist("item_description[]")
    quantities = post_data.getlist("quantity[]")
    unit_costs = post_data.getlist("unit_cost[]")
    requisition.items.all().delete()
    total_sum = Decimal("0.00")
    items_to_create = []
    for desc, qty, unit_cost in zip(descriptions, quantities, unit_costs):
        desc = desc.strip()
        if not desc:
            continue
        qty_dec = Decimal(normalize_numeric_string(qty))
        unit_cost_dec = Decimal(normalize_numeric_string(unit_cost))
        total_dec = (qty_dec * unit_cost_dec).quantize(Decimal("0.01"))
        items_to_create.append(
            RequisitionItem(
                requisition=requisition,
                item_description=desc,
                quantity=qty_dec,
                unit_cost=unit_cost_dec,
                total_cost=total_dec,
            )
        )
        total_sum += total_dec
    if items_to_create:
        RequisitionItem.objects.bulk_create(items_to_create)
    requisition.amount = total_sum
    requisition.save(update_fields=["amount"])


def _budget_rows_for_form(request, requisition=None):
    """Build budget-table rows from submitted data or an existing request."""
    if request.method == "POST":
        descriptions = request.POST.getlist("item_description[]")
        quantities = request.POST.getlist("quantity[]")
        unit_costs = request.POST.getlist("unit_cost[]")
        total_costs = request.POST.getlist("total_cost[]")
        row_count = max(len(descriptions), len(quantities), len(unit_costs), 1)
        return [
            {
                "description": descriptions[index] if index < len(descriptions) else "",
                "quantity": quantities[index] if index < len(quantities) else "",
                "unit_cost": unit_costs[index] if index < len(unit_costs) else "",
                "total_cost": total_costs[index] if index < len(total_costs) else "",
            }
            for index in range(row_count)
        ]
    if requisition:
        return [
            {
                "description": item.item_description,
                "quantity": item.quantity,
                "unit_cost": item.unit_cost,
                "total_cost": item.total_cost,
            }
            for item in requisition.items.all()
        ] or [{"description": "", "quantity": "1", "unit_cost": "", "total_cost": ""}]
    return [{"description": "", "quantity": "1", "unit_cost": "", "total_cost": ""}]


@login_required
def requisition_create_view(request):
    """Create a request owned by the signed-in employee."""
    if request.user.role != User.ROLE_EMPLOYEE and not (
        request.user.is_superuser or request.user.role == User.ROLE_ADMIN
    ):
        raise PermissionDenied
    initial = {"team_lead": request.user.get_full_name() or request.user.username}
    form = RequisitionForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        requisition = form.save(commit=False)
        requisition.requestor = request.user
        requisition.department = request.user.department
        requisition.save()
        _save_requisition_items(requisition, request.POST)

        action_type = request.POST.get("action_type")
        if action_type == "submit":
            try:
                updated = transition_requisition(requisition.pk, request.user, "SUBMIT")
                messages.success(
                    request,
                    f"Requisition #{updated.pk} ('{updated.title}') submitted and routed to {_next_stage_label(updated)}.",
                )
            except Exception as exc:
                messages.warning(
                    request,
                    f"Requisition #{requisition.pk} was saved as a draft, but could not be submitted: {_format_exception_message(exc)}",
                )
        else:
            messages.success(
                request,
                f"Draft requisition #{requisition.pk} saved. You can finish editing and submit whenever you are ready.",
            )
        return redirect("requisition-detail", pk=requisition.pk)
    return render(
        request,
        "requisitions/requisition_form.html",
        {
            "form": form,
            "is_edit": False,
            "budget_rows": _budget_rows_for_form(request),
        },
    )


@login_required
def requisition_edit_view(request, pk):
    """Let an owner or administrator edit a draft or returned request."""
    requisition = get_object_or_404(
        filter_queryset_by_role(request.user, Requisition.objects.all()), pk=pk
    )
    can_edit = (
        requisition.requestor_id == request.user.pk
        and requisition.status in (Requisition.STATUS_DRAFT, Requisition.STATUS_REVISION_REQUESTED)
    ) or (
        (request.user.is_superuser or request.user.role == User.ROLE_ADMIN)
        and requisition.status in (Requisition.STATUS_DRAFT, Requisition.STATUS_REVISION_REQUESTED)
    )
    if not can_edit:
        raise PermissionDenied
    form = RequisitionForm(request.POST or None, instance=requisition)
    if request.method == "POST" and form.is_valid():
        requisition = form.save()
        _save_requisition_items(requisition, request.POST)

        action_type = request.POST.get("action_type")
        if action_type == "submit":
            action = "RESUBMIT" if requisition.status == Requisition.STATUS_REVISION_REQUESTED else "SUBMIT"
            try:
                updated = transition_requisition(requisition.pk, request.user, action)
                messages.success(
                    request,
                    f"Requisition #{updated.pk} ('{updated.title}') submitted and routed to {_next_stage_label(updated)}.",
                )
            except Exception as exc:
                messages.warning(
                    request,
                    f"Requisition #{requisition.pk} was updated, but could not be submitted: {_format_exception_message(exc)}",
                )
        else:
            messages.success(
                request,
                f"Changes saved to requisition #{requisition.pk}.",
            )
        return redirect("requisition-detail", pk=requisition.pk)
    return render(
        request,
        "requisitions/requisition_form.html",
        {
            "form": form,
            "is_edit": True,
            "requisition": requisition,
            "budget_rows": _budget_rows_for_form(request, requisition),
        },
    )


@login_required
def requisition_detail_view(request, pk):
    """Render an authorized request with its lifecycle progress, history, and available actions."""
    requisition = get_object_or_404(
        filter_queryset_by_role(
            request.user,
            Requisition.objects.select_related("requestor").prefetch_related(
                "items", "logs__actor", "accountability_submissions"
            ),
        ),
        pk=pk,
    )
    delegate_roles = active_delegate_roles(request.user)
    actions = (
        "SUBMIT",
        "APPROVE",
        "REQUEST_REVISION",
        "REJECT",
        "RESUBMIT",
        "SUBMIT_ACCOUNTABILITY",
        "FINALIZE_ACCOUNTABILITY",
    )
    allowed_actions = [
        action
        for action in actions
        if can_execute_action(request.user, requisition, action, delegate_roles=delegate_roles)
    ]
    return render(
        request,
        "requisitions/requisition_detail.html",
        {
            "requisition": requisition,
            "items": requisition.items.all(),
            "logs": requisition.logs.select_related("actor"),
            "accountability": requisition.accountability_submissions.first(),
            "allowed_actions": allowed_actions,
            "workflow_progress": _build_workflow_progress(requisition),
            "can_download_form": can_download_requisition_form(
                request.user, requisition, delegate_roles=delegate_roles
            ),
            "can_edit": (
                requisition.requestor_id == request.user.pk
                or request.user.is_superuser
                or request.user.role == User.ROLE_ADMIN
            )
            and requisition.status
            in (Requisition.STATUS_DRAFT, Requisition.STATUS_REVISION_REQUESTED),
        },
    )


@login_required
@require_POST
def requisition_action_view(request, pk):
    """Apply a validated workflow action and report clear confirmation or recovery guidance."""
    requisition = get_object_or_404(
        filter_queryset_by_role(request.user, Requisition.objects.all()), pk=pk
    )
    action = request.POST.get("action", "")
    comments = request.POST.get("comments", "")
    try:
        updated = transition_requisition(
            requisition.pk,
            request.user,
            action,
            comments,
            request.POST.get("disbursement_method", ""),
            request.POST.get("budget_line", ""),
        )
    except (PermissionDenied, ValidationError) as exc:
        if isinstance(exc, ValidationError):
            errors = exc.messages
        else:
            errors = [str(exc)]
        for error in errors:
            messages.error(request, error)
    else:
        if action == "APPROVE" and updated.status == Requisition.STATUS_DISBURSED:
            method_label = updated.get_disbursement_method_display() or "recorded method"
            voucher_note = f" (Voucher {updated.voucher_number})" if updated.voucher_number else ""
            messages.success(
                request,
                f"Requisition #{updated.pk} ('{updated.title}') disbursed via {method_label}{voucher_note}. Requester can now submit accountability.",
            )
        elif action == "APPROVE":
            messages.success(
                request,
                f"Requisition #{updated.pk} ('{updated.title}') approved and routed to {_next_stage_label(updated)}.",
            )
        elif action == "REQUEST_REVISION":
            messages.success(
                request,
                f"Revision requested for Requisition #{updated.pk} ('{updated.title}'). Returned to the requester with your comments.",
            )
        elif action == "REJECT":
            messages.success(
                request,
                f"Requisition #{updated.pk} ('{updated.title}') has been rejected and closed.",
            )
        elif action == "FINALIZE_ACCOUNTABILITY":
            messages.success(
                request,
                f"Requisition #{updated.pk} ('{updated.title}') accountability validated and marked Completed.",
            )
        elif action in ("SUBMIT", "RESUBMIT"):
            messages.success(
                request,
                f"Requisition #{updated.pk} ('{updated.title}') submitted and routed to {_next_stage_label(updated)}.",
            )
        else:
            messages.success(request, f"Requisition #{updated.pk} status updated.")
        if action in (
            "APPROVE",
            "REQUEST_REVISION",
            "REJECT",
            "FINALIZE_ACCOUNTABILITY",
        ):
            return redirect("approval-queue")
    return redirect("requisition-detail", pk=pk)


@login_required
def accountability_create_view(request, pk):
    """Save the requester's liquidation evidence and advance it for review."""
    requisition = get_object_or_404(
        filter_queryset_by_role(request.user, Requisition.objects.all()), pk=pk
    )
    if not can_execute_action(request.user, requisition, "SUBMIT_ACCOUNTABILITY"):
        raise PermissionDenied
    form = AccountabilityForm(request.POST or None, request.FILES or None)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                submission = form.save(commit=False)
                submission.requisition = requisition
                submission.submitted_by = request.user
                submission.full_clean()
                submission.save()
                transition_requisition(
                    requisition.pk,
                    request.user,
                    "SUBMIT_ACCOUNTABILITY",
                    "Accountability evidence submitted.",
                )
        except PermissionDenied as exc:
            messages.error(request, str(exc))
        except ValidationError as exc:
            for error in exc.messages:
                messages.error(request, error)
        else:
            messages.success(request, "Accountability submitted for Internal Audit review.")
            return redirect("requisition-detail", pk=pk)
    return render(
        request,
        "requisitions/accountability_form.html",
        {"form": form, "requisition": requisition},
    )


@login_required
def protected_file_view(request, kind, pk):
    """Serve a file only after checking the signed-in user's request access."""
    return _protected_file_response(request.user, kind, pk)


@login_required
def requisition_download_view(request, pk):
    """Download the printable PDF requisition form for Finance filing."""
    return _requisition_pdf_response(request.user, pk)


def _requisition_pdf_response(user, pk):
    """Generate and return a PDF requisition form for an authorized finance user."""
    requisition = get_object_or_404(
        filter_queryset_by_role(
            user,
            Requisition.objects.select_related("requestor").prefetch_related(
                "items", "logs__actor"
            ),
        ),
        pk=pk,
    )
    if not can_download_requisition_form(user, requisition):
        raise PermissionDenied("Only Finance officers and administrators can download requisition forms.")
    pdf_bytes = get_cached_requisition_pdf(
        requisition, lambda: build_requisition_pdf(requisition)
    )
    filename = get_valid_filename(f"requisition-{requisition.pk}.pdf")
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _protected_file_response(user, kind, pk):
    """Resolve and stream (or presign-redirect) a protected evidence file for an authorized user."""
    if kind == "signature":
        if user.pk != pk and not (user.is_superuser or user.role == User.ROLE_ADMIN):
            raise Http404
        target_user = get_object_or_404(User, pk=pk)
        field = target_user.signature_image
        if not field:
            raise Http404
        if getattr(settings, "STORAGE_USE_SIGNED_REDIRECT", False):
            return redirect(field.storage.url(field.name))
        try:
            file_handle = field.open("rb")
        except OSError as exc:
            raise Http404("The requested file is unavailable.") from exc
        response = FileResponse(
            file_handle,
            as_attachment=False,
            filename=get_valid_filename(field.name.rsplit("/", 1)[-1]),
        )
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response
    if kind == "attachment":
        record = get_object_or_404(Attachment.objects.select_related("requisition"), pk=pk)
        field = record.file
        requisition = record.requisition
    elif kind in ("receipt", "invoice"):
        record = get_object_or_404(
            AccountabilitySubmission.objects.select_related("requisition"), pk=pk
        )
        field = getattr(record, f"{kind}_file")
        requisition = record.requisition
    else:
        raise Http404
    if not field or not filter_queryset_by_role(
        user, Requisition.objects.filter(pk=requisition.pk)
    ).exists():
        raise Http404
    if getattr(settings, "STORAGE_USE_SIGNED_REDIRECT", False):
        return redirect(field.storage.url(field.name))
    try:
        file_handle = field.open("rb")
    except OSError as exc:
        raise Http404("The requested file is unavailable.") from exc
    response = FileResponse(
        file_handle,
        as_attachment=True,
        filename=get_valid_filename(field.name.rsplit("/", 1)[-1]),
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


class IsSystemAdmin(permissions.BasePermission):
    """Restrict user-account administration to system administrators."""

    def has_permission(self, request, view):
        """Allow only superusers or users assigned the administrator role."""
        return bool(
            request.user
            and request.user.is_authenticated
            and not getattr(request.user, "must_change_password", False)
            and (request.user.is_superuser or request.user.role == User.ROLE_ADMIN)
        )


class UserListCreateView(generics.ListCreateAPIView):
    """List users or create accounts through the administrator-only API."""

    serializer_class = UserSerializer
    permission_classes = [IsSystemAdmin]
    queryset = User.objects.all()


class RequisitionListCreateView(generics.ListCreateAPIView):
    """List requests visible to the user and create employee-owned drafts."""

    serializer_class = RequisitionSerializer

    def get_queryset(self):
        """Apply role-based visibility and preload related display fields."""
        return filter_queryset_by_role(
            self.request.user,
            Requisition.objects.select_related("requestor").prefetch_related("items"),
        )

    def perform_create(self, serializer):
        """Enforce creator roles and set ownership and department server-side."""
        user = self.request.user
        if user.role != User.ROLE_EMPLOYEE and not (
            user.is_superuser or user.role == User.ROLE_ADMIN
        ):
            raise DRFPermissionDenied("Only employees and administrators can create requisitions.")
        serializer.save(
            requestor=user,
            department=user.department,
            status=Requisition.STATUS_DRAFT,
        )


class RequisitionDetailView(generics.RetrieveUpdateAPIView):
    """Retrieve requests and allow owners or administrators to edit drafts or returned items."""

    serializer_class = RequisitionSerializer

    def get_queryset(self):
        """Limit detail and update lookups to requests visible to the user."""
        return filter_queryset_by_role(
            self.request.user, Requisition.objects.prefetch_related("items")
        )

    def _check_can_edit(self, user, requisition):
        """Verify owner or administrator role and editable request status."""
        is_owner_or_admin = (
            requisition.requestor_id == user.pk
            or user.is_superuser
            or user.role == User.ROLE_ADMIN
        )
        if not is_owner_or_admin or requisition.status not in (
            Requisition.STATUS_DRAFT,
            Requisition.STATUS_REVISION_REQUESTED,
        ):
            raise DRFPermissionDenied(
                "Only the requester or an administrator can edit a draft or returned requisition."
            )

    def update(self, request, *args, **kwargs):
        """Authorize full updates only for the owner or admin of an editable request."""
        requisition = self.get_object()
        self._check_can_edit(request.user, requisition)
        return super().update(request, *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        """Apply the same owner/admin and state restrictions to partial updates."""
        requisition = self.get_object()
        self._check_can_edit(request.user, requisition)
        return super().partial_update(request, *args, **kwargs)


class RequisitionActionView(APIView):
    """Apply role-authorized workflow actions through the REST API."""

    def post(self, request, pk):
        """Validate an action, execute the transaction, and return the new request."""
        requisition = get_object_or_404(
            filter_queryset_by_role(request.user, Requisition.objects.all()), pk=pk
        )
        serializer = RequisitionActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            updated = transition_requisition(
                requisition.pk,
                request.user,
                serializer.validated_data["action"],
                serializer.validated_data.get("comments", ""),
                serializer.validated_data.get("disbursement_method", ""),
                serializer.validated_data.get("budget_line", ""),
            )
        except PermissionDenied as exc:
            raise DRFPermissionDenied(str(exc)) from exc
        except ValidationError as exc:
            raise DRFValidationError(exc.messages) from exc
        return Response(RequisitionSerializer(updated).data)


class LoginAPIView(APIView):
    """Create a Django session from valid API credentials with IP rate limiting and lockout."""

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        """Authenticate the supplied credentials and start a browser-compatible session."""
        raw_username = str(request.data.get("username", "") or "").strip()
        precheck = check_login_allowed(request, raw_username)
        if not precheck.allowed:
            return Response(
                {
                    "detail": precheck.message,
                    "code": precheck.reason,
                    "retry_after": precheck.retry_after,
                },
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(precheck.retry_after)},
            )

        serializer = LoginSerializer(data=request.data, context={"request": request})
        if not serializer.is_valid():
            if raw_username and request.data.get("password"):
                failure = record_failed_login(request, raw_username)
                if not failure.allowed:
                    return Response(
                        {
                            "detail": failure.message,
                            "code": failure.reason,
                            "retry_after": failure.retry_after,
                        },
                        status=status.HTTP_429_TOO_MANY_REQUESTS,
                        headers={"Retry-After": str(failure.retry_after)},
                    )
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        user = serializer.validated_data["user"]
        record_successful_login(user, username=raw_username)
        login(request, user)
        return Response(
            {
                "detail": "Authenticated",
                "user_id": user.pk,
                "must_change_password": bool(getattr(user, "must_change_password", False)),
            }
        )


class LogoutAPIView(APIView):
    """End the current authenticated API session."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        """Invalidate the session and return a confirmation."""
        logout(request)
        return Response({"detail": "Logged out successfully."})


class PasswordChangeAPIView(APIView):
    """Allow an authenticated API user to complete their first-login password reset."""

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        """Validate the current and new password, clear must_change_password, and keep session active."""
        serializer = PasswordChangeSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        user = request.user
        user.set_password(serializer.validated_data["new_password"])
        user.must_change_password = False
        user.save(update_fields=["password", "must_change_password"])
        update_session_auth_hash(request, user)
        return Response(
            {"detail": "Password updated successfully.", "must_change_password": False}
        )


class ProtectedFileAPIView(APIView):
    """Serve evidence through the same access checks as browser downloads."""

    def get(self, request, kind, pk):
        """Return a protected file after verifying request visibility."""
        return _protected_file_response(request.user, kind, pk)


class RequisitionDownloadAPIView(APIView):
    """Download a printable PDF requisition form through the REST API."""

    def get(self, request, pk):
        """Return the generated PDF form if the user is authorized for Finance filing."""
        try:
            return _requisition_pdf_response(request.user, pk)
        except PermissionDenied as exc:
            raise DRFPermissionDenied(str(exc)) from exc


class RequisitionLogListView(generics.ListAPIView):
    """List audit history only for requests visible to the current user."""

    serializer_class = RequisitionLogSerializer

    def get_queryset(self):
        """Filter log entries by the user's visible request IDs."""
        visible_ids = filter_queryset_by_role(
            self.request.user, Requisition.objects.all()
        ).values("id")
        return RequisitionLog.objects.filter(requisition_id__in=visible_ids).select_related(
            "actor", "requisition"
        )


class AccountabilitySubmissionListCreateView(generics.ListCreateAPIView):
    """List visible liquidation reports and submit new reports for review."""

    serializer_class = AccountabilitySubmissionSerializer

    def get_queryset(self):
        """Return only submissions attached to requests visible to the user."""
        visible_ids = filter_queryset_by_role(
            self.request.user, Requisition.objects.all()
        ).values("id")
        return AccountabilitySubmission.objects.filter(
            requisition_id__in=visible_ids
        ).select_related("requisition", "submitted_by")

    def create(self, request, *args, **kwargs):
        """Save evidence and transition its request atomically."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        requisition = serializer.validated_data["requisition"]
        if not can_execute_action(request.user, requisition, "SUBMIT_ACCOUNTABILITY"):
            raise DRFPermissionDenied(
                "Only the requester or finance staff can submit accountability evidence."
            )
        with transaction.atomic():
            submission = serializer.save(submitted_by=request.user)
            try:
                transition_requisition(
                    requisition.pk,
                    request.user,
                    "SUBMIT_ACCOUNTABILITY",
                    "Accountability evidence submitted.",
                )
            except (PermissionDenied, ValidationError) as exc:
                raise DRFValidationError(str(exc)) from exc
        return Response(self.get_serializer(submission).data, status=status.HTTP_201_CREATED)


class AttachmentListCreateView(generics.ListCreateAPIView):
    """List visible attachments and accept authorized evidence uploads."""

    serializer_class = AttachmentSerializer

    def get_queryset(self):
        """Return attachment metadata only for visible requests."""
        visible_ids = filter_queryset_by_role(
            self.request.user, Requisition.objects.all()
        ).values("id")
        return Attachment.objects.filter(requisition_id__in=visible_ids).select_related(
            "requisition", "uploaded_by"
        )

    def perform_create(self, serializer):
        """Enforce request visibility, uploader role, and open-request status."""
        requisition = serializer.validated_data["requisition"]
        if not filter_queryset_by_role(
            self.request.user, Requisition.objects.filter(pk=requisition.pk)
        ).exists():
            raise DRFPermissionDenied("You cannot upload files for this requisition.")
        if requisition.requestor_id != self.request.user.pk and self.request.user.role not in (
            User.ROLE_FINANCE,
            User.ROLE_ADMIN,
        ):
            raise DRFPermissionDenied("Only the requester or finance staff can upload files.")
        if requisition.status in (
            Requisition.STATUS_COMPLETED,
            Requisition.STATUS_REJECTED,
        ):
            raise DRFPermissionDenied("Files cannot be added to a closed requisition.")
        serializer.save(uploaded_by=self.request.user)
