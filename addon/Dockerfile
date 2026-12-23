ARG BUILD_FROM=ghcr.io/home-assistant/base:latest
FROM ${BUILD_FROM}

# 標準ライブラリのみで動くので pip 依存はない
RUN if command -v apk >/dev/null 2>&1; then \
        apk add --no-cache python3; \
    else \
        apt-get update \
        && apt-get install -y --no-install-recommends python3 \
        && rm -rf /var/lib/apt/lists/*; \
    fi

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY app /srv/app
COPY run.sh /run.sh
RUN chmod a+x /run.sh
CMD ["/run.sh"]
