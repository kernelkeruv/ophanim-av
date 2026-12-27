#!/usr/bin/env bash
set -Eeuo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SOURCE_DIR="${OPHANIM_AV_SOURCE:-/path/to/media}"
DERIVED_DIR="${OPHANIM_AV_DERIVED:-/path/to/ophanim-av-derived}"
APP_DIR="${OPHANIM_AV_APP_DIR:-$HOME/dev/ophanim-av}"
VENV_DIR="$APP_DIR/.venv"
CONFIG_DIR="$HOME/.config/ophanim-av"
STATE_DIR="$HOME/.local/state/ophanim-av"
BIN_DIR="$HOME/.local/bin"
SYSTEMD_DIR="$HOME/.config/systemd/user"
DESKTOP_DIR="$HOME/.local/share/applications"
RUN_NOW="${RUN_NOW:-0}"

if [[ $EUID -eq 0 ]]; then
    printf 'ERROR: Run this as your normal user; the script uses sudo only for Fedora packages.\n' >&2
    exit 1
fi

printf '[1/9] Installing Fedora system dependencies...\n'
sudo dnf install -y \
    python3.13 python3.13-devel python3-opencv opencv-img_hash python3-pillow \
    gcc gcc-c++ make git git-lfs jq sqlite util-linux \
    desktop-file-utils xorg-x11-server-Xwayland \
    libX11 libxcb libxkbcommon-x11 mesa-libGL \
    xcb-util-cursor xcb-util-image xcb-util-keysyms xcb-util-renderutil xcb-util-wm

FEDORA_VERSION="$(rpm -E %fedora)"
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v vlc >/dev/null 2>&1; then
    printf '[2/9] Enabling RPM Fusion for full FFmpeg and VLC packages...\n'
    sudo dnf install -y \
        "https://download1.rpmfusion.org/free/fedora/rpmfusion-free-release-${FEDORA_VERSION}.noarch.rpm" \
        "https://download1.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-${FEDORA_VERSION}.noarch.rpm"
    sudo dnf install -y --allowerasing ffmpeg vlc
else
    printf '[2/9] FFmpeg and VLC already installed; leaving them unchanged.\n'
fi

for required in ffmpeg ffprobe vlc python3.13; do
    command -v "$required" >/dev/null 2>&1 || { printf 'ERROR: Missing required command: %s\n' "$required" >&2; exit 1; }
done

printf '[3/9] Creating private application and evidence-derived directories...\n'
mkdir -p "$APP_DIR" "$CONFIG_DIR" "$STATE_DIR" "$BIN_DIR" "$SYSTEMD_DIR" "$DESKTOP_DIR"
mkdir -p "$DERIVED_DIR"/{items,cache,logs}
chmod 700 "$APP_DIR" "$CONFIG_DIR" "$STATE_DIR" "$DERIVED_DIR" "$DERIVED_DIR"/{items,cache,logs}
if [[ ! -d "$SOURCE_DIR" ]]; then
    printf 'WARNING: Source directory does not currently exist: %s\n' "$SOURCE_DIR" >&2
    printf 'The service will fail safely until the path is mounted or corrected in %s/config.env.\n' "$CONFIG_DIR" >&2
fi

printf '[4/9] Building isolated Python 3.13 environment...\n'
if [[ ! -x "$VENV_DIR/bin/python" ]]; then
    python3.13 -m venv "$VENV_DIR"
fi

if ! "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
    printf 'Bootstrapping pip inside the Python 3.13 virtual environment...\n'
    "$VENV_DIR/bin/python" -m ensurepip --upgrade
fi

"$VENV_DIR/bin/python" -m pip install --upgrade pip setuptools wheel

if command -v nvidia-smi >/dev/null 2>&1; then
    printf 'Installing CUDA-enabled PyTorch wheels...\n'
    "$VENV_DIR/bin/python" -m pip install --upgrade \
        torch torchvision torchaudio \
        --index-url https://download.pytorch.org/whl/cu128
else
    printf 'NVIDIA GPU not detected; installing CPU PyTorch wheels.\n'
    "$VENV_DIR/bin/python" -m pip install --upgrade torch torchvision torchaudio
fi

"$VENV_DIR/bin/python" -m pip install --upgrade \
    faster-whisper av \
    nvidia-cublas-cu12 nvidia-cudnn-cu12 \
    ultralytics \
    opencv-python-headless numpy 'pillow-heif>=1.0' \
    'scenedetect[opencv]' \
    transformers sentencepiece accelerate \
    python-vlc PySide6 psutil \
    pyannote.audio sherpa-onnx==2.0.4 onnxruntime \
    rich tqdm pyyaml

"$VENV_DIR/bin/python" -m pip freeze > "$APP_DIR/requirements.lock.txt"
"$VENV_DIR/bin/yolo" settings analytics=False >/dev/null 2>&1 || true

printf '[5/9] Writing the indexer and VLC review player...\n'
for module in apple_media_review apple_profile_review catalog_prune catalog_schema cloud_exports cloud_import cloud_media cloud_remote file_actions image_fingerprint index_control ophanim_av player review_bookmarks review_captions review_guide review_index review_lab review_languages review_library review_map review_speakers review_theme review_timeline review_video sound_events speaker_diarization speaker_matching speaker_review speech_languages studio_inspectors subtitle_files video_editor video_edits yolo_auto; do
    install -m 600 "$ROOT/src/$module.py" "$APP_DIR/$module.py"
done
install -d -m 700 "$APP_DIR/lab"
for module in analysis device store; do
    install -m 600 "$ROOT/lab/$module.py" "$APP_DIR/lab/$module.py"
done
if ! "$VENV_DIR/bin/python" "$APP_DIR/sound_events.py" --install-model; then
    printf 'Sound model unavailable. Retry with "%s/bin/python" "%s/sound_events.py" --install-model\n' "$VENV_DIR" "$APP_DIR" >&2
fi
if ! "$VENV_DIR/bin/python" "$APP_DIR/speaker_diarization.py" --install-models; then
    printf 'Speaker models unavailable. Retry with "%s/bin/python" "%s/speaker_diarization.py" --install-models\n' "$VENV_DIR" "$APP_DIR" >&2
fi

chmod 700 "$APP_DIR/ophanim_av.py" "$APP_DIR/player.py"
if ! "$VENV_DIR/bin/python" "$APP_DIR/speech_languages.py" --install-translation; then
    printf 'Subtitle translation model unavailable. Retry with "%s/bin/python" "%s/speech_languages.py" --install-translation\n' "$VENV_DIR" "$APP_DIR" >&2
fi

cat > "$CONFIG_DIR/config.env" <<EOF_CONFIG
OPHANIM_AV_SOURCE="$SOURCE_DIR"
OPHANIM_AV_DERIVED="$DERIVED_DIR"
OPHANIM_AV_ENABLE_ANALYSIS="${OPHANIM_AV_ENABLE_ANALYSIS:-$RUN_NOW}"
WHISPER_MODEL="large-v3"
WHISPER_LANGUAGE="auto"
YOLO_MODEL="yolo11s.pt"
YOLO_STRIDE="3"
ENABLE_DIARIZATION="0"
EOF_CONFIG
chmod 600 "$CONFIG_DIR/config.env"

cat > "$APP_DIR/runtime-env.sh" <<EOF_RUNTIME
#!/usr/bin/env bash
set -Eeuo pipefail
set -a
source "$CONFIG_DIR/config.env"
set +a
export PATH="$VENV_DIR/bin:\$PATH"
export PYTHONNOUSERSITE=1
export PYTHONUNBUFFERED=1
export HF_HUB_DISABLE_TELEMETRY=1
export DO_NOT_TRACK=1
export PYANNOTE_METRICS_ENABLED=0
export TOKENIZERS_PARALLELISM=false
export HF_HOME="\$OPHANIM_AV_DERIVED/cache/huggingface"
export TORCH_HOME="\$OPHANIM_AV_DERIVED/cache/torch"
export YOLO_CONFIG_DIR="\$OPHANIM_AV_DERIVED/cache/ultralytics"
mkdir -p "\$HF_HOME" "\$TORCH_HOME" "\$YOLO_CONFIG_DIR"
CUDA_PY_LIBS="\$("$VENV_DIR/bin/python" - <<'PY_CUDA_LIBS'
import site
from pathlib import Path
paths = []
for root in map(Path, site.getsitepackages()):
    for pattern in ("nvidia/*/lib", "nvidia/*/lib64"):
        paths.extend(str(path) for path in root.glob(pattern) if path.is_dir())
print(":".join(paths))
PY_CUDA_LIBS
)"
if [[ -n "\$CUDA_PY_LIBS" ]]; then
    export LD_LIBRARY_PATH="\$CUDA_PY_LIBS\${LD_LIBRARY_PATH:+:\$LD_LIBRARY_PATH}"
fi
EOF_RUNTIME
chmod 700 "$APP_DIR/runtime-env.sh"

printf '[6/9] Installing user commands...\n'
install -m 700 "$ROOT/scripts/launchers/ophanim-index" "$APP_DIR/ophanim-index"
printf '#!/usr/bin/env bash\nexport OPHANIM_AV_APP_DIR=%q\nexec "$OPHANIM_AV_APP_DIR/ophanim-index" "$@"\n' \
    "$APP_DIR" > "$BIN_DIR/ophanim-index"
for action in pause standby timeout resume; do
    install -m 700 "$ROOT/scripts/launchers/ophanim-control" "$BIN_DIR/ophanim-$action"
done

cat > "$BIN_DIR/ophanim-player" <<EOF_PLAYER
#!/usr/bin/env bash
set -Eeuo pipefail
case "\${1:-}" in
    --inspect-*|--help|-h) exec "$VENV_DIR/bin/python" "$APP_DIR/player.py" "\$@" ;;
esac
source "$CONFIG_DIR/config.env"
export OPHANIM_AV_DERIVED OPHANIM_AV_ENABLE_ANALYSIS
[[ -d "\$OPHANIM_AV_DERIVED" ]] || { echo 'Library directory unavailable' >&2; exit 2; }
export QT_QPA_PLATFORM="\${QT_QPA_PLATFORM:-xcb}"
exec "$VENV_DIR/bin/python" "$APP_DIR/player.py" "\$@"
EOF_PLAYER

cat > "$BIN_DIR/ophanim-device" <<EOF_DEVICE
#!/usr/bin/env bash
set -Eeuo pipefail
if [[ "\${1:-}" == work ]]; then
    source "$APP_DIR/runtime-env.sh"
else
    source "$CONFIG_DIR/config.env"
    export OPHANIM_AV_DERIVED
fi
exec "$VENV_DIR/bin/python" "$APP_DIR/lab/device.py" "\$@"
EOF_DEVICE
chmod 700 "$BIN_DIR/ophanim-device"

cat > "$BIN_DIR/ophanim-status" <<EOF_STATUS
#!/usr/bin/env bash
set -Eeuo pipefail
source "$APP_DIR/runtime-env.sh"
printf 'Service status:\n'
systemctl --user --no-pager status ophanim-av-index.service || true
printf '\nTimer status:\n'
systemctl --user --no-pager status ophanim-av-index.timer || true
printf '\nCatalog summary:\n'
if [[ -f "\$OPHANIM_AV_DERIVED/catalog.sqlite3" ]]; then
    sqlite3 -header -column "\$OPHANIM_AV_DERIVED/catalog.sqlite3" \
        "SELECT status, COUNT(*) AS files, ROUND(SUM(duration)/3600.0,2) AS hours FROM media GROUP BY status ORDER BY status;"
else
    printf 'No catalog exists yet.\n'
fi
printf '\nRecent journal:\n'
journalctl --user-unit=ophanim-av-index.service -n 30 --no-pager || true
EOF_STATUS

cat > "$BIN_DIR/ophanim-log" <<'EOF_LOG'
#!/usr/bin/env bash
exec journalctl --user-unit=ophanim-av-index.service -f -o cat
EOF_LOG

chmod 700 "$BIN_DIR/ophanim-index" "$BIN_DIR/ophanim-player" "$BIN_DIR/ophanim-status" "$BIN_DIR/ophanim-log"

printf '[7/9] Creating the recurring systemd user workflow...\n'
cat > "$SYSTEMD_DIR/ophanim-av-index.service" <<EOF_SERVICE
[Unit]
Description=Local OphanimAV transcription, motion, scene, object and sentiment indexer
ConditionPathIsDirectory=$SOURCE_DIR

[Service]
Type=oneshot
EnvironmentFile=$CONFIG_DIR/config.env
Environment=OPHANIM_AV_SCHEDULED=1
ExecStart=$BIN_DIR/ophanim-index
WorkingDirectory=$APP_DIR
UMask=0077
Nice=10
IOSchedulingClass=best-effort
IOSchedulingPriority=7
NoNewPrivileges=true
PrivateTmp=true
TimeoutStartSec=infinity

[Install]
WantedBy=default.target
EOF_SERVICE

cat > "$SYSTEMD_DIR/ophanim-av-index.timer" <<'EOF_TIMER'
[Unit]
Description=Re-index BODYCAM media every 30 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=30min
AccuracySec=2min
Persistent=true
Unit=ophanim-av-index.service

[Install]
WantedBy=timers.target
EOF_TIMER

systemctl --user daemon-reload
systemctl --user disable --now ophanim-av-index.timer
systemctl --user stop ophanim-av-index.service

printf '[8/9] Creating the KDE application launcher...\n'
for icon in "$ROOT"/assets/icons/hicolor/*/apps/ophanimav.png; do
    install -Dm 644 "$icon" "$HOME/.local/share/icons/${icon#"$ROOT/assets/icons/"}"
done
desktop-file-install --dir="$DESKTOP_DIR" --set-key=Exec --set-value="\"$BIN_DIR/ophanim-player\" %F" \
    "$ROOT/desktop/ophanim-av-player.desktop"
chmod 600 "$DESKTOP_DIR/ophanim-av-player.desktop"
update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true

printf '[9/9] Running compatibility checks...\n'
source "$APP_DIR/runtime-env.sh"
"$VENV_DIR/bin/python" - <<'PY_SMOKE'
import cv2
import torch
import vlc
from faster_whisper import WhisperModel
from scenedetect import AdaptiveDetector
from ultralytics import YOLO
from PySide6 import QtCore
print("Python imports: OK")
print("PyTorch:", torch.__version__)
print("CUDA available:", torch.cuda.is_available())
if torch.cuda.is_available():
    print("CUDA device:", torch.cuda.get_device_name(0))
print("OpenCV:", cv2.__version__)
print("Qt:", QtCore.qVersion())
print("libVLC:", vlc.libvlc_get_version().decode())
PY_SMOKE

if [[ "$RUN_NOW" == "1" && -d "$SOURCE_DIR" ]]; then
    systemctl --user start --no-block ophanim-av-index.service
    printf '\nIndexing was started in the background.\n'
else
    printf '\nIndexing was not started automatically.\n'
fi

cat <<EOF_DONE

Installed commands:
  ophanim-status       Show service, timer and catalog status
  ophanim-log          Follow indexing output
  ophanim-index        Run or resume indexing manually
  ophanim-pause        Pause active indexing and analysis until resumed
  ophanim-timeout 15m  Pause for 15 minutes
  ophanim-resume       Resume paused work
  ophanim-index --status  Show the current limit and job count
  ophanim-player [FILE...]  Open the library or play local files in order
  ophanim-device       Pair with a lab, transfer selected media or run assigned work

Source:
  $SOURCE_DIR

Derived results; originals are not modified:
  $DERIVED_DIR

Use Transcript → Confirm speakers for local speaker grouping.
Optional background pyannote indexing uses Hugging Face Hub authentication.

Review progress now with:
  ophanim-log
EOF_DONE

# OPHANIMAV_HF_MODEL_MANAGER_INSTALL
if [[ -f "$ROOT/scripts/launchers/ophanim-models" ]]; then
    install -Dm0755 \
        "$ROOT/scripts/launchers/ophanim-models" \
        "$HOME/.local/bin/ophanim-models"
fi
