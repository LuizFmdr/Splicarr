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
COPY splicarr/ splicarr/
COPY icon.svg splicarr/static/icon.svg
USER 1000:1000
HEALTHCHECK --start-period=2m --interval=1m --timeout=10s CMD ["python3","-m","splicarr","health"]
ENTRYPOINT ["python3","-m","splicarr"]
