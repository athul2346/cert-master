# Django 6.x requires Python >= 3.12.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

COPY backend/ .

# Run migrations, create the cache table and collect static files when the
# container starts (never at image-build time, because env vars are absent).
# The entrypoint then execs the CMD below.

# Never run the web process as root. Use UID/GID 1000 so bind-mounted host
# directories can be owned by the same UID on the server.
RUN adduser --disabled-password --gecos "" --uid 1000 appuser \
    && mkdir -p /app/staticfiles /app/media \
    && chown -R 1000:1000 /app
USER appuser

EXPOSE 8000

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]

# Render/Compose can tune workers with WEB_CONCURRENCY.
CMD ["sh", "-c", "exec gunicorn backend.wsgi:application --bind 0.0.0.0:8000 --workers ${WEB_CONCURRENCY:-2} --timeout 120 --access-logfile - --error-logfile -"]
