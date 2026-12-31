FROM python:3.12-slim

# Set environment variables
ENV PYTHONUNBUFFERED=1 \
    PORT=8000 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

# Install pinned dependencies
COPY requirements.txt* model-list/requirements.txt* /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

# Create unprivileged runtime user
RUN groupadd --system --gid 10001 appgroup && \
    useradd --system --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin appuser

# Copy application script
COPY --chown=appuser:appgroup main.py* model-list/main.py* /app/

USER 10001:10001

# Expose HTTP API port
EXPOSE 8000

# Run the model-list service
CMD ["python", "-u", "main.py"]
