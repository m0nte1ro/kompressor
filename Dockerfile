# Compile a separate, CPU-only analysis binary. Encoding still uses Debian FFmpeg.
# Pin both upstream source commits; no host executables or floating release tags.
FROM python:3.12-slim-trixie AS vmaf-builder
RUN set -eux; apt-get update; \
    apt-get install -y --no-install-recommends build-essential git ca-certificates meson ninja-build pkg-config nasm xxd libdav1d-dev; \
    rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN set -eux; \
    git clone --depth 1 --branch v3.0.0 https://github.com/Netflix/vmaf.git vmaf; \
    test "$(git -C vmaf rev-parse HEAD)" = 17a67b238ce0539bdeafdc95961abac64fa16ea8; \
    meson setup vmaf-build vmaf/libvmaf --buildtype release --prefix /opt/kompressor-vmaf --libdir lib \
      --default-library shared -Denable_tests=false -Denable_docs=false -Dbuilt_in_models=true; \
    ninja -C vmaf-build -j 4; ninja -C vmaf-build install; \
    mkdir -p /opt/kompressor-vmaf/share/models /opt/kompressor-vmaf/share/licenses; \
    cp vmaf/model/vmaf_v0.6.1.json vmaf/model/vmaf_4k_v0.6.1.json /opt/kompressor-vmaf/share/models/; \
    cp vmaf/LICENSE /opt/kompressor-vmaf/share/licenses/vmaf-LICENSE
RUN set -eux; \
    git clone --depth 1 --branch n7.1.5 https://github.com/FFmpeg/FFmpeg.git ffmpeg; \
    test "$(git -C ffmpeg rev-parse HEAD)" = 3a0867c2bfda4a4d4309ca1a8cbdc6175e67f587; \
    cd ffmpeg; \
    PKG_CONFIG_PATH=/opt/kompressor-vmaf/lib/pkgconfig ./configure \
      --prefix=/opt/kompressor-vmaf --disable-autodetect --enable-libvmaf --enable-libdav1d \
      --extra-ldflags=-Wl,-rpath,/opt/kompressor-vmaf/lib \
      --disable-doc --disable-debug --disable-ffplay --disable-ffprobe --disable-network \
      --disable-encoders --enable-encoder=wrapped_avframe,pcm_s16le \
      --disable-muxers --enable-muxer=null \
      --disable-protocols --enable-protocol=file,pipe --disable-devices; \
    make -j 4 ffmpeg; \
    install -m 755 ffmpeg /opt/kompressor-vmaf/bin/ffmpeg; \
    cp COPYING.LGPLv2.1 /opt/kompressor-vmaf/share/licenses/ffmpeg-LGPL; \
    /opt/kompressor-vmaf/bin/ffmpeg -hide_banner -filters | grep -w libvmaf

# One local image, four independently managed services. Intel driver is amd64/i386 only.
FROM python:3.12-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp \
    KOMPRESSOR_VMAF_FFMPEG_BINARY=/opt/kompressor-vmaf/bin/ffmpeg

RUN set -eux; \
    sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources; \
    apt-get update; \
    apt-get install -y --no-install-recommends ffmpeg mkvtoolnix sqlite3 tzdata vainfo ca-certificates; \
    case "$(dpkg --print-architecture)" in \
      amd64|i386) apt-get install -y --no-install-recommends intel-media-va-driver-non-free ;; \
    esac; \
    rm -rf /var/lib/apt/lists/*; \
    ffmpeg -version; ffprobe -version; mkvmerge --version

# Copy only the analysis executable, shared runtime and model/license files;
# compiler, source trees and static build artifacts never enter the final image.
COPY --from=vmaf-builder /opt/kompressor-vmaf/bin/ffmpeg /opt/kompressor-vmaf/bin/ffmpeg
COPY --from=vmaf-builder /opt/kompressor-vmaf/lib/libvmaf.so.3* /opt/kompressor-vmaf/lib/
COPY --from=vmaf-builder /opt/kompressor-vmaf/share/ /opt/kompressor-vmaf/share/

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY app ./app
COPY fixtures ./fixtures
RUN python -m pip install . && mkdir -p /data

# Compose overrides this with the existing media user's numeric UID:GID.
USER 1000:1000
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
