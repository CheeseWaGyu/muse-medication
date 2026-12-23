ARG BUILD_FROM=ghcr.io/home-assistant/base:latest
FROM ${BUILD_FROM}

# pip依存はない。写真からのQR解析用に zbarimg だけ入れる
# （古いAndroid等、ブラウザ側でQRを読めない環境向けのサーバー側デコード）
RUN if command -v apk >/dev/null 2>&1; then \
        apk add --no-cache python3 zbar; \
    else \
        apt-get update \
        && apt-get install -y --no-install-recommends python3 zbar-tools \
        && rm -rf /var/lib/apt/lists/*; \
    fi

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv
COPY app /srv/app
COPY run.sh /run.sh
RUN chmod a+x /run.sh
CMD ["/run.sh"]
