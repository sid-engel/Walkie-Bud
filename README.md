# Walkie-Bud 📻

**Turn a cheap walkie-talkie and a laptop into a live radio monitoring station.**

Walkie-Bud runs on a Linux computer next to a handheld radio such as a Baofeng. Plug the radio's speaker output
into the computer's headphone/mic jack, and Walkie-Bud listens to everything the radio hears. It decodes digital
signals, transcribes voice to text, and shows all of it on a live web map you can open on the laptop or on your
phone.

It is **receive-only**. Nothing is ever transmitted, so no amateur radio license is needed to use it.

```
 Baofeng ──audio cable──▶ laptop jack ──▶ PipeWire ─┬─▶ Direwolf ch 0 (AX.25: APRS, ISS, packet) ──┐
                                                    ├─▶ Direwolf ch 1 (EAS / NOAA alert headers) ─┤ KISS :8001
                                                    ├─▶ eot.py   (railroad end-of-train) ──────────┤
                                                    ├─▶ morse.py (repeater Morse IDs) ─────────────┤
                                                    ├─▶ tones.py (DTMF, CTCSS / DCS) ──────────────┼─▶ aprs_map.py ─▶ web UI :8073
                                                    ├─▶ sstv.py  (SSTV pictures, e.g. the ISS) ────┤
                                                    ├─▶ voice.py ─▶ Whisper (speech to text) ──────┤
                                                    └─▶ squelch.py ─▶ laptop speaker / phone ──────┘
```

---

## What it does

### 🗺 Live map and feed
- **APRS** (144.390 MHz in North America): station positions, movement trails, weather stations, messages and
  objects, plotted live on a Leaflet map.
- **ISS digipeater** (145.825 MHz): APRS packets relayed through the International Space Station during passes.
- **Packet radio / BBS / Winlink** frames.
- **NOAA Weather Radio EAS alerts**: SAME headers decoded to the event, affected counties and expiry time. Alerts
  that cover your county get a 📍 **Your county** tag, and real ones (not tests) show as a card on the map until they
  expire. The county is the one 🏠 Home sits in, from Census county outlines (downloaded once, ~3 MB); ⚙ → County
  picks another.
- **Railroad end-of-train (EOT) telemetry** (457.9375 MHz): brake-pipe pressure, motion and battery status from
  the box on the last car of passing trains. Frames are BCH-checked, so static never produces fake trains.
- **Repeater Morse IDs**: the callsign a repeater sends in CW every few minutes, with speed and tone.
- **Touch-tone (DTMF) digits**: repeater control and autopatch codes, logged as one sequence (e.g. `*73#`).
  Strict checks keep voice from passing as digits.
- **CTCSS (PL) tones and DCS codes**: the sub-audible tone a station sends under its voice, logged once per
  frequency and tone every 30 minutes and shown on each voice transmission it was heard under ("PL 100.0 Hz").
  DCS is shown as a pair such as `023N / 047I`, because the radio's audio polarity can't be known. Many radios
  filter these tones out of the speaker audio; if yours does, nothing is shown.
- **SSTV pictures**, such as the ones the ISS sends on 145.800 MHz during ARISS events (PD120/PD180), plus Robot 36,
  Martin and Scottie modes. Each picture appears in the feed; the map card shows progress while one is coming in.
- **Feed** of everything decoded, sortable by time, frequency, type or name and filterable to one frequency.
  Side tabs for **Stations**, **Messages**, **Weather**, a **Nets** schedule and the **Reception** scorecard.
  **Days** (in the ⚙ menu) limits the view to recent history. The map opens with recent packets and loads the rest
  of the retained history in the background. Leave **Days** blank to see all retained packets.

### 💬 Voice to text
- Every voice transmission on any channel (ham repeaters, airband, railroad, weather radio) is cut out as one
  clip and transcribed locally with **Whisper**. Nothing is sent to the cloud.
- The **Voice log** page (`/voice`) reads like a chat log: searchable, with playback of each clip.
- Live entries update while someone is still talking.
- A fast first pass (`small.en`, falling back to `base.en` when busy) is followed by a background re-transcription
  with **large-v3-turbo** at the lowest CPU priority, which is much better on weak AM airband audio.
- Channel-aware vocabulary hints (aviation, ham, railroad, weather) help Whisper with jargon.
- Spelled-out callsigns ("kilo zero alpha bravo charlie") become `K0ABC`, and US callsigns are looked up in the
  public FCC database (via callook.info) to show the operator's name and town.
- Weather radio and ATIS loop the same recording; sentences already heard on that frequency in the last 2 hours
  are dropped, so only new or changed information gets logged.
- AM airband gets its own transmission detector, since the Baofeng's AGC makes voices *quieter* than the hiss.

### 🔊 Listening
- **Software squelch**: plays the radio on the laptop speaker and mutes the hiss between transmissions. Keep the
  radio's own squelch open (on AM it chops weak voices into fragments) and set the level with a slider; a meter
  shows how far the hiss has dropped and where the squelch opens.
- **Hiss** slider: spectral noise reduction that learns the static between transmissions and softens it.
- **Boost**: up to +30 dB with soft limiting, for quiet FM stations.
- **Input**: sets the laptop's capture volume from the web page and warns when the input clips.
- **🎛 Effects** toggles squelch and hiss reduction together without losing slider settings.
- **🎧 Listen**: streams the processed audio to any browser on your network, including iPhone Safari/Chrome,
  so you can listen from another room while the laptop stays muted.

### ✈ Flight overlay
- Live aircraft within 60 nm of your home position, from the free community ADS-B feeds
  [adsb.fi](https://adsb.fi) (with [adsb.lol](https://adsb.lol) as fallback). Fetched over the internet, not
  received by the radio.
- Turns on by itself when you tune to airband, so you can see who is talking.
- **Who's talking**: when a transcript names a flight ("United 2002", "Skyhawk 345 Alpha Bravo") and exactly one
  plane on the map fits, the plane gets a ring and the feed entry a ✈ chip that jumps to it. Best effort: unclear
  or ambiguous transcripts are simply left unmatched.
- Smooth dead-reckoned movement between updates; emergency squawks in red.
- Click a plane for airline, radio callsign, aircraft type, origin (from its own track history), destination
  (from the flight schedule, only when it agrees with the real takeoff point), a progress bar and a rough ETA.

### 📶 Reception scorecard
The **Reception** tab compares antenna setups side by side. It starts with one "Current setup"; add a
placement ("Roof mast, 5 ft whip") whenever you move the radio or change the antenna. For any frequency it shows, per
placement:
- **Listening time**, so busy and quiet stretches compare fairly, and **decodes per hour**.
- **Stations heard**, the share **heard direct** (not through a digipeater), the **transmitters actually reached** and
  the **farthest** one.
- Direwolf's median **audio and tone levels**.
- A **map overlay** of the transmitters each setup reached, with an outline of how far it hears in each direction.

Each placement remembers where 🏠 Home was, and distances and map lines are measured from there. Switching state
(⚙ → State) starts a new placement named after the state; moving the Home pin corrects the current placement's.

History counts too: listening time is worked out from Direwolf's own log, and from then on the server keeps an exact
minute-by-minute record (`logs/listening.jsonl`).

### 🚨 Disconnect alarm
If the jack goes completely silent (cable pulled, radio dead or switched off), the page shows a red banner and
the laptop beeps after 5 seconds, then sounds a full-volume siren from 10 seconds until the audio returns.
It can be switched off in the UI.

### 📡 Channel picker
A dropdown of preset channels sets what every decoded event is stamped with and shows tuning tips for that
channel: APRS, ISS, NOAA weather, local ham repeaters (pinned on the map at their sites), railroad road channels
and EOT, and airband (ATIS, clearance, ground, tower, approach, departure, guard). Pick "Type a frequency…" for
anything else.

> **Pick your state in ⚙ → State.** Colorado's list is hand-made (Denver area, with nets and railroad channels).
> Every other state is generated from public lists that need no account: towered airports from OurAirports, NOAA
> Weather Radio transmitters from the NWS, FM repeaters from hearham.com. The dropdown shows the 6 towered airports,
> 25 repeaters and 3 NOAA transmitters nearest 🏠 Home. Nets for the other states were gathered by hand from
> ARRL section, ARES and club pages (`regions/nets/XX.json`, each with its sources); generated states have no
> railroad road channels (no open source for them). Each state remembers its own home position; switching moves the map, the
> flight overlay and the voice-transcription hints along with it.

### Other controls
The header keeps only the essentials in view: the channel picker, **Stop / Start**, **Speaker**, **Listen** and
**Planes**.
- **🎚 Audio** opens the Squelch, Hiss, Boost and Input sliders and the Effects switch. When it's closed, a one-line
  summary shows the settings and warns if the input is clipping.
- **i** next to the channel shows what you'll hear on it and how to set the radio.
- **⚙** opens the rest:
  - **🚨 Alarm** switches the disconnect alarm on or off.
  - **🏠 Home** sets the point used for distances and the flight overlay (click the map to place it).
  - **Days** limits the map and lists to recent history.
  - **🗑 Clear** deletes all logged packets, transcripts, audio clips, SSTV pictures, lookups and the reception scorecard. Settings
    are kept.
- **⏸ Stop / ▶ Start** pauses every decoder without stopping the web UI.

---

## What you need

Everything runs on the laptop. The internet is only needed for live planes, new FCC name lookups, and the first time a
state's channel list, the county outlines, the map library or a map area is needed: each is saved on first use and
works offline after that.


### Hardware
- **A handheld radio** with a speaker/headphone output. Developed on a **Baofeng MINI-5**; a UV-5R or any other
  scanner-capable radio works the same way. For airband you need one that receives AM on 108-136 MHz.
- **A computer running Linux** with a 3.5 mm mic or headset (TRRS) input. Developed on a Dell laptop with a single
  combo jack.
- **An audio cable** from the radio's speaker jack to the computer's mic input (a 3.5 mm cable, plus a TRRS
  adapter or splitter if your computer has a combo jack).
- Optional but very helpful: a better antenna than the stock "rubber duck", and a spot near a window or outdoors.

### Software
- **Linux with PipeWire** (`pactl`, `parec`, `pacat`). Developed on Arch Linux (Omarchy / Hyprland).
- **Python 3** with `numpy`, `aprslib` and `pyyaml` (`start.sh` creates a virtualenv and installs them).
- **[Direwolf](https://github.com/wb2osz/direwolf)** soft-modem for APRS, packet and EAS.
- **voxtype** (ships with Omarchy) for local Whisper transcription, with the `base.en`,
  `small.en` and (optionally) `large-v3-turbo` models. Voice transcription can be turned off with `--no-voice`.
- A modern browser for the web UI.

---

## Setup

1. **Clone and enter the project**
   ```bash
   git clone https://github.com/sid-engel/Walkie-Bud.git
   cd Walkie-Bud
   ```

2. **Install system packages** (Arch example; use your distro's equivalents)
   ```bash
   sudo pacman -S direwolf python pipewire pipewire-pulse
   ```
   Install voxtype and download the Whisper models if you want voice transcription:
   ```bash
   voxtype setup --download --model small.en
   voxtype setup --download --model large-v3-turbo --no-post-install   # optional, background refinement
   ```

3. **Find your audio devices**
   ```bash
   pactl list short sources   # the mic/headset input the radio is plugged into
   pactl list short sinks     # the laptop speaker
   pactl list sources | grep -A20 "<your source>" | grep -i port   # available input ports
   ```
   `start.sh` defaults to a common Intel/Realtek laptop layout. Override it with environment variables:
   ```bash
   SOURCE=alsa_input.xxx MIC_PORT=analog-input-mic SINK=alsa_output.xxx ./start.sh
   ```
   > ⚠️ Keep the laptop's output on the **speaker**, not the headphone port: with the radio cable in the combo
   > jack, headphone output would feed back into the radio.

4. **Optional: copy the example config**
   ```bash
   cp config.example.json config.json
   ```
   Or skip this and set your home position with the 🏠 button. `config.json` holds your home location and
   settings and is ignored by git.

5. **Start it**
   ```bash
   ./start.sh
   ```
   This selects the jack as the input, sets the capture volume, starts Direwolf, and starts the web server with
   the speaker on. Open **http://localhost:8073/**.

### Radio settings
- **Squelch: open (SQL 0).** Direwolf, the voice detector and the software squelch do their own carrier detection.
- **Volume:** moderate. Then fine-tune with the **Input** slider: Direwolf's `audio level` should read about 50 on
  decoded packets, and the UI warns if the input is clipping.
- **Airband:** some radios only accept airband frequencies when programmed as memory channels (from the
  programming app or software), not typed into VFO mode.

### Listening from your phone
`start.sh` binds the web UI to all interfaces (`--bind 0.0.0.0`) so other devices on your LAN can reach it at
`http://<laptop-ip>:8073/`. Allow the port in your firewall, e.g. `sudo ufw allow from 192.168.1.0/24 to any port 8073`.

> ⚠️ **There is no authentication.** Anyone who can reach the port can retune labels, change audio settings or
> clear the logs. Only expose it on a network you trust, or change `--bind` to `127.0.0.1` in `start.sh`.

---

## Usage tips

- **Pick the channel in the dropdown, then tune the radio to match.** One radio hears one frequency; all decoders
  run all the time, and everything they log is stamped with the dropdown's frequency.
- **Squelch slider:** 3 is a good start on AM airband; 5 suits FM. Raise it if hiss gets through, lower it if weak
  transmissions get cut.
- **Nets** are the best source of voice traffic. The Nets tab lists the week's schedule, and a card pops up over the
  map 15 minutes before each net (with a **Tune** button) until 10 minutes after it starts. ✕ hides it for that net.
- **Antenna placement matters more than any setting.** Weak packets decoded only sometimes are almost always a
  signal-strength problem, not a decoder problem. Add a placement in the Reception tab each time you move the antenna,
  and compare decodes per hour after a few hours on APRS.
- **Airband:** aircraft in the air come in far better than ground controllers, which are line-of-sight.
- **Who's talking:** keep ✈ Planes on while on airband. A dashed ✈ chip with a "?" is a near match (one digit off),
  so treat it as a likely guess; no chip just means the transcript was too unclear or fit more than one plane.

---

## Adapting to your area

Each state's channels live in a JSON file. `regions/CO.json` is hand-curated and committed; the others are built
by `regions.py` into `regions/cache/XX.json` the first time any state is picked (one ~40 MB download, then ~3 s
for all states). After 90 days the app opens the saved list while it refreshes in the background. The next
load uses the refreshed list, and the saved list is available offline. Run `python regions.py` to rebuild
manually. To hand-curate a state, put a file like `CO.json` at `regions/XX.json`: it then wins over
the generated one.

| Key | What it holds |
|---|---|
| `targets` | Dropdown channels: name, frequency, which decoders apply, description and tuning tip |
| `sites` | Map pins for repeater, NOAA transmitter and airport-tower sites, by target key |
| `digis` | APRS digipeaters you hear, pinned on the map |
| `nets` | Weekly net schedule `[day, "HH:MM", "MHz", name]`, in the file's `tz` |
| `air` / `noaa` / `call_digit` | Voice vocabulary hints for airband, NOAA and ham callsigns (optional; `voice.py` has Denver ones) |

Channels that are the same everywhere (APRS, ISS, packet, EOT, guard) are `NATIONAL` / `GUARD` in `index.html`;
`OPERATORS` / `ALIASES` there hold airline codes and the radio callsigns pilots say ("Brickyard" = Republic), used
for plane labels and who's-talking matching. EAS county names come from the Census list in `regions/counties.json`.

---

## Command-line options

```
aprs_map.py [--port 8073] [--bind 127.0.0.1] [--freq LABEL] [--source PIPEWIRE_SOURCE]
            [--speaker] [--no-eot] [--no-morse] [--no-tones] [--no-sstv] [--no-voice] [--hours N] [--log FILE]
            [--kiss-host 127.0.0.1] [--kiss-port 8001]
```

`./start.sh "145.825 MHz (ISS)"` starts with a different frequency label.

---

## Files

| File | Purpose |
|---|---|
| `start.sh` | Sets up audio, starts Direwolf and the web server |
| `direwolf.conf` | Direwolf config: ch 0 AFSK 1200 (APRS/packet), ch 1 EAS; KISS on :8001 |
| `aprs_map.py` | KISS client, packet classifier, web server, alarm, flight overlay; starts the other decoders |
| `voice.py` | Splits audio into transmissions and transcribes them with Whisper |
| `squelch.py` | Software squelch, hiss reduction and boost for the speaker and Listen stream |
| `eot.py` | Railroad end-of-train decoder |
| `morse.py` | Morse / CW decoder |
| `tones.py` | DTMF, CTCSS and DCS decoders |
| `sstv.py` | SSTV picture decoder (PD, Robot 36, Martin, Scottie) |
| `same.py` | EAS SAME header parser |
| `reception.py` | Reception scorecard: listening time and reach per antenna placement |
| `regions.py` | Per-state channel lists: builds them from OurAirports, NWS and hearham.com |
| `regions/CO.json` | Colorado's hand-made channels, pins, digipeaters and nets |
| `regions/nets/XX.json` | Weekly nets for the generated states, with the pages they came from |
| `regions/counties.json` | US county names by FIPS code, for EAS alerts |
| `regions/centroids.json` | County centre points, the fallback for finding home's county offline |
| `index.html` | Main web UI: map, feed, tabs, controls, channel presets |
| `voice.html` | Voice log page |
| `config.example.json` | Example settings |

Created at runtime and ignored by git: `config.json`, `packets.jsonl` (everything heard), `transcripts.jsonl`
and `transcript-refinements.jsonl` (Whisper corrections applied to that voice log at startup),
`logs/voice/` (the last 300 audio clips), `logs/sstv/` (the last 200 SSTV pictures), `logs/direwolf.log`, `logs/listening.jsonl` (a line a minute while
listening), `operators.json` (FCC name cache, refreshed every
30 days; only name, license class and city are kept) `airports.json` (OurAirports cache), `regions/cache/` (generated state lists and their sources) and `cache/` (the map
library and every map image viewed, so the page works offline; capped at 2 GB, oldest images dropped first).

---

## Credits

- [Direwolf](https://github.com/wb2osz/direwolf) by WB2OSZ for AFSK and EAS demodulation.
- EOT frame format and BCH check after Eric Reuter's **PyEOT** (DEF CON 26).
- [Whisper](https://github.com/openai/whisper) via voxtype for speech to text.
- [Leaflet](https://leafletjs.com) and OpenStreetMap for the map.
- [adsb.fi](https://adsb.fi), [adsb.lol](https://adsb.lol) and [OurAirports](https://ourairports.com) for flight data.
- [callook.info](https://callook.info) for FCC callsign lookups.
- [hearham.com](https://hearham.com) repeater list, the NWS [NOAA Weather Radio](https://www.weather.gov/nwr/) station
  listing and the US Census county gazetteer for the generated state channel lists.

## Legal

Walkie-Bud only receives. Listening to amateur, weather, railroad and aviation radio is legal in the US, but laws
differ elsewhere, and some places restrict sharing or recording what you hear. Check your local rules. Transmitting
on amateur frequencies requires a license.

## License

MIT. See [LICENSE](LICENSE).
