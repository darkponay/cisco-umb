FROM python:3.14-slim

WORKDIR /app
COPY src/ciscoumb ./ciscoumb

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4)"]

USER 1000
CMD ["python", "-m", "ciscoumb.bridge"]
