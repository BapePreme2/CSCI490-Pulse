# The Pulse ingest API as a container image (OPS-07). Build from the repo root:
#   docker build -t pulse-ingest ingest
# It serves the API on port 8000. The same image applies the database
# migrations:
#   docker run --rm -e PULSE_DATABASE_URL=... pulse-ingest python -m pulse_ingest.migrate
# Configuration is environment variables only (see docs/setup.md); nothing
# secret is baked in.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /opt/pulse-ingest
COPY pyproject.toml ./
COPY pulse_ingest ./pulse_ingest
COPY migrations ./migrations
# Editable, so the code runs from /opt/pulse-ingest, where pulse_ingest.migrate
# finds migrations/ next to the package, as in a checkout.
RUN pip install --no-cache-dir -e . \
    && useradd --system --no-create-home --shell /usr/sbin/nologin pulse

USER pulse
EXPOSE 8000

# uvicorn trusts X-Forwarded-For/-Proto from these addresses, so that the
# sign-in rate limit sees each client's own address and the session cookie
# is marked Secure behind an HTTPS proxy. "*" is right only while the API is
# reachable solely through the proxy, as in the Compose stack, which doesn't
# publish port 8000; narrow it (or unset it) otherwise.
ENV FORWARDED_ALLOW_IPS="*"

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"]

# One process: the rule evaluator runs inside it, and two would each
# evaluate (and notify) every rule. No access log: every agent posts every
# few seconds; the proxy in front keeps one.
CMD ["uvicorn", "pulse_ingest.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--no-access-log"]
