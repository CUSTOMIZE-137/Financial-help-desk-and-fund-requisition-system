FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DJANGO_SETTINGS_MODULE=financial_helpdesk.settings \
    PORT=8000

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/*

# Create the non-root runtime user and writable directories before copying app code
# so layer caching stays lean and mounted media volumes inherit the right ownership.
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /app/staticfiles /app/media \
    && chown -R appuser:appuser /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser . /app/

USER appuser

# Build hashed static assets and staticfiles.json for ManifestStaticFilesStorage + WhiteNoise.
# Both hashed (DJANGO_DEBUG=False) and unhashed (DJANGO_DEBUG=True) static files are generated.
RUN DJANGO_DEBUG=False \
    DJANGO_SECRET_KEY=build-time-collectstatic-placeholder \
    DATABASE_URL=sqlite:///:memory: \
    STORAGE_BACKEND=local \
    python manage.py collectstatic --noinput --clear

EXPOSE 8000

# Derive a valid Host header from DJANGO_ALLOWED_HOSTS and pass X-Forwarded-Proto so the
# liveness probe passes locally and behind an HTTPS reverse proxy (e.g. Caddy on AWS EC2).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD sh -c 'HOST=$(printf "%s" "${DJANGO_ALLOWED_HOSTS:-127.0.0.1}" | cut -d, -f1 | tr -d " " | sed "s/^\.//"); [ -z "$HOST" ] || [ "$HOST" = "*" ] && HOST=127.0.0.1; curl -fsS -H "Host: $HOST" -H "X-Forwarded-Proto: https" "http://127.0.0.1:${PORT:-8000}/healthz/" > /dev/null || exit 1'

# Use exec so Gunicorn runs as PID 1 and handles SIGTERM gracefully.
# Concurrency and trusted proxy IPs are tunable via env vars for local or shared EC2/Caddy hosts.
CMD ["sh", "-c", "exec gunicorn financial_helpdesk.wsgi:application --bind \"0.0.0.0:${PORT:-8000}\" --workers \"${GUNICORN_WORKERS:-3}\" --threads \"${GUNICORN_THREADS:-2}\" --timeout \"${GUNICORN_TIMEOUT:-60}\" --forwarded-allow-ips=\"${GUNICORN_FORWARDED_ALLOW_IPS:-*}\" --access-logfile - --error-logfile -"]
