FROM debian:trixie-slim AS lapse
ARG TARGETARCH
ADD --checksum=sha256:142e706d9593d49dd24ac6caca0638ab825151f6490daef297e3a5cac87feb0d https://github.com/Schwponaco-org/lapse/releases/download/v2.6.0/lapse-linux-amd64.tar.gz /
ADD --checksum=sha256:019dab8129d73e3f064b8b44fd5865d44719ca64599a0d92c8f1c78f4e3a4b16 https://github.com/Schwponaco-org/lapse/releases/download/v2.6.0/lapse-linux-arm64.tar.gz /
RUN mkdir /opt/lapse && tar xzf /lapse-linux-$TARGETARCH.tar.gz -C /opt/lapse --strip-components=1 \
    && chmod 755 /opt/lapse/lapse && /opt/lapse/lapse --vad

FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends python3 mkvtoolnix ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
LABEL org.opencontainers.image.source="https://github.com/LuizFmdr/Splicarr" \
      org.opencontainers.image.licenses="GPL-3.0-only"
WORKDIR /app
COPY LICENSE ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENV WEB_BIND=0.0.0.0
EXPOSE 8790
COPY --from=lapse /opt/lapse /opt/lapse
RUN ln -s /opt/lapse/lapse /usr/local/bin/lapse
COPY splicarr/ splicarr/
COPY icon.svg splicarr/static/icon.svg
USER 1000:1000
HEALTHCHECK --start-period=2m --interval=1m --timeout=10s CMD ["python3","-m","splicarr","health"]
ENTRYPOINT ["python3","-m","splicarr"]
