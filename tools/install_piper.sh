#!/usr/bin/env bash
# Install Piper, a natural-sounding offline TTS voice, for TTS originates.
# Without it the controller uses espeak. Needs ~150 MB disk and ~350 MB RAM while speaking.
#
#   bash tools/install_piper.sh
#   sudo systemctl restart tft911-eas-web
set -euo pipefail
cd "$(dirname "$0")/.."
VOICE="${1:-en_US-lessac-medium}"            # other voices: https://rhasspy.github.io/piper-samples/
LANG_REGION="${VOICE%%-*}"                   # en_US
REST="${VOICE#*-}"                            # lessac-medium
NAME="${REST%-*}"; QUALITY="${REST##*-}"
BASE="https://huggingface.co/rhasspy/piper-voices/resolve/main/${LANG_REGION%%_*}/${LANG_REGION}/${NAME}/${QUALITY}"

venv/bin/pip install -q piper-tts
mkdir -p voices
for f in "$VOICE.onnx" "$VOICE.onnx.json"; do
    [ -s "voices/$f" ] || curl -fsSL -o "voices/$f" "$BASE/$f"
done
echo "Testing..."
echo "Piper is installed." | venv/bin/python -m piper -m "voices/$VOICE.onnx" -f /tmp/piper_test.wav
rm -f /tmp/piper_test.wav
echo "Piper voice $VOICE ready. Restart the dashboard:  sudo systemctl restart tft911-eas-web"
