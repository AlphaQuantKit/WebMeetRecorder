FROM ubuntu:22.04

ENV DEBIAN_FRONTEND=noninteractive

RUN printf 'Acquire::Retries "20";\nAcquire::http::Timeout "300";\nAcquire::https::Timeout "300";\n' > /etc/apt/apt.conf.d/80-network-retries
ENV DISPLAY=:99
ENV RECORDINGS_DIR=/recordings
ENV PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    # Virtual display
    xvfb \
    x11-xserver-utils \
    # Virtual audio
    pulseaudio \
    pulseaudio-utils \
    # Recording
    ffmpeg \
    # Python
    python3 \
    python3-pip \
    # Playwright system deps
    libatomic1 \
    libnss3 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libdrm2 \
    libxkbcommon0 \
    libgbm1 \
    libxcomposite1 \
    libxdamage1 \
    libxfixes3 \
    libxrandr2 \
    libasound2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libcairo2 \
    libatspi2.0-0 \
    libcups2 \
    libdbus-1-3 \
    libexpat1 \
    libfontconfig1 \
    libglib2.0-0 \
    libnspr4 \
    # Misc
    curl \
    openssl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY app/requirements.txt .
RUN pip3 install --no-cache-dir --timeout 600 --retries 20 -i https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple -r requirements.txt
RUN playwright install chromium
RUN playwright install-deps chromium

COPY VERSION ./VERSION
COPY app/cookie_keepalive.py app/media_store.py app/recorder.py app/server.py app/scheduler.py app/tls_server.py app/zoom_auth.py app/entrypoint.sh ./
COPY app/static ./static
RUN chmod +x entrypoint.sh

VOLUME ["/recordings", "/auth", "/certs", "/data"]

ENTRYPOINT ["./entrypoint.sh"]
