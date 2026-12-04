# One local image, four independently managed services. Intel driver is amd64/i386 only.
FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp

RUN set -eux; \
    sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg mkvtoolnix sqlite3 tzdata vainfo ca-certificates; \
    case "$(dpkg --print-architecture)" in \
      amd64|i386) apt-get install -y --no-install-recommends intel-media-va-driver-non-free ;; \
    esac; \
    rm -rf /var/lib/apt/lists/*; \
    ffmpeg -version; ffprobe -version; mkvmerge --version

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY app ./app
COPY fixtures ./fixtures
RUN python -m pip install . && mkdir -p /data

# Compose overrides this with the existing media user's numeric UID:GID.
USER 1000:1000
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
