# oss-pipeline service image: download/merge/sync pipeline daemon.
# ENTRYPOINT = in-image supervisord (PID 1 semantics; host/platform
# supervisor untouched). Build: scripts/build_image.sh
# (The repo-root Dockerfile is the web-app image — unrelated.)
FROM python:3.13-slim

# Volcengine intranet mirrors (public pypi/debian are unreliable here):
# apt → mirrors.ivolces.com/debian, pip → mirrors.ivolces.com/pypi.
RUN sed -i 's|deb.debian.org|mirrors.ivolces.com|g' /etc/apt/sources.list.d/debian.sources \
 && apt-get update \
 && apt-get install -y --no-install-recommends rsync \
 && rm -rf /var/lib/apt/lists/*
RUN pip config set global.index-url https://mirrors.ivolces.com/pypi/simple/ \
 && pip config set global.trusted-host mirrors.ivolces.com

WORKDIR /app

# Install both packages (--no-deps: streamlit/duckdb are web-app deps we
# do not ship) — generates the oss-loader / claw-filter console scripts.
COPY pyproject.toml /app/
COPY oss_loader/ /app/oss_loader/
COPY claw_data_filter/ /app/claw_data_filter/

RUN pip install tos click pydantic httpx supervisor \
 && pip install --no-deps /app

COPY deploy/supervisord.conf /etc/oss/supervisord.conf

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1

# Container health = daemon heartbeat freshness (<2min; the daemon writes
# work/daemon.heartbeat every tick). start-period covers supervisord
# spawn + the first tick.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -c "import os,sys,time; p='/app/work/daemon.heartbeat'; \
sys.exit(0 if os.path.exists(p) and time.time()-os.path.getmtime(p)<120 else 1)"

ENTRYPOINT ["supervisord", "-n", "-c", "/etc/oss/supervisord.conf"]
