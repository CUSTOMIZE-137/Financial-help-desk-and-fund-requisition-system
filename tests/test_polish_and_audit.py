"""Regression tests covering SEO/metadata, accessibility, error pages, forms, and link integrity."""

from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
import struct
import tempfile
import xml.etree.ElementTree as ET

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from requisitions.models import Requisition, User


class _PageInspector(HTMLParser):
    """Parse an HTML response to verify titles, meta tags, headings, images, inline styles, and links."""

    def __init__(self):
        super().__init__()
        self.in_title = False
        self.title_parts = []
        self.meta = {}
        self.links = []
        self.rel_links = {}
        self.headings = []
        self.images = []
        self.inline_style_tags = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "meta":
            key = attr_map.get("name") or attr_map.get("property")
            if key:
                self.meta[key.lower()] = attr_map.get("content", "")
        elif tag == "link":
            rel = (attr_map.get("rel") or "").lower()
            if rel:
                self.rel_links.setdefault(rel, []).append(attr_map.get("href", ""))
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.headings.append(int(tag[1]))
        elif tag == "img":
            self.images.append(attr_map)
        elif tag == "a":
            href = attr_map.get("href")
            if href is not None:
                self.links.append(href)
        elif tag == "script":
            src = attr_map.get("src")
            if src:
                self.scripts.append(src)
        if "style" in attr_map:
            self.inline_style_tags.append((tag, attr_map["style"]))

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return "".join(self.title_parts).strip()


def _inspect_html(response) -> _PageInspector:
    parser = _PageInspector()
    parser.feed(response.content.decode("utf-8"))
    return parser


class SitePolishAndAuditTests(TestCase):
    """Verify metadata, social previews, error pages, accessibility, and interactive flows."""

    def setUp(self):
        self.employee = User.objects.create_user(
            username="audit_emp",
            email="emp@example.org",
            password="test-password-123",
            first_name="Amina",
            last_name="Kigozi",
            role=User.ROLE_EMPLOYEE,
            department="Programs",
        )
        self.admin = User.objects.create_user(
            username="audit_admin",
            email="admin@example.org",
            password="test-password-123",
            first_name="David",
            last_name="Ssemakula",
            role=User.ROLE_ADMIN,
            department="Operations",
        )
        self.auditor = User.objects.create_user(
            username="audit_ia",
            email="ia@example.org",
            password="test-password-123",
            first_name="Grace",
            last_name="Namono",
            role=User.ROLE_INTERNAL_AUDIT,
            department="Audit",
        )
        self.requisition = Requisition.objects.create(
            requestor=self.employee,
            title="Annual Youth Outreach & Nutrition Clinic",
            description="Deliver community health screenings and nutrition guidance.",
            amount=Decimal("450000.00"),
            currency="UGX",
            department="Programs",
            indicator="200 children screened",
        )

    def test_og_preview_image_asset_is_valid_1200x630_png(self):
        og_path = Path(settings.BASE_DIR) / "static" / "images" / "og-preview.png"
        self.assertTrue(og_path.is_file(), "static/images/og-preview.png must exist")
        header = og_path.read_bytes()[:24]
        self.assertTrue(header.startswith(b"\x89PNG\r\n\x1a\n"))
        width, height = struct.unpack(">II", header[16:24])
        self.assertEqual((width, height), (1200, 630))

    @override_settings(
        CANONICAL_SITE_URL="https://finance.mukisafoundation.org",
        ENABLE_VERCEL_SPEED_INSIGHTS=False,
    )
    def test_every_page_has_unique_metadata_valid_headings_alt_text_and_no_inline_styles(self):
        pages = [
            (None, reverse("login")),
            (self.employee, reverse("dashboard")),
            (self.employee, reverse("requisition-create")),
            (self.employee, reverse("requisition-detail", args=[self.requisition.pk])),
            (self.employee, reverse("requisition-edit", args=[self.requisition.pk])),
            (self.employee, reverse("signature-settings")),
            (self.employee, reverse("password-change")),
            (self.admin, reverse("approval-queue")),
            (self.admin, reverse("user-enrollment")),
            (self.auditor, reverse("internal-audit-report")),
        ]

        # Also test accountability page on a disbursed requisition.
        disbursed_req = Requisition.objects.create(
            requestor=self.employee,
            title="Disbursed Field Training",
            description="Field staff training session.",
            amount=Decimal("200000.00"),
            currency="UGX",
            department="Programs",
            indicator="20 staff trained",
            status=Requisition.STATUS_DISBURSED,
        )
        pages.append((self.employee, reverse("accountability-create", args=[disbursed_req.pk])))

        seen_titles = set()
        seen_descriptions = set()

        for user, url in pages:
            self.client.logout()
            if user is not None:
                self.client.force_login(user)
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200, f"Unexpected status for {url}")
            page = _inspect_html(response)

            # Unique title & meta description on every page.
            self.assertTrue(page.title, f"Missing <title> on {url}")
            self.assertNotIn(page.title, seen_titles, f"Duplicate <title> '{page.title}' on {url}")
            seen_titles.add(page.title)

            desc = page.meta.get("description", "").strip()
            self.assertTrue(len(desc) >= 25, f"Missing/too-short meta description on {url}")
            self.assertNotIn(desc, seen_descriptions, f"Duplicate meta description on {url}")
            seen_descriptions.add(desc)

            # Canonical URL, manifest, favicon, Open Graph & Twitter Card tags.
            self.assertEqual(
                page.rel_links.get("canonical"),
                [f"https://finance.mukisafoundation.org{url}"],
                f"Incorrect canonical link on {url}",
            )
            self.assertIn(reverse("web-manifest"), page.rel_links.get("manifest", []))
            self.assertEqual(page.meta.get("og:type"), "website")
            self.assertEqual(
                page.meta.get("og:image"),
                "https://finance.mukisafoundation.org/static/images/og-preview.png",
            )
            self.assertEqual(page.meta.get("og:image:width"), "1200")
            self.assertEqual(page.meta.get("og:image:height"), "630")
            self.assertEqual(page.meta.get("twitter:card"), "summary_large_image")

            # Valid heading hierarchy: exactly one <h1>, never skip levels (e.g. h1 -> h3).
            self.assertEqual(page.headings.count(1), 1, f"Expected exactly 1 <h1> on {url}, got {page.headings}")
            self.assertEqual(page.headings[0], 1, f"First heading must be <h1> on {url}, got {page.headings}")
            for prev_level, curr_level in zip(page.headings, page.headings[1:]):
                self.assertLessEqual(
                    curr_level - prev_level,
                    1,
                    f"Skipped heading level h{prev_level} -> h{curr_level} on {url}",
                )

            # Every <img> must have descriptive alt text.
            for img in page.images:
                self.assertTrue(
                    (img.get("alt") or "").strip(),
                    f"Image missing alt text on {url}: {img}",
                )

            # Zero inline style="..." hacks.
            self.assertEqual(
                page.inline_style_tags,
                [],
                f"Found inline styles on {url}: {page.inline_style_tags}",
            )

            # No 404-causing Vercel Speed Insights script when disabled locally.
            self.assertNotIn("/_vercel/speed-insights/script.js", page.scripts)

            # Zero dead placeholder links ("#" or empty).
            for href in page.links:
                self.assertNotEqual(href.strip(), "#", f"Found dead '#' link on {url}")
                self.assertNotEqual(href.strip(), "", f"Found empty href link on {url}")

    @override_settings(
        ALLOWED_HOSTS=["finance.mukisafoundation.org", "testserver"],
        CANONICAL_SITE_URL="https://finance.mukisafoundation.org",
        IS_VERCEL_PREVIEW=False,
    )
    def test_robots_sitemap_and_manifest_on_production_domain(self):
        robots = self.client.get(reverse("robots-txt"), HTTP_HOST="finance.mukisafoundation.org")
        self.assertEqual(robots.status_code, 200)
        body = robots.content.decode("utf-8")
        self.assertIn("Allow: /login/", body)
        self.assertIn("Disallow: /admin/", body)
        self.assertIn("Sitemap: https://finance.mukisafoundation.org/sitemap.xml", body)

        sitemap = self.client.get(reverse("sitemap-xml"), HTTP_HOST="finance.mukisafoundation.org")
        self.assertEqual(sitemap.status_code, 200)
        self.assertIn("application/xml", sitemap["Content-Type"])
        root = ET.fromstring(sitemap.content)
        locs = [el.text for el in root.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
        self.assertEqual(locs, ["https://finance.mukisafoundation.org/login/"])

        manifest = self.client.get(reverse("web-manifest"))
        self.assertEqual(manifest.status_code, 200)
        data = manifest.json()
        self.assertEqual(data["short_name"], "FinanceDesk")
        self.assertTrue(len(data["icons"]) >= 3)

    @override_settings(ALLOWED_HOSTS=["my-app-preview.vercel.app", "testserver"])
    def test_vercel_preview_domain_blocks_search_indexing(self):
        robots = self.client.get(reverse("robots-txt"), HTTP_HOST="my-app-preview.vercel.app")
        self.assertEqual(robots.status_code, 200)
        self.assertEqual(robots.content.decode("utf-8").strip(), "User-agent: *\nDisallow: /")

        login_resp = self.client.get(reverse("login"), HTTP_HOST="my-app-preview.vercel.app")
        self.assertEqual(login_resp.status_code, 200)
        self.assertEqual(login_resp["X-Robots-Tag"], "noindex, nofollow")
        page = _inspect_html(login_resp)
        self.assertEqual(page.meta.get("robots"), "noindex, nofollow")

    def test_custom_error_pages_render_cleanly(self):
        from requisitions import views

        self.client.force_login(self.employee)

        # 403 Forbidden (employee trying to open admin enrollment)
        resp_403 = self.client.get(reverse("user-enrollment"))
        self.assertEqual(resp_403.status_code, 403)
        self.assertContains(resp_403, "ERROR 403", status_code=403)
        self.assertContains(resp_403, "Return to dashboard", status_code=403)

        # 404 Not Found
        resp_404 = self.client.get("/this-page-does-not-exist/")
        self.assertEqual(resp_404.status_code, 404)
        self.assertContains(resp_404, "ERROR 404", status_code=404)
        self.assertContains(resp_404, "Page not found", status_code=404)

        # Direct handler verification for 400 and standalone 500
        req = self.client.get(reverse("login")).wsgi_request
        resp_400 = views.bad_request_view(req)
        self.assertEqual(resp_400.status_code, 400)
        self.assertIn(b"ERROR 400", resp_400.content)

        resp_500 = views.server_error_view(req)
        self.assertEqual(resp_500.status_code, 500)
        self.assertIn(b"ERROR 500", resp_500.content)

    def test_internal_audit_report_handles_invalid_period_gracefully(self):
        self.client.force_login(self.auditor)
        resp = self.client.get(
            reverse("internal-audit-report"),
            {"period": "month", "year": "invalid", "month": "99"},
        )
        self.assertEqual(resp.status_code, 400)
        self.assertContains(resp, "Invalid report period selected", status_code=400)

    def test_signature_page_validates_empty_upload_avoids_broken_media_link_and_supports_remove(self):
        png_1x1 = (
            b"\x89PNG\r\n\x1a\n"
            b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
            b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
            b"\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        with tempfile.TemporaryDirectory() as media_root:
            with override_settings(MEDIA_ROOT=media_root):
                self.client.force_login(self.employee)

                # Submitting without choosing a file shows a clear error instead of falsely succeeding.
                empty_resp = self.client.post(reverse("signature-settings"), {})
                self.assertEqual(empty_resp.status_code, 200)
                self.assertContains(
                    empty_resp, "Please choose a PNG or JPEG signature image to upload."
                )

                # Uploading a valid signature succeeds and renders a protected preview URL (no broken /media/ link).
                upload_resp = self.client.post(
                    reverse("signature-settings"),
                    {
                        "signature_image": SimpleUploadedFile(
                            "sig.png", png_1x1, content_type="image/png"
                        )
                    },
                )
                self.assertRedirects(upload_resp, reverse("signature-settings"))
                get_resp = self.client.get(reverse("signature-settings"))
                self.assertEqual(get_resp.status_code, 200)
                self.assertContains(
                    get_resp, reverse("protected-file", args=["signature", self.employee.pk])
                )
                self.assertNotContains(get_resp, 'href="/media/')

                # Removing the signature works cleanly.
                rm_resp = self.client.post(
                    reverse("signature-settings"), {"signature_action": "remove"}
                )
                self.assertRedirects(rm_resp, reverse("signature-settings"))
                self.employee.refresh_from_db()
                self.assertFalse(bool(self.employee.signature_image))

    def test_failed_login_preserves_submitted_username(self):
        resp = self.client.post(
            reverse("login"),
            {"username": "audit_emp", "password": "wrong-password"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'value="audit_emp"')
        self.assertContains(resp, "Invalid username or password")

    def test_all_rendered_internal_links_resolve_and_empty_and_long_text_states_are_valid(self):
        # Empty-state heading hierarchy & rendering checks
        fresh_emp = User.objects.create_user(
            username="fresh_emp",
            email="fresh@example.org",
            password="test-password-123",
            role=User.ROLE_EMPLOYEE,
            department="Programs",
        )
        empty_checks = [
            (fresh_emp, reverse("dashboard"), "No requests to show yet"),
            (self.admin, reverse("approval-queue"), "Queue clear"),
            (self.auditor, reverse("internal-audit-report") + "?period=year&year=2020", "No requests in this period"),
        ]
        for user, url, expected_text in empty_checks:
            self.client.force_login(user)
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, expected_text)
            page = _inspect_html(resp)
            self.assertEqual(page.headings.count(1), 1, f"Empty state missing single <h1> on {url}")
            for prev_level, curr_level in zip(page.headings, page.headings[1:]):
                self.assertLessEqual(
                    curr_level - prev_level,
                    1,
                    f"Empty state skipped heading h{prev_level}->h{curr_level} on {url}",
                )

        # Long unbroken text renders cleanly on dashboard and detail
        long_req = Requisition.objects.create(
            requestor=self.employee,
            title="X" * 190,
            description="LongUnbrokenJustificationToken" * 20,
            amount=Decimal("987654321.50"),
            currency="UGX",
            department="Programs",
            indicator="Indicator" * 20,
        )
        self.client.force_login(self.employee)
        for url in (
            reverse("dashboard"),
            reverse("requisition-detail", args=[long_req.pk]),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "X" * 50)

        # Crawl every rendered internal link across all role portals and verify none 404/500
        crawl_matrix = [
            (self.employee, [reverse("dashboard"), reverse("requisition-detail", args=[self.requisition.pk]), reverse("requisition-create"), reverse("signature-settings"), reverse("password-change")]),
            (self.admin, [reverse("dashboard"), reverse("approval-queue"), reverse("user-enrollment")]),
            (self.auditor, [reverse("dashboard"), reverse("internal-audit-report")]),
        ]
        for user, start_urls in crawl_matrix:
            self.client.force_login(user)
            for start_url in start_urls:
                resp = self.client.get(start_url)
                self.assertEqual(resp.status_code, 200, f"Start URL failed: {start_url}")
                page = _inspect_html(resp)
                for href in page.links:
                    if href.startswith("#") or href.startswith("http"):
                        continue
                    target = f"{start_url}{href}" if href.startswith("?") else href
                    link_resp = self.client.get(target)
                    self.assertIn(
                        link_resp.status_code,
                        (200, 302),
                        f"Broken link '{href}' (resolved '{target}') found on {start_url} -> HTTP {link_resp.status_code}",
                    )

    def test_dashboard_search_status_filter_pagination_and_action_needed_banner(self):
        """Dashboard exposes search, status filtering, pagination past 10 rows, and Zeigarnik resume banner."""
        for idx in range(12):
            Requisition.objects.create(
                requestor=self.employee,
                title=f"Bulk Request {idx + 1}",
                description="Support community activity.",
                amount=Decimal("100000.00"),
                currency="UGX",
                department="Programs",
                indicator="Indicator tracked",
                status=Requisition.STATUS_PENDING_SUPERVISOR if idx % 2 == 0 else Requisition.STATUS_COMPLETED,
            )

        self.client.force_login(self.employee)

        # Page 1 shows 10 items + pagination link to page 2 + Action needed banner (for self.requisition draft)
        page1 = self.client.get(reverse("dashboard"))
        self.assertEqual(page1.status_code, 200)
        self.assertContains(page1, "Page 1 of 2")
        self.assertContains(page1, "Action needed")
        self.assertContains(page1, "View my action items")

        # Page 2 reaches older items beyond the first 10
        page2 = self.client.get(reverse("dashboard"), {"page": "2"})
        self.assertEqual(page2.status_code, 200)
        self.assertContains(page2, "Page 2 of 2")

        # Search by #ID and by title keyword
        id_search = self.client.get(reverse("dashboard"), {"q": f"#{self.requisition.pk}"})
        self.assertEqual(id_search.status_code, 200)
        self.assertContains(id_search, "Annual Youth Outreach")
        self.assertNotContains(id_search, "Bulk Request 1")

        title_search = self.client.get(reverse("dashboard"), {"q": "Nutrition Clinic"})
        self.assertEqual(title_search.status_code, 200)
        self.assertContains(title_search, "Annual Youth Outreach")
        self.assertNotContains(title_search, "Bulk Request 2")

        # Filter to action_needed returns only drafts/revisions/disbursed owned by user
        action_resp = self.client.get(reverse("dashboard"), {"status": "action_needed"})
        self.assertEqual(action_resp.status_code, 200)
        self.assertContains(action_resp, "Annual Youth Outreach")
        self.assertNotContains(action_resp, "Bulk Request 2")

    def test_workflow_stepper_action_hierarchy_and_approval_queue_progressive_disclosure(self):
        """Detail shows workflow stepper and 3-tier action hierarchy; queue uses progressive disclosure."""
        supervisor = User.objects.create_user(
            username="ux_supervisor",
            email="sup@example.org",
            password="test-password-123",
            first_name="Samuel",
            last_name="Okello",
            role=User.ROLE_SUPERVISOR,
            department="Programs",
        )
        pending_req = Requisition.objects.create(
            requestor=self.employee,
            title="Clinic Equipment Requisition",
            description="Purchase essential diagnostic supplies.",
            amount=Decimal("850000.00"),
            currency="UGX",
            department="Programs",
            indicator="4 clinics equipped",
            status=Requisition.STATUS_PENDING_SUPERVISOR,
        )

        self.client.force_login(supervisor)

        detail = self.client.get(reverse("requisition-detail", args=[pending_req.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Workflow progress")
        self.assertContains(detail, "Program approval track")
        self.assertContains(detail, 'aria-current="step"')
        self.assertContains(detail, 'class="button approve full"')
        self.assertContains(detail, 'class="button secondary full"')
        self.assertContains(detail, 'class="action-danger-zone"')
        self.assertContains(detail, 'class="button danger-outline full"')
        self.assertContains(detail, 'id="confirm-dialog"')

        queue = self.client.get(reverse("approval-queue"))
        self.assertEqual(queue.status_code, 200)
        self.assertContains(queue, 'class="button approve sm"')
        self.assertContains(queue, 'class="queue-more-actions"')
        self.assertContains(queue, "Revise or reject")
        self.assertContains(queue, f'id="queue-comment-{pending_req.pk}"')

    def test_postel_comma_normalization_prefilled_team_lead_and_human_month_names(self):
        """Forms tolerate comma-formatted amounts, prefill team lead, and render readable month names."""
        self.client.force_login(self.employee)

        # Prefilled team_lead on create page + chunked fieldset structure
        create_get = self.client.get(reverse("requisition-create"))
        self.assertEqual(create_get.status_code, 200)
        self.assertContains(create_get, 'value="Amina Kigozi"')
        self.assertContains(create_get, "1. Core request")
        self.assertContains(create_get, "2. Program &amp; monitoring details")

        # Submitting comma-formatted UGX budget succeeds
        create_post = self.client.post(
            reverse("requisition-create"),
            {
                "activity_type": Requisition.ACTIVITY_ADMINISTRATIVE,
                "title": "Office Internet Renewal",
                "description": "Quarterly fiber link subscription.",
                "item_description[]": ["Fiber internet (3 months)"],
                "quantity[]": ["3"],
                "unit_cost[]": ["1,250,000"],
                "action_type": "draft",
            },
        )
        self.assertEqual(create_post.status_code, 302)
        created = Requisition.objects.get(title="Office Internet Renewal")
        self.assertEqual(created.amount, Decimal("3750000.00"))

        # Accountability accepts comma-formatted spend
        disbursed = Requisition.objects.create(
            requestor=self.employee,
            title="Workshop Venue",
            description="Hall rental for training.",
            amount=Decimal("500000.00"),
            currency="UGX",
            department="Programs",
            indicator="1 workshop held",
            status=Requisition.STATUS_DISBURSED,
        )
        acc_post = self.client.post(
            reverse("accountability-create", args=[disbursed.pk]),
            {
                "actual_amount_spent": "425,000.50",
                "activity_report": "Completed training workshop with 40 attendees.",
                "receipt_reference": "RCPT-2026-901",
            },
        )
        self.assertEqual(acc_post.status_code, 302)
        disbursed.refresh_from_db()
        self.assertEqual(disbursed.status, Requisition.STATUS_AWAITING_ACCOUNTABILITY)
        self.assertEqual(
            disbursed.accountability_submissions.first().actual_amount_spent,
            Decimal("425000.50"),
        )

        # Internal audit report renders month names instead of raw 1-12 digits
        self.client.force_login(self.auditor)
        report = self.client.get(reverse("internal-audit-report"))
        self.assertEqual(report.status_code, 200)
        self.assertContains(report, ">January</option>")
        self.assertContains(report, ">December</option>")
