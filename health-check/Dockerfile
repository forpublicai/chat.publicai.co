FROM mcr.microsoft.com/playwright/python:v1.52.0-noble

# Install curl, jq, git (required for dynamic repo updates), and tini (reaper for Playwright/Chromium)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    jq \
    git \
    tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies (pin playwright to match base image browser bundle)
RUN pip install --no-cache-dir \
    playwright==1.52.0 \
    pyyaml \
    httpx

# Copy health-check runner and layer check scripts
COPY health-check/main.py /app/main.py
COPY health-check/suppliers.py /app/suppliers.py
COPY health-check/litellm.py /app/litellm.py
COPY health-check/zuplo.py /app/zuplo.py
COPY health-check/platform_e2e.py /app/platform_e2e.py

EXPOSE 8000

# Use tini as init/subreaper (-s) so orphaned Playwright/Chromium child processes are reaped
# both when running standalone as PID 1 and under Kubernetes shareProcessNamespace: true
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["python", "-u", "main.py"]
