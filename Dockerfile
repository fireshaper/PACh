FROM python:3.13-slim

# No dependencies beyond the standard library, so there is nothing to install.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pach ./pach
COPY cards ./cards

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/models', timeout=4)"

# The record lives in /data (mount a volume there). Everything after these flags comes from
# `command:` in compose.yaml.
ENTRYPOINT ["python", "-m", "pach.serve", "--host", "0.0.0.0", "--dir", "/data/live"]
CMD ["--card", "cards/wren.json"]
