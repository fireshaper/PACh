FROM python:3.13-slim

# No dependencies beyond the standard library, so there is nothing to install.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pach ./pach
# Card files are not part of the image: compose.yaml mounts a folder of them here.
RUN mkdir cards

EXPOSE 8000
# Healthy if the server answers at all: with a password set it answers 401, which is still an answer.
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request, urllib.error, sys; exec('try:\n    urllib.request.urlopen(\"http://127.0.0.1:8000/v1/models\", timeout=4)\nexcept urllib.error.HTTPError as e:\n    sys.exit(0 if e.code == 401 else 1)')"

# The record lives in /data (mount a volume there). Everything after these flags comes from
# `command:` in compose.yaml.
ENTRYPOINT ["python", "-m", "pach.serve", "--host", "0.0.0.0", "--dir", "/data/live"]
# With no --card it starts with nobody; characters are added on the dashboard from the cards folder.
CMD []
