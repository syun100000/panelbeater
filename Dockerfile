FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PANELBEATER_CONFIG=/config/config \
    PANELBEATER_OUTPUT_DIR=/scans \
    PANELBEATER_STAGING_DIR=/scans/.staging

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libusb-1.0-0 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 panelbeater \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin panelbeater

COPY pyproject.toml README.md ./
COPY panelbeater ./panelbeater
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN pip install --no-cache-dir '.[full]' \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /config /scans \
    && chown -R panelbeater:panelbeater /config /scans

USER panelbeater:panelbeater
EXPOSE 8765
VOLUME ["/config", "/scans"]

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["serve", "--web-ui"]
