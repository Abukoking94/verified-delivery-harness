FROM --platform=linux/amd64 python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8787 \
    HARNESS_SANDBOX_MODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY harness /app/harness

# Create non-root user and writable default workdir
RUN useradd -m -u 10001 harness \
    && mkdir -p /app/runtime_data /app/conversations /app/deliveries /app/ledger \
    && chown -R harness:harness /app

USER harness

EXPOSE 8787

ENTRYPOINT ["python", "-m", "harness.cli", "serve"]
