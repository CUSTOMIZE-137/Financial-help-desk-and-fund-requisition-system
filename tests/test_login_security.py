"""Tests for combined IP rate limiting and per-account lockout on all login endpoints."""

from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from requisitions.auth_security import get_client_ip, unlock_user_account
from requisitions.enrollment import issue_temporary_credentials
from requisitions.models import User


@override_settings(
    LOGIN_LOCKOUT_THRESHOLD=5,
    LOGIN_LOCKOUT_WINDOW_SECONDS=900,
    LOGIN_LOCKOUT_DURATION_SECONDS=900,
    LOGIN_IP_RATE_LIMIT=20,
    LOGIN_IP_RATE_WINDOW_SECONDS=300,
    LOGIN_TRUSTED_PROXY_COUNT=0,
)
class LoginSecurityTests(TestCase):
    """Verify per-account lockout and per-IP rate limiting across web, API, and admin logins."""

    def setUp(self):
        cache.clear()
        self.password = "StrongPass!2026"
        self.user = User.objects.create_user(
            username="alice",
            email="alice@example.org",
            password=self.password,
            role=User.ROLE_EMPLOYEE,
            department="Programs",
        )
        self.other_user = User.objects.create_user(
            username="bob",
            email="bob@example.org",
            password=self.password,
            role=User.ROLE_SUPERVISOR,
            department="Programs",
        )
        self.staff_admin = User.objects.create_superuser(
            username="sysadmin",
            email="admin@example.org",
            password=self.password,
            role=User.ROLE_ADMIN,
        )

    def tearDown(self):
        cache.clear()

    def test_web_login_locks_account_after_threshold_and_blocks_even_from_new_ip(self):
        """Five failed web logins lock the account across IPs; valid sign-in works after expiry."""
        login_url = reverse("login")

        for attempt in range(1, 5):
            resp = self.client.post(
                login_url,
                {"username": "alice", "password": "wrong-password"},
                REMOTE_ADDR=f"198.51.100.{attempt}",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Invalid username or password")
            self.assertContains(resp, 'value="alice"')

        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 4)
        self.assertFalse(self.user.is_locked_out)

        # 5th failure triggers lockout immediately with HTTP 429 + Retry-After.
        fifth = self.client.post(
            login_url,
            {"username": "alice", "password": "wrong-password"},
            REMOTE_ADDR="198.51.100.5",
        )
        self.assertEqual(fifth.status_code, 429)
        self.assertIn("Retry-After", fifth)
        self.assertContains(fifth, "temporarily locked", status_code=429)

        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 5)
        self.assertTrue(self.user.is_locked_out)

        # Even with the correct password from a brand-new IP, the locked account is blocked.
        blocked_valid = self.client.post(
            login_url,
            {"username": "alice", "password": self.password},
            REMOTE_ADDR="203.0.113.99",
        )
        self.assertEqual(blocked_valid.status_code, 429)
        self.assertIn("Retry-After", blocked_valid)

        # Once the lockout expires, valid credentials succeed and reset counters.
        User.objects.filter(pk=self.user.pk).update(
            locked_until=timezone.now() - timedelta(seconds=1)
        )
        cache.clear()

        ok = self.client.post(
            login_url,
            {"username": "alice", "password": self.password},
            REMOTE_ADDR="203.0.113.100",
        )
        self.assertRedirects(ok, reverse("dashboard"))
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)
        self.assertIsNone(self.user.locked_until)
        self.assertIsNone(self.user.last_failed_login_at)

    def test_api_login_lockout_and_validation_behavior(self):
        """API login returns 400 before threshold, 429 JSON with Retry-After once locked."""
        api_url = reverse("api-login")

        # Malformed request missing password returns 400 and does not increment account failures.
        missing_pw = self.client.post(
            api_url,
            {"username": "alice"},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.10",
        )
        self.assertEqual(missing_pw.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 0)

        for i in range(4):
            resp = self.client.post(
                api_url,
                {"username": "alice", "password": "bad"},
                content_type="application/json",
                REMOTE_ADDR=f"198.51.100.{20 + i}",
            )
            self.assertEqual(resp.status_code, 400)

        # 5th failure locks account (case-insensitive username check too).
        locked = self.client.post(
            api_url,
            {"username": "ALICE", "password": "bad"},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.25",
        )
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked)
        payload = locked.json()
        self.assertEqual(payload["code"], "account_locked")
        self.assertGreater(payload["retry_after"], 0)
        self.assertIn("temporarily locked", payload["detail"])

        # Correct password is still rejected with 429 while locked.
        still_locked = self.client.post(
            api_url,
            {"username": "alice", "password": self.password},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.26",
        )
        self.assertEqual(still_locked.status_code, 429)
        self.assertEqual(still_locked.json()["code"], "account_locked")

    def test_lockout_is_shared_across_web_api_and_admin_login_endpoints(self):
        """Failures across /login/, /api/auth/login/, and /admin/login/ accumulate together."""
        # 2 failures on web login
        for _ in range(2):
            r = self.client.post(
                reverse("login"),
                {"username": "sysadmin", "password": "wrong"},
                REMOTE_ADDR="198.51.100.30",
            )
            self.assertEqual(r.status_code, 200)

        # 2 failures on API login
        for _ in range(2):
            r = self.client.post(
                reverse("api-login"),
                {"username": "sysadmin", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR="198.51.100.31",
            )
            self.assertEqual(r.status_code, 400)

        # 5th failure on Django admin login locks the account
        admin_resp = self.client.post(
            "/admin/login/",
            {"username": "sysadmin", "password": "wrong"},
            REMOTE_ADDR="198.51.100.32",
        )
        self.assertEqual(admin_resp.status_code, 429)
        self.assertIn("Retry-After", admin_resp)
        self.assertContains(admin_resp, "temporarily locked", status_code=429)

        # Valid admin credentials are now blocked too
        blocked_admin = self.client.post(
            "/admin/login/",
            {"username": "sysadmin", "password": self.password},
            REMOTE_ADDR="198.51.100.33",
        )
        self.assertEqual(blocked_admin.status_code, 429)

    @override_settings(LOGIN_IP_RATE_LIMIT=6, LOGIN_IP_RATE_WINDOW_SECONDS=300)
    def test_ip_rate_limit_stops_credential_spraying_without_blocking_other_ips(self):
        """Spraying distinct accounts from one IP hits IP rate limit while other IPs stay allowed."""
        api_url = reverse("api-login")
        attacker_ip = "203.0.113.55"

        # 6 attempts across 6 different usernames (none hits the 5-attempt account lockout).
        for idx in range(6):
            resp = self.client.post(
                api_url,
                {"username": f"user_{idx}", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR=attacker_ip,
            )
            self.assertEqual(resp.status_code, 400)

        # 7th attempt from the same IP is blocked by IP rate limiting even with valid credentials.
        throttled = self.client.post(
            api_url,
            {"username": "bob", "password": self.password},
            content_type="application/json",
            REMOTE_ADDR=attacker_ip,
        )
        self.assertEqual(throttled.status_code, 429)
        self.assertIn("Retry-After", throttled)
        self.assertEqual(throttled.json()["code"], "ip_rate_limited")

        # Another IP can still sign in cleanly.
        legit = self.client.post(
            api_url,
            {"username": "bob", "password": self.password},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.88",
        )
        self.assertEqual(legit.status_code, 200)

    @override_settings(LOGIN_IP_RATE_LIMIT=3, LOGIN_IP_RATE_WINDOW_SECONDS=300)
    def test_successful_login_does_not_reset_ip_rate_limit(self):
        """Interspersing a valid login cannot reset an IP's rate-limit counter."""
        api_url = reverse("api-login")
        ip = "203.0.113.77"

        r1 = self.client.post(
            api_url,
            {"username": "bob", "password": self.password},
            content_type="application/json",
            REMOTE_ADDR=ip,
        )
        self.assertEqual(r1.status_code, 200)
        self.client.logout()

        for suffix in ("u1", "u2"):
            r = self.client.post(
                api_url,
                {"username": suffix, "password": "bad"},
                content_type="application/json",
                REMOTE_ADDR=ip,
            )
            self.assertEqual(r.status_code, 400)

        # 4th request from same IP exceeds limit of 3.
        r4 = self.client.post(
            api_url,
            {"username": "u3", "password": "bad"},
            content_type="application/json",
            REMOTE_ADDR=ip,
        )
        self.assertEqual(r4.status_code, 429)
        self.assertEqual(r4.json()["code"], "ip_rate_limited")

    def test_unknown_username_locks_out_identically_to_prevent_enumeration(self):
        """Nonexistent usernames trigger the exact same lockout threshold and 429 response."""
        api_url = reverse("api-login")
        for idx in range(4):
            resp = self.client.post(
                api_url,
                {"username": "ghost_account", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR=f"198.51.100.{40 + idx}",
            )
            self.assertEqual(resp.status_code, 400)

        fifth = self.client.post(
            api_url,
            {"username": "ghost_account", "password": "wrong"},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.44",
        )
        self.assertEqual(fifth.status_code, 429)
        self.assertEqual(fifth.json()["code"], "account_locked")
        self.assertIn("temporarily locked", fifth.json()["detail"])

    @override_settings(LOGIN_IP_RATE_LIMIT=2, LOGIN_TRUSTED_PROXY_COUNT=0)
    def test_spoofed_x_forwarded_for_ignored_when_trusted_proxy_count_is_zero(self):
        """Rotating fake X-Forwarded-For headers cannot bypass IP rate limiting without trusted proxies."""
        api_url = reverse("api-login")
        for idx in range(2):
            resp = self.client.post(
                api_url,
                {"username": f"spray_{idx}", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_FORWARDED_FOR=f"10.0.0.{idx + 1}",
            )
            self.assertEqual(resp.status_code, 400)

        blocked = self.client.post(
            api_url,
            {"username": "spray_3", "password": "wrong"},
            content_type="application/json",
            REMOTE_ADDR="127.0.0.1",
            HTTP_X_FORWARDED_FOR="10.0.0.99",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "ip_rate_limited")

    @override_settings(LOGIN_IP_RATE_LIMIT=2, LOGIN_TRUSTED_PROXY_COUNT=1)
    def test_trusted_proxy_uses_rightmost_hop_ignoring_spoofed_leftmost_xff(self):
        """Behind 1 trusted proxy (e.g. Caddy), client-prepended XFF entries cannot evade rate limits."""
        api_url = reverse("api-login")
        for idx in range(2):
            resp = self.client.post(
                api_url,
                {"username": f"proxy_spray_{idx}", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_FORWARDED_FOR=f"192.0.2.{idx + 1}, 203.0.113.10",
            )
            self.assertEqual(resp.status_code, 400)

        # Spoofing a new leftmost IP still maps to the proxy-appended 203.0.113.10.
        blocked = self.client.post(
            api_url,
            {"username": "proxy_spray_3", "password": "wrong"},
            content_type="application/json",
            REMOTE_ADDR="127.0.0.1",
            HTTP_X_FORWARDED_FOR="192.0.2.250, 203.0.113.10",
        )
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.json()["code"], "ip_rate_limited")

        # Sanity-check helper directly.
        req = self.client.get(
            reverse("login"),
            REMOTE_ADDR="127.0.0.1",
            HTTP_X_FORWARDED_FOR="192.0.2.1, 203.0.113.10",
        ).wsgi_request
        self.assertEqual(get_client_ip(req), "203.0.113.10")

    def test_unlock_user_account_and_reissue_credentials_clear_lockout(self):
        """Admin unlock and re-issuing temporary credentials immediately restore login access."""
        api_url = reverse("api-login")
        for idx in range(5):
            self.client.post(
                api_url,
                {"username": "alice", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR=f"198.51.100.{60 + idx}",
            )
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_locked_out)

        # Direct unlock clears both DB and cache.
        unlock_user_account(self.user)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_locked_out)
        self.assertEqual(self.user.failed_login_attempts, 0)

        ok = self.client.post(
            api_url,
            {"username": "alice", "password": self.password},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.70",
        )
        self.assertEqual(ok.status_code, 200)
        self.client.logout()

        # Lock again, then re-issue temporary credentials (admin enrollment flow).
        for idx in range(5):
            self.client.post(
                api_url,
                {"username": "alice", "password": "wrong"},
                content_type="application/json",
                REMOTE_ADDR=f"198.51.100.{71 + idx}",
            )
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_locked_out)

        result = issue_temporary_credentials(self.user, send_invite=False)
        self.user.refresh_from_db()
        self.assertFalse(self.user.is_locked_out)

        ok2 = self.client.post(
            api_url,
            {"username": "alice", "password": result.temporary_password},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.80",
        )
        self.assertEqual(ok2.status_code, 200)

    def test_stale_failure_window_resets_counter_instead_of_locking(self):
        """Failures outside LOGIN_LOCKOUT_WINDOW_SECONDS do not accumulate toward lockout."""
        User.objects.filter(pk=self.user.pk).update(
            failed_login_attempts=4,
            last_failed_login_at=timezone.now() - timedelta(seconds=1000),
            locked_until=None,
        )

        resp = self.client.post(
            reverse("api-login"),
            {"username": "alice", "password": "wrong"},
            content_type="application/json",
            REMOTE_ADDR="198.51.100.90",
        )
        self.assertEqual(resp.status_code, 400)
        self.user.refresh_from_db()
        self.assertEqual(self.user.failed_login_attempts, 1)
        self.assertFalse(self.user.is_locked_out)
