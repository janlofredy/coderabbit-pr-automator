# Multi-arch Linux Dockerfile for CodeRabbit PR Auto-Reviewer
FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CI=1 \
    TZ=Asia/Manila \
    CODERABBIT_INSTALL_DIR=/usr/local/bin \
    CONFIG_DIR=/app/data/config \
    REVIEWS_DIR=/app/data/reviews \
    REPOS_DIR=/app/data/repos \
    PORT=8765 \
    PATH="/usr/local/bin:$PATH"

# Install system dependencies & CodeRabbit prerequisites
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    unzip \
    ca-certificates \
    libsecret-1-0 \
    procps \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install official CodeRabbit CLI to /usr/local/bin
RUN curl -fsSL https://cli.coderabbit.ai/install.sh -o /tmp/install.sh \
    && sh /tmp/install.sh \
    && rm -f /tmp/install.sh \
    && coderabbit --version

# Set up application workspace
WORKDIR /app

# Copy application files
COPY *.py dashboard.html pr_details.html entrypoint.sh .coderabbit.yaml .coderabbit.chill.yaml /app/
COPY assets /app/assets/


# Make entrypoint executable
RUN chmod +x /app/entrypoint.sh

# Create required volume directories
RUN mkdir -p /app/data/config /app/data/reviews /app/data/repos /app/repos

# Expose Web Dashboard Port
EXPOSE 8765

ENTRYPOINT ["/app/entrypoint.sh"]
