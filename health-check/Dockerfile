FROM mcr.microsoft.com/playwright/python:v1.52.0-noble

# Install tini (reaper for Playwright/Chromium) only; no git/curl needed in isolated E2E runtime
RUN apt-get update && apt-get install -y --no-install-recommends \
    tini \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HEALTH_CHECK_MODE=e2e

WORKDIR /app

# Install pinned Python dependencies (pin playwright to match base image browser bundle)
RUN pip install --no-cache-dir \
    playwright==1.52.0 \
    pyyaml==6.0.2 \
    httpx==0.28.1

# Copy health-check runner and E2E scripts owned by non-root pwuser (UID 1000 in Playwright image)
COPY --chown=pwuser:pwuser health-check/main.py /app/main.py
COPY --chown=pwuser:pwuser health-check/suppliers.py /app/suppliers.py
COPY --chown=pwuser:pwuser health-check/litellm.py /app/litellm.py
COPY --chown=pwuser:pwuser health-check/zuplo.py /app/zuplo.py
COPY --chown=pwuser:pwuser health-check/platform_e2e.py /app/platform_e2e.py

USER pwuser

EXPOSE 8000

# Use tini as init/subreaper (-s) so orphaned Playwright/Chromium child processes are reaped
# both when running standalone as PID 1 and under Kubernetes shareProcessNamespace: true
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["python", "-u", "main.py"]
