FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/root/.local/bin:$PATH

# System deps
RUN apt-get update && apt-get install -y \
    curl ca-certificates gnupg unzip \
    python3 python3-pip python3-venv python3-dev build-essential \
    cron \
	redis-tools \
    && rm -rf /var/lib/apt/lists/*

# Install AWS CLI v2
RUN curl -sSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "/tmp/awscliv2.zip" \
 && unzip -q /tmp/awscliv2.zip -d /tmp \
 && /tmp/aws/install \
 && rm -rf /tmp/aws /tmp/awscliv2.zip  # configure at runtime via envs [web:35][web:34]

# Install MinIO Client (mc)
RUN curl -sSL https://dl.min.io/client/mc/release/linux-amd64/mc -o /usr/local/bin/mc \
 && chmod +x /usr/local/bin/mc

WORKDIR /app1

# Python deps
COPY ./requirements.txt /app1/requirements.txt
RUN pip3 install --no-cache-dir -r /app1/requirements.txt

# Add the alias and entrypoint scripts
COPY add_minio_s3_aliases.sh /usr/local/bin/add_minio_s3_aliases.sh
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/add_minio_s3_aliases.sh /usr/local/bin/entrypoint.sh

# App code
COPY . /app1

# Ensure cron job script is executable
RUN chmod +x /app1/cronjob.sh

# Configure cron job to run the tiering worker daily at 00:00 (midnight)
# Using /etc/cron.d with explicit user field (root). cronjob.sh sources the
# environment file written by the entrypoint and runs `python3 -m app.tiering`.
RUN echo "SHELL=/bin/bash" > /etc/cron.d/minio_sync \
 && echo "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin" >> /etc/cron.d/minio_sync \
 && echo "0 0 * * * root /app1/cronjob.sh >> /var/log/cron.log 2>&1" >> /etc/cron.d/minio_sync \
 && chmod 0644 /etc/cron.d/minio_sync \
 && touch /var/log/cron.log

# Optional non-root
# RUN useradd -m appuser && chown -R appuser:appuser /app
# USER appuser

EXPOSE 8000

# Entrypoint: persist cron env, start cron, set mc aliases, then start FastAPI
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
