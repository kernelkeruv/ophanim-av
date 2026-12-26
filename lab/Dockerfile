FROM rclone/rclone:1.76.1@sha256:62dae32d3bf7a5d665b6bdb184ae8a154f94a4ef3481de0172d9f25768166134 AS rclone
FROM python:3.13-slim-trixie AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 OPENBLAS_NUM_THREADS=1 \
    HOME=/work TMPDIR=/work RCLONE_CONFIG=/sources/rclone.conf
WORKDIR /opt/ophanim
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates ffmpeg libgomp1 \
    && rm -rf /var/lib/apt/lists/*
COPY lab/requirements.txt ./lab/
# A managed build network may supply its CA bundle just for this layer.
RUN --mount=type=secret,id=pip_ca \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi; \
    python -m pip install --no-cache-dir --only-binary=:all: -r lab/requirements.txt \
    && python -m pip check

COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone
RUN rclone help backend iclouddrive | grep -q -- --iclouddrive-service
COPY src/ ./src/
COPY lab/ ./lab/
# Use the same unprivileged UID as the owner of the mounted secret.
ARG LAB_UID=10001
RUN test "$LAB_UID" -gt 0 \
    && chmod -R a+rX /opt/ophanim \
    && install -d -m 700 -o "$LAB_UID" -g "$LAB_UID" /data /work /sources
USER ${LAB_UID}:${LAB_UID}
# The worker connects outbound only. Keep pairing credentials on a private volume.
FROM runtime AS worker
ENV XDG_CONFIG_HOME=/data
ENTRYPOINT ["python", "lab/device.py"]
CMD ["work"]

FROM runtime AS lab
CMD ["python", "lab/server.py", "--data", "/data", "--host", "0.0.0.0", "--port", "3000"]
