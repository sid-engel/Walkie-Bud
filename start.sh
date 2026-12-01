#!/usr/bin/env bash
# Start Walkie-Bud: point audio at the headphone jack, run Direwolf, run the web map.
# Usage: ./start.sh [frequency label]   e.g. ./start.sh "145.825 MHz (ISS)"
# Ctrl-C stops whatever this script started.
set -uo pipefail
cd "$(dirname "$0")"

FREQ="${1:-144.390 MHz}"
# Override these for your sound card: `pactl list short sources` / `pactl list short sinks` show the names.
SOURCE="${SOURCE:-alsa_input.pci-0000_00_1f.3.analog-stereo}"
MIC_PORT="${MIC_PORT:-analog-input-headset-mic}"
MIC_VOLUME=24%   # matched to the radio's volume knob (turned up): RMS ~3,700, no clipping. Aim for Direwolf "audio level" ~50
PORT=8073

# Use the combo jack as the capture input and make it the system default source,
# so Direwolf (ADEVICE default -> PipeWire) records from the radio, not the internal mic.
pactl set-source-port "$SOURCE" "$MIC_PORT" || echo "warning: could not select $MIC_PORT"
pactl set-default-source "$SOURCE" || echo "warning: could not set default source"
pactl set-source-mute "$SOURCE" 0
pactl set-source-volume "$SOURCE" "$MIC_VOLUME"

# Monitor the radio through the laptop speaker (the jack is taken by the radio cable). aprs_map.py --speaker plays it
# through its software squelch (squelch.py), so drop any plain loopback an older version of this script loaded.
SINK="${SINK:-alsa_output.pci-0000_00_1f.3.analog-stereo}"
pactl set-sink-port "$SINK" analog-output-speaker || echo "warning: could not select speaker port"
pactl list short modules | awk -v s="source=$SOURCE" '/module-loopback/ && index($0, s) {print $1}' \
    | xargs -r -n1 pactl unload-module

if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
.venv/bin/python -c "import aprslib, yaml, numpy" 2>/dev/null || .venv/bin/pip install -q -r requirements.txt

DW=
if pgrep -x direwolf >/dev/null; then
    echo "Direwolf already running."
else
    mkdir -p logs
    PIPEWIRE_NODE="$SOURCE" PULSE_SOURCE="$SOURCE" direwolf -c direwolf.conf -t 0 -a 5 > >(tee -a logs/direwolf.log) 2>&1 &
    DW=$!
    trap 'kill $DW 2>/dev/null' EXIT
    sleep 2
fi

if ss -tln | grep -qE "(127.0.0.1|0.0.0.0):$PORT "; then
    echo "Map already running: http://localhost:$PORT/"
    [ -n "$DW" ] && wait "$DW"
    exit 0
fi

.venv/bin/python -u aprs_map.py --bind 0.0.0.0 --port "$PORT" --freq "$FREQ" --source "$SOURCE" --speaker
