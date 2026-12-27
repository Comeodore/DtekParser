#!/usr/bin/env bash
# Pass Incapsula's hCaptcha by hand in a visible Chromium (the service's image, IP and user agent) on a VNC
# display on the server's localhost; once the schedule loads, the cookies go to data/state-<source>.json.
#
#   on the server:  cd /opt/dtek-service && tools/solve_captcha.sh krem
#   elsewhere:      ssh -N -L 5901:127.0.0.1:5900 <the server>, then VNC to localhost:5901 (password: dtek)
set -euo pipefail
cd "$(dirname "$0")/.."
SOURCE="${1:?usage: tools/solve_captcha.sh kem|krem}"

docker run --rm --name dtek-captcha --network host \
  -e VNC_PASSWORD="${VNC_PASSWORD:-dtek}" \
  -v "$PWD/tools:/tools:ro" -v "$PWD/data:/app/data" \
  dtek-service:latest bash -c '
    set -e
    apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends xvfb x11vnc >/dev/null
    Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
    sleep 1
    x11vnc -display :99 -localhost -rfbport 5900 -forever -shared -passwd "$VNC_PASSWORD" \
      -rfbversion 3.8 -noxdamage -quiet -bg -o /tmp/x11vnc.log
    DISPLAY=:99 PYTHONPATH=/app python /tools/solve_captcha.py "$0"' "$SOURCE"
