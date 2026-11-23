"""Combined IP rate limiting and per-account lockout protection for login endpoints."""

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import ipaddress
import logging
import math
import time

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from requisitions.models import User

logger = logging.getLogger("requisitions.auth_security")

_IP_COUNT_PREFIX = "fh:auth:ip_cnt:"
_IP_EXPIRY_PREFIX = "fh:auth:ip_exp:"
_ACCT_FAIL_PREFIX = "fh:auth:acct_fail:"
_ACCT_LOCK_PREFIX = "fh:auth:acct_lock:"


@dataclass(frozen=True)
class LoginProtectionResult:
    """Decision returned by login rate-limit and account-lockout checks."""

    allowed: bool
    reason: str = ""
    retry_after: int = 0
    message: str = ""


def _int_setting(name: str, default: int) -> int:
    """Read a non-negative integer setting with fallback."""
    try:
        return max(0, int(getattr(settings, name, default)))
    except (TypeError, ValueError):
        return default


def normalize_username(username: str | None) -> str:
    """Canonicalize a submitted username for case-insensitive lockout tracking."""
    return (username or "").strip().lower()


def _hash_key(value: str) -> str:
    """Return a fixed-length cache-safe digest for an IP address or username."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _parse_ip(raw_ip: str | None) -> str | None:
    """Validate and normalize an IPv4 or IPv6 address string."""
    candidate = (raw_ip or "").strip()
    if not candidate:
        return None
    # Strip optional IPv4:port or [IPv6]:port notation from proxy headers.
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    elif candidate.count(":") == 1 and "." in candidate:
        candidate = candidate.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def get_client_ip(request) -> str:
    """Extract the client IP address safely without trusting spoofable leftmost headers.

    When ``LOGIN_TRUSTED_PROXY_COUNT`` is 0 (default for direct access), ``REMOTE_ADDR``
    is always used. When behind ``N`` trusted reverse proxies (e.g. ``1`` behind Caddy
    or Vercel), the IP appended by the outermost trusted proxy (index ``-N`` in
    ``X-Forwarded-For``) is selected so client-injected leftmost entries cannot bypass
    IP rate limiting.
    """
    trusted_proxies = _int_setting("LOGIN_TRUSTED_PROXY_COUNT", 0)
    if trusted_proxies > 0:
        xff = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if xff:
            parts = [part.strip() for part in xff.split(",") if part.strip()]
            if parts:
                idx = max(0, len(parts) - trusted_proxies)
                parsed = _parse_ip(parts[idx])
                if parsed:
                    return parsed
    return _parse_ip(request.META.get("REMOTE_ADDR")) or "unknown"


def _format_wait_duration(seconds: int) -> str:
    """Format a retry delay in human-readable minutes or seconds."""
    seconds = max(1, int(seconds))
    if seconds < 60:
        unit = "second" if seconds == 1 else "seconds"
        return f"{seconds} {unit}"
    minutes = math.ceil(seconds / 60)
    unit = "minute" if minutes == 1 else "minutes"
    return f"{minutes} {unit}"


def _ip_rate_limit_message(retry_after: int) -> str:
    wait = _format_wait_duration(retry_after)
    return f"Too many login attempts from your IP address. Please try again in {wait}."


def _account_lockout_message(retry_after: int) -> str:
    wait = _format_wait_duration(retry_after)
    return (
        "Too many failed sign-in attempts. This account is temporarily locked. "
        f"Please try again in {wait}."
    )


def _consume_ip_rate_limit(client_ip: str) -> LoginProtectionResult:
    """Enforce and increment the per-IP login request counter in cache."""
    limit = _int_setting("LOGIN_IP_RATE_LIMIT", 20)
    window = _int_setting("LOGIN_IP_RATE_WINDOW_SECONDS", 300)
    if limit <= 0 or window <= 0:
        return LoginProtectionResult(allowed=True)

    ip_digest = _hash_key(client_ip)
    count_key = f"{_IP_COUNT_PREFIX}{ip_digest}"
    expiry_key = f"{_IP_EXPIRY_PREFIX}{ip_digest}"
    now_ts = time.time()

    try:
        # Initialize the window atomically; if already present, increment atomically.
        if cache.add(count_key, 1, timeout=window):
            cache.set(expiry_key, now_ts + window, timeout=window)
            count = 1
        else:
            try:
                count = cache.incr(count_key)
            except ValueError:
                cache.set(count_key, 1, timeout=window)
                cache.set(expiry_key, now_ts + window, timeout=window)
                count = 1

        if count > limit:
            expiry_ts = cache.get(expiry_key)
            retry_after = max(1, math.ceil(float(expiry_ts) - now_ts)) if expiry_ts else window
            logger.warning(
                "Login IP rate limit exceeded: ip=%s attempts=%s limit=%s retry_after=%ss",
                client_ip,
                count,
                limit,
                retry_after,
            )
            return LoginProtectionResult(
                allowed=False,
                reason="ip_rate_limited",
                retry_after=retry_after,
                message=_ip_rate_limit_message(retry_after),
            )
    except Exception as exc:
        logger.warning("Cache unavailable during login IP rate limit check: %s", exc)

    return LoginProtectionResult(allowed=True)


def _check_account_lockout(username: str) -> LoginProtectionResult:
    """Check whether the submitted account is currently locked (cache + database)."""
    threshold = _int_setting("LOGIN_LOCKOUT_THRESHOLD", 5)
    duration = _int_setting("LOGIN_LOCKOUT_DURATION_SECONDS", 900)
    if threshold <= 0 or duration <= 0:
        return LoginProtectionResult(allowed=True)

    normalized = normalize_username(username)
    if not normalized:
        return LoginProtectionResult(allowed=True)

    now = timezone.now()
    now_ts = now.timestamp()
    user_digest = _hash_key(normalized)
    lock_key = f"{_ACCT_LOCK_PREFIX}{user_digest}"

    try:
        cached_until = cache.get(lock_key)
        if cached_until is not None:
            remaining = math.ceil(float(cached_until) - now_ts)
            if remaining > 0:
                return LoginProtectionResult(
                    allowed=False,
                    reason="account_locked",
                    retry_after=remaining,
                    message=_account_lockout_message(remaining),
                )
            cache.delete(lock_key)
    except Exception as exc:
        logger.warning("Cache unavailable during account lockout check: %s", exc)

    user = (
        User.objects.filter(username__iexact=normalized)
        .only("pk", "locked_until")
        .first()
    )
    if user and user.locked_until and user.locked_until > now:
        remaining = max(1, math.ceil((user.locked_until - now).total_seconds()))
        try:
            cache.set(lock_key, user.locked_until.timestamp(), timeout=remaining)
        except Exception:
            pass
        return LoginProtectionResult(
            allowed=False,
            reason="account_locked",
            retry_after=remaining,
            message=_account_lockout_message(remaining),
        )

    return LoginProtectionResult(allowed=True)


def check_login_allowed(request, username: str | None) -> LoginProtectionResult:
    """Gate a login POST against IP rate limiting first, then per-account lockout.

    Must be invoked before ``authenticate()`` so blocked requests never burn password
    hashing CPU or leak credential validity.
    """
    client_ip = get_client_ip(request)
    ip_result = _consume_ip_rate_limit(client_ip)
    if not ip_result.allowed:
        return ip_result

    return _check_account_lockout(username or "")


def record_failed_login(request, username: str | None) -> LoginProtectionResult:
    """Record a failed login attempt for the submitted account and lock it at threshold.

    Tracks both existing accounts (persisted on ``User`` + cached) and unknown usernames
    (cached) using identical thresholds and messages to prevent username enumeration.
    """
    threshold = _int_setting("LOGIN_LOCKOUT_THRESHOLD", 5)
    window = _int_setting("LOGIN_LOCKOUT_WINDOW_SECONDS", 900)
    duration = _int_setting("LOGIN_LOCKOUT_DURATION_SECONDS", 900)
    if threshold <= 0 or duration <= 0:
        return LoginProtectionResult(allowed=True)

    normalized = normalize_username(username)
    if not normalized:
        return LoginProtectionResult(allowed=True)

    client_ip = get_client_ip(request)
    now = timezone.now()
    user_digest = _hash_key(normalized)
    fail_key = f"{_ACCT_FAIL_PREFIX}{user_digest}"
    lock_key = f"{_ACCT_LOCK_PREFIX}{user_digest}"

    user_pk = (
        User.objects.filter(username__iexact=normalized)
        .values_list("pk", flat=True)
        .first()
    )

    if user_pk is not None:
        with transaction.atomic():
            user = (
                User.objects.select_for_update()
                .only("pk", "username", "failed_login_attempts", "last_failed_login_at", "locked_until")
                .get(pk=user_pk)
            )
            window_cutoff = now - timedelta(seconds=window)
            lock_expired = bool(user.locked_until and user.locked_until <= now)
            window_expired = bool(
                user.last_failed_login_at and user.last_failed_login_at < window_cutoff
            )

            if lock_expired or window_expired:
                attempts = 1
                locked_until = None
            else:
                attempts = (user.failed_login_attempts or 0) + 1
                locked_until = user.locked_until if (user.locked_until and user.locked_until > now) else None

            if attempts >= threshold and not locked_until:
                locked_until = now + timedelta(seconds=duration)

            # Use QuerySet.update() to avoid triggering post_save cache version bumps on floods.
            User.objects.filter(pk=user.pk).update(
                failed_login_attempts=attempts,
                last_failed_login_at=now,
                locked_until=locked_until,
            )

        if locked_until and locked_until > now:
            remaining = max(1, math.ceil((locked_until - now).total_seconds()))
            try:
                cache.set(lock_key, locked_until.timestamp(), timeout=remaining)
            except Exception:
                pass
            logger.warning(
                "Account locked due to repeated failed logins: user_id=%s ip=%s attempts=%s duration=%ss",
                user_pk,
                client_ip,
                attempts,
                remaining,
            )
            return LoginProtectionResult(
                allowed=False,
                reason="account_locked",
                retry_after=remaining,
                message=_account_lockout_message(remaining),
            )
        return LoginProtectionResult(allowed=True)

    # Unknown username: mirror the exact same lockout curve in cache to avoid enumeration.
    try:
        if cache.add(fail_key, 1, timeout=max(1, window)):
            attempts = 1
        else:
            try:
                attempts = cache.incr(fail_key)
            except ValueError:
                cache.set(fail_key, 1, timeout=max(1, window))
                attempts = 1

        if attempts >= threshold:
            locked_until_ts = now.timestamp() + duration
            cache.set(lock_key, locked_until_ts, timeout=duration)
            cache.delete(fail_key)
            logger.warning(
                "Login lockout triggered for unrecognized username: ip=%s attempts=%s duration=%ss",
                client_ip,
                attempts,
                duration,
            )
            return LoginProtectionResult(
                allowed=False,
                reason="account_locked",
                retry_after=duration,
                message=_account_lockout_message(duration),
            )
    except Exception as exc:
        logger.warning("Cache unavailable while tracking unknown-username failures: %s", exc)

    return LoginProtectionResult(allowed=True)


def record_successful_login(user: User, username: str | None = None) -> None:
    """Clear per-account failure and lockout state after a successful sign-in."""
    unlock_user_account(user, extra_username=username)


def unlock_user_account(user: User, *, extra_username: str | None = None) -> None:
    """Reset persisted and cached lockout counters for a user account."""
    if getattr(user, "pk", None):
        User.objects.filter(pk=user.pk).update(
            failed_login_attempts=0,
            last_failed_login_at=None,
            locked_until=None,
        )
        user.failed_login_attempts = 0
        user.last_failed_login_at = None
        user.locked_until = None

    usernames = {normalize_username(getattr(user, "username", ""))}
    if extra_username:
        usernames.add(normalize_username(extra_username))
    for name in usernames:
        if not name:
            continue
        digest = _hash_key(name)
        try:
            cache.delete(f"{_ACCT_FAIL_PREFIX}{digest}")
            cache.delete(f"{_ACCT_LOCK_PREFIX}{digest}")
        except Exception:
            pass
