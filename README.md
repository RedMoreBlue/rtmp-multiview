# RTMP Multiview (developed with AI)

> This project was written with an AI coding assistant (Claude) and tested by a human.
> Review it like any other code before relying on it.

Pulls up to 4 RTMP (or HLS/SRT) feeds, builds a labelled 2×2 grid at 1920×1080 and shows it
**live in any web browser**: a TV or monitor in fullscreen, a laptop, or a phone, on the LAN or
over the internet with a password. Optionally it also sends the grid to the network as **OMT**
or **NDI**, and it can work as an **ingest server** that sends every channel on to the LAN as
its own OMT/NDI source for vMix (see [Ingest outputs](#ingest-outputs)).

The program is a **server without a window**: on every platform (Docker, Linux, the Windows
exe) you start it and then do everything in the browser at `http://<host>:8585/` (on the same
machine: `http://localhost:8585/`). Each tile shows:

- the channel title (editable live in the web UI)
- a tally: **LIVE** (green) / **NO SIGNAL** (red) / **CONNECTING** (amber) / **STANDBY**
  (blue, see power saving below) / **NOT SET**
- incoming codec, resolution and nominal fps, plus the frame rate *actually* being received
- peak meters for embedded audio channels 1–2, or per channel for all channels (up to 8) of a
  multichannel feed (**NO AUDIO** if the stream has no audio track)
- when a feed is down: the reason (refused, not found, stream ended, stalled …), how long it
  has been down, and that it keeps retrying

A clock sits in the middle so a frozen picture is obvious. You can put a line of text under it
(e.g. `LOCAL TIME`). The clock shows the time in `clock_timezone` (any IANA name such as
`Europe/London` or `America/New_York`, changeable in ⚙ settings; empty = the machine's own
zone) and is corrected against internet time servers (`ntp_servers`, default `pool.ntp.org`
then `time.cloudflare.com`). If no time server answers it shows the machine's own time. The
settings panel shows which source is used and how far off the machine clock is. In Docker the
machine's zone is `TZ` (UTC unless set), so set the time zone in ⚙ settings or `TZ` in `.env`.

An empty channel is retried every 10 s (`reconnect_delay`) and keeps showing NO SIGNAL while
retrying, so it lights up on its own as soon as someone starts streaming to it. A feed that was
live and drops is retried after 2 s (`reconnect_delay_after_drop`). Every input runs in its own
ffmpeg process and thread, and each output has its own thread too. A bad feed or a hung
receiver can never freeze the other tiles or the output.

### Power saving (default on)

The usual case is that the channels have their stream keys configured but nobody is
streaming. The program handles that in three steps, and every channel always **lights up by
itself** when a stream starts. Nothing ever needs to be woken by hand.

| situation | what happens | CPU (measured, NDI on) |
|-----------|--------------|------------------------|
| no feed live | grid sent at `idle_fps` (10), empty channels checked every 10 s | ~12% of one core |
| no stream on a channel for 15 min (`standby_after`) | channel shows **STANDBY**, checked once a minute (`standby_retry`), lights up within about a minute of a stream starting | |
| every channel in standby or without URL | grid sent at `standby_fps` (5) | ~5–7% of one core |
| any feed live | full 50 fps | see below |

A "check" is one short ffmpeg connection attempt to the stream URL, which costs practically
nothing. With `"output": {"enabled": false}` it composes only for the web preview and uses
about 2%. Set `standby_after` to `0` to never go to standby.

To test a stream right away without waiting for the next check, press **Retry** next to the
channel's URL in ⚙ settings. It connects at once and takes the channel out of standby. It
does nothing on a channel that's already LIVE, and any logged-in user may use it (the
`/api/retry` endpoint), not only the admin.

## Web multiviewer

Open `http://<host>:8585/` and log in. The page is just the live multiview, scaled to the
window. Press **F** or the fullscreen button (or double-click) and the screen becomes a
multiviewer. A small toolbar in the corner fades out after 3 seconds and comes back when you
move the mouse or tap:

- the dot shows the connection (red banner + automatic reconnect if it drops)
- **Auto / HD / SD / Mobile** picks the stream quality (Auto chooses by screen size)
- fullscreen
- **⚙ settings**: channel titles, stream URLs (keys hidden until you press *Show*), the text
  under the clock and its time zone, the OMT/NDI outputs, sign out. Only a tile whose URL changed reconnects. **Retry** next to a
  URL reconnects that channel immediately, also out of standby.

**Listening to a channel:** every tile has a speaker button in its top-left corner (keys
**1**–**4**). Press it to hear that channel's sound; the tile gets a green frame. Only one
channel plays at a time: pressing another channel's speaker switches over and the first one
goes quiet. Press the same speaker again (or **M**) to mute. It's per device, so everybody
listens to what they want. The sound is AAC at 128 kbit/s (`"audio_monitor_kbps"`), kept in
sync with the picture: every tile frame carries its timestamp and the server sends exactly the
sound of the frame on screen (`"audio_monitor_lead_ms"`, default 150, is how far ahead it sends
it to cover the browser's audio buffer; measured within ±50 ms in Chrome). For a multichannel
feed you hear channels 1–2 as they are, not a downmix of all channels (mono: on both sides). The server only encodes a channel
while someone listens to it, one encoder per channel shared by all its listeners (a few % of
one CPU core). Current browsers decode it themselves with exact timing; older ones fall back
to their built-in player, which runs about a second behind the picture. A dimmed speaker means
the channel has no signal or no audio right now. On iPhone the sound plays even with the
silent switch on (iOS 17+). `"audio_monitor": false` turns the buttons off, `"max_listeners"`
(20) limits simultaneous listeners.

**On a phone in portrait** you get the picture on top and a readable list under it: tally,
name, speaker button, codec/resolution/fps and audio bars per channel. Turn the phone sideways for the full
picture. On iPhone use *Share → Add to Home Screen* for a fullscreen app-like view (iOS
doesn't allow the fullscreen button for web pages). The page keeps the screen awake while it's
open.

The picture is sent as an MJPEG stream (a series of JPEGs). It works in every browser, phones
included, with well under a second of delay. An encoder only runs while somebody watches that
quality, and it is shared by all viewers of that quality.

| quality | picture | measured bandwidth (1 live feed) | server CPU while watched |
|---------|---------|----------------------------------|--------------------------|
| HD | 1920×1080 @ 25 fps | ~15 Mbit/s | ~0.5 core |
| SD | 1280×720 @ 15 fps | ~5 Mbit/s | ~0.15 core |
| Mobile | 960×540 @ 10 fps | ~1–2 Mbit/s | ~0.06 core |

Use HD on the LAN and Mobile over mobile data. The profiles can be changed in
`web.stream_profiles` (`[width, height, fps, jpeg quality 2..31]`). With nobody watching and
NDI/OMT off, the server only composes 2 frames a second.

## Security and internet access

The web UI is designed to be safe to open to the internet **behind HTTPS**:

- **Login page with sessions.** The browser gets a random session cookie (HttpOnly,
  SameSite=Strict, Secure on HTTPS). You stay logged in for `session_hours` (default 7 days,
  extended on use). *Sign out* ends the session immediately, also for an open live stream.
- **Two roles (optional).** With only `password` set, everyone who logs in can watch and
  change settings. Also set `admin_password`, and plain logins can only watch. Opening the
  settings then asks for the admin password, which stays unlocked for `admin_minutes`
  (default 30). Give techs the viewing password and keep the admin one for whoever manages the
  stream keys.
- **Stream keys stay private.** Viewers never receive the URLs; only the settings panel (admin)
  does. Error messages on the picture and in the logs show only the server part of a URL
  (`rtmp://server/…`).
- **Brute-force protection.** After 5 wrong passwords from one address the login locks for
  30 s, doubling up to 15 min.
- **Hashed passwords.** `python3 multiview.py --hash-password` (or
  `docker run --rm -it ghcr.io/redmoreblue/rtmp-multiview --hash-password`) prints a hash to
  put in `web.password` / `MV_PASSWORD` instead of the plain text.
- Strict security headers (Content-Security-Policy, no framing, no referrer), CSRF protection
  on all changes, request size and time limits, and a limit on simultaneous live streams
  (`max_viewers`, default 20).

**HTTPS is required for internet access**, because the password would otherwise travel in
plain text. Either use the Docker setup with Caddy (automatic Let's Encrypt certificate, see
below), put it behind your own reverse proxy (nginx/Traefik), or set `web.tls_cert` /
`web.tls_key` to serve HTTPS directly. With a reverse proxy, list its address in
`web.trusted_proxies` (or `MV_TRUSTED_PROXIES`) so login lockouts see the real client
address, and turn off response buffering for `/stream.mjpg` (nginx: `proxy_buffering off;`,
which the app also requests with `X-Accel-Buffering: no`).

**Public view (optional, off by default).** With `web.public_view: true` (or
`MV_PUBLIC_VIEW=1`) the page shows the live multiview to anyone who opens it, without a login.
Only ⚙ settings and Retry ask for the password. Stream keys are never shown to viewers either
way. Leave it off when the page is reachable from the internet and the feeds must stay private;
an update never turns it on by itself.

Without any password the UI is open to anyone who can reach the port. That's only acceptable
on a trusted LAN, and the log warns about it. The Docker image refuses to start without one.

| setting | env override | default |
|---------|--------------|---------|
| `web.password` | `MV_PASSWORD` | empty = no login |
| `web.admin_password` | `MV_ADMIN_PASSWORD` | empty = same as password |
| `web.session_hours` | | 168 |
| `web.admin_minutes` | | 30 |
| `web.trusted_proxies` | `MV_TRUSTED_PROXIES` (comma separated) | none |
| `web.tls_cert`, `web.tls_key` | | empty (plain HTTP) |
| `web.max_viewers` | | 20 |
| `web.public_view` | `MV_PUBLIC_VIEW` (`1`/`0`) | false |

## Docker

The image (`ghcr.io/redmoreblue/rtmp-multiview`) contains Python, ffmpeg, the time zone
database, the OMT libraries and the app, runs as an unprivileged user and keeps `config.json`
in the `/config` volume. NDI isn't included (its licence doesn't allow it); see
[Ingest outputs](#ingest-outputs) for how to add it.

```bash
git clone https://github.com/RedMoreBlue/rtmp-multiview.git && cd rtmp-multiview
cp .env.example .env            # set MV_PASSWORD (and MV_ADMIN_PASSWORD, MV_DOMAIN)
mkdir -p config && sudo chown 10001:10001 config
docker compose up -d                       # LAN only: http://<host>:8585
docker compose --profile https up -d       # + Caddy: https://MV_DOMAIN with a real certificate
```

For the https profile, `MV_DOMAIN` must be a DNS name that points at the host, with ports 80
and 443 reachable from the internet (Let's Encrypt checks them). Set `MV_HTTP_BIND=127.0.0.1`
in `.env` so the plain-HTTP web port is only reachable through Caddy. Then open the channels in
the web UI (⚙). The config is saved to `./config/config.json`.

For OMT/NDI outputs to the LAN, start it with the ingest override, which gives the container
the host's network (needed for discovery) and more memory:

```bash
docker compose -f docker-compose.yml -f docker-compose.ingest.yml up -d
```

### Reaching it from the network

No extra environment settings are needed. The web UI uses port **8585** (`MV_PORT`), and the
default compose file publishes it on all of the host's addresses (`MV_HTTP_BIND=0.0.0.0`), so
other machines open `http://<server>:8585/`. Only `MV_PASSWORD` is required. If it doesn't
open:

- the host firewall must allow TCP 8585 (`ufw allow 8585/tcp`, or the network firewall);
- `MV_HTTP_BIND` in `.env` must not be `127.0.0.1` (that's only for use behind Caddy);
- with `docker-compose.ingest.yml` the container uses the host's network directly, so the
  `ports:` mapping doesn't apply and the web UI listens on the host's port `MV_PORT` (8585;
  set another free port in `.env` if something else uses it). Then also allow
  **UDP 5353** (mDNS discovery), **TCP 6400–6600** (OMT) and **TCP 5960–6100** (NDI).
  vMix only lists OMT/NDI sources it discovers itself, so the ingest compose (host network) is
  required for them to show up. On a normal bridged Docker network the settings show a warning
  under each output.

| variable | meaning |
|----------|---------|
| `MV_PASSWORD` | web password (required; plain or a hash from `--hash-password`) |
| `MV_ADMIN_PASSWORD` | optional separate password for the settings |
| `MV_PUBLIC_VIEW` | `1` = the multiview is visible without login |
| `MV_PORT` | web UI port (default 8585; on the host itself with the ingest compose) |
| `MV_HTTP_BIND` | address the web port is published on (default all) |
| `MV_ALERT_WEBHOOK` | chat webhook for alerts (see [Monitoring](#monitoring-logs-and-alerts)) |
| `TZ` | time zone of the log lines |

### Why did the container stop?

The app logs why it stops: `received SIGTERM - shutting down` means something stopped it from
outside (docker stop / compose down / Portainer / Watchtower / host shutdown); a crash logs
`fatal error` with a traceback; a crash inside a native library prints a `Fatal Python error`
traceback. Once an hour it logs an `alive …` line with uptime, memory and channel states. If
the log just ends without any of these, the process was killed from outside, usually for
memory. Check right after it happens:

```bash
docker inspect -f 'exit={{.State.ExitCode}} oom={{.State.OOMKilled}} finished={{.State.FinishedAt}}' multiview
docker events --since 24h --filter container=multiview
```

Exit 143 or 0 = stopped on purpose; 137 with `oom=true` = out of memory (raise the limit);
137 without = killed by something else (often the host running out of memory; in a Proxmox
LXC check the LXC's own memory limit); 1 = Python error (see `docker logs`).

Without compose:

```bash
docker run -d --name multiview --restart unless-stopped -p 8585:8585 \
  -e MV_PASSWORD='your passphrase' -v "$PWD/config:/config" ghcr.io/redmoreblue/rtmp-multiview
```

Every push builds the image on GitHub and runs `ci/smoke-test.sh` against it before
publishing. The test sends a real RTMP stream through the container and checks the login,
live status, MJPEG stream, the OMT channel outputs (received inside the container), the clock,
the public view and the security checks. Release tags publish `:latest` and the
version tag; `main` publishes `:main`.

## System requirements

Measured on an Intel i7-14700HX (2023) with 6 Mbit/s 1080p50 H.264 + AAC feeds:

| part | CPU at 50 fps |
|------|---------------|
| each live 1080p50 feed (decode + scale + audio meter) | ~0.4–0.6 core |
| compositor + NDI encode of the 1080p50 output | ~0.6 core |
| **4 live feeds + NDI out** | **~3.2 cores** |
| idle / standby (nothing live) | ~0.12 / ~0.06 core |

Older CPUs need roughly 1.5–2× that per feed (estimate). The usual case is one or two live
feeds at a time and long idle periods, so the box mostly sits near zero. Size it for the
busiest day you expect.

| deployment | minimum (1–2 live feeds) | recommended (4 live feeds at once) |
|------------|--------------------------|-----------------------------------|
| **Windows PC, 24/7, NDI/OMT** | 4-core CPU from ~2016 (Intel 6th gen i5 / Ryzen 1000), 8 GB RAM, gigabit Ethernet, Windows 10/11 | 4-core/8-thread from ~2018+ (Intel 8th gen i5 / Ryzen 3000), 8 GB RAM |
| **Headless Linux (Proxmox LXC/VM)** | 2 vCPU, 512 MB RAM, 2 GB disk | 4 vCPU, 1 GB RAM (+3 GB disk temporarily if you build OMT) |

Notes:
- All of them need **wired gigabit Ethernet**. A 1080p50 NDI/OMT output is about
  130–170 Mbit/s.
- Docker: see [Docker](#docker). Same CPU figures; budget 1 GB RAM.
- Web viewers add a little CPU on the server: the picture is JPEG-encoded once per quality
  profile and shared by all viewers. Measured with 10 simultaneous viewers (HD, SD and mobile
  mixed, status polling, 4 listening to a channel): every viewer got its full frame rate, the
  program used about 0.45 core and 165 MB. Bandwidth per viewer: HD about 13–18 Mbit/s, SD
  about 5–7, mobile about 3; *Auto* picks by screen size.
- Hardware decoding (`"hwaccel"`) mostly helps weak CPUs. On a modern CPU the scaling step
  costs as much as the decoding.

### A TV as the display

Any small PC or stick computer with a browser works as a TV box: open
`http://<server>:8585/` in fullscreen (F), e.g. Chromium in kiosk mode at login
(`chromium --kiosk http://<server>:8585/`). The page reconnects by itself after network
drops or a server restart, and keeps the screen awake while it's open. The multiview itself
runs on the server, so the TV box needs no setup beyond the browser.

## 1. Create the LXC (Proxmox)

- Debian 12 or 13 template, unprivileged is fine
- **Network: bridged** (e.g. `vmbr0`, same LAN/VLAN as the studio). NDI/OMT discovery uses
  mDNS and won't cross NAT or VLANs.
- 2–4 vCPU and 1 GB RAM (see System requirements above)

## 2. Install

Copy `multiview.py`, `install.sh`, `rtmp-multiview.service` and `config.example.json` into the
container (e.g. `scp` to `/root/rtmp-multiview/`), then:

```bash
cd /root/rtmp-multiview
chmod +x install.sh
./install.sh            # web multiviewer (no network output)
# optional network output, then set "output": {"enabled": true, ...}:
./install.sh --omt      # OMT (builds libomt from source, a few minutes)
./install.sh --ndi      # NDI (downloads the NDI 6 runtime), and set "type": "ndi"
```

Open `http://<container-ip>:8585/`, open ⚙ settings, enter the titles and URLs, press
**Save & apply**.
The config lives in `/etc/rtmp-multiview/config.json` with mode 600, because it holds the
stream keys. Running the installer again updates the program and keeps your config.

- Logs: `journalctl -u rtmp-multiview -f`
- Restart: `systemctl restart rtmp-multiview` (only needed after editing the config file by hand)

Set a password before anyone else can reach the page: `"web": {"password": "…"}` in the
config (see [Security and internet access](#security-and-internet-access)).

## 3. Stream URLs

Enter the URL the multiview should pull (play) each feed from. RTMP has lower latency
(about 1–2 s) than HLS (about 10 s or more):

```
rtmp://<server>/<app>/<stream>
```

Many RTMP servers use the same app/stream name for publishing and playing, so the publish URL
often works as the playback URL too. Treat such URLs like passwords: whoever has one may also
be able to push into that channel. HLS (`https://…/playlist.m3u8`), SRT
(`srt://host:port?streamid=…`), RTSP and UDP URLs work too.

### Input buffer (`input_buffer_ms`, default 1000)

Each feed has a jitter buffer. Incoming frames are held for this long and then played out at
the source's own frame rate. RTMP over the internet often arrives in bursts, and without a
buffer the tile would stutter. With it, motion is smooth. The price is that the multiview
runs this much behind the live feed. The audio meters are delayed by the same amount, so they
stay in sync with the picture. For RTMP inputs the same value is also sent to the server as
the client buffer length.

- `0` shows each frame the moment it arrives (lowest latency, may stutter)
- raise it (e.g. `2000`) on a bad link where the web UI shows "underruns"
- per channel: the **Buffer** slider under each channel in ⚙ settings (0–3000 ms, applied
  at once: a larger buffer holds the picture for the difference, a smaller one skips ahead),
  or `"buffer_ms": 500` in that input's entry in `inputs`

The web UI shows each live feed's buffer fill (e.g. `buffer 1.0/1.0s`) and any underruns.
Memory: 1 s of buffer is about 45 MB per live 1080p50 feed.

## 4. Ways to run it

| where | how |
|-------|-----|
| Docker (server) | `docker compose up -d` (+ `docker-compose.ingest.yml` for OMT/NDI outputs) |
| Linux (LXC, VM, server) | `./install.sh` (systemd service; add `--omt`/`--ndi` for network outputs) |
| Windows | double-click `rtmp-multiview.exe` (see [Windows version](#7-windows-version)) |

In every case you then open `http://<host>:8585/` in a browser. Command line:

```bash
rtmp-multiview [config.json]                  # config path (default: next to the program / /config)
rtmp-multiview [config.json] --no-output      # don't send the multiview as NDI/OMT
```

Versions before 1.3 could also show the multiview in a local window (ffplay); that was
removed. `--headless` and `--no-display` are still accepted and do nothing.

## 5. Network output (`output` in config.json)

Off by default. Set `"enabled": true` (or pick it in ⚙ settings) to send the multiview as NDI
or OMT as well. With it off, nothing is sent and the program only composes what the web
viewers need.

`output.type` (when enabled):

| type         | what it does |
|--------------|--------------|
| `omt`        | **default type.** OMT source named `output.name`, sent from inside the program via `libomt` (needs `install.sh --omt`, or `libomt.dll` on Windows) |
| `ndi`        | NDI source, sent from inside the program (needs `install.sh --ndi`, or the NDI Runtime/Tools on Windows) |
| `ndi-gst`    | old method: pipe into `gst-launch-1.0 … ndisink` (gst-plugins-rs, not installed by default) |
| `omt-ffmpeg` | pipe into an OMT-patched ffmpeg (`-f libomt`, path in `output.omt_ffmpeg`) |
| `custom`     | pipe raw UYVY frames into any command in `output.command` |
| `null`       | no network output, web preview only (handy for testing) |

The web UI status line shows whether the output is running and how many receivers are
connected.

### OMT

OMT (Open Media Transport) is open source (MIT) and vMix receives it natively. No prebuilt
Linux library exists, so `./install.sh --omt` builds `libvmx` + `libomt` from
github.com/openmediatransport with .NET 8 (installed to `/opt/dotnet`) and installs
`avahi-daemon`, which announces the sources on the LAN (mDNS). Without avahi the program
announces them itself (see below). On x86 this needs a CPU with
AVX2. Then set `"type": "omt"` and restart. `omt_quality` can be `default`, `low`,
`medium` or `high`.

## Ingest outputs

Optional, off by default. Every channel can also be sent on to the LAN as its **own** OMT or
NDI source, so the multiviewer works as an ingest server: remote feeds (RTMP, SRT, HLS …)
come in here, and vMix (or any other OMT/NDI receiver) takes the ones it needs as inputs. Set it per channel in
⚙ settings → *Send this channel on to the network*: **OMT** (preferred: open source, built
into the Docker image) or **NDI** (needs the NDI runtime), a source name, and the format.

- **Format:** *As received* (default) passes the picture through at its own resolution and
  frame rate, only decoded, no scaling. Or pick a fixed format and ffmpeg converts it:
  `1080p50`, `1080p25`, `1080i50`, `1080p59.94`, `1080p29.97`, `1080i59.94`, `720p50`,
  `720p59.94`, `720p25` (in the config any `WIDTHxHEIGHT` + `p`/`i` + rate works, e.g.
  `1280x720p25`). Interlaced sources are deinterlaced first, interlaced formats are sent as
  real interlaced frames (top field first).
- **Audio:** all embedded channels of the first audio track, as received (stereo stays stereo,
  5.1 stays 6 channels), 48 kHz float. A source without audio gets silence.
- **Feed down:** the source stays up and shows a slate with the channel name, NO SIGNAL /
  STANDBY and the reason, with silence, at 5 fps. vMix never loses the input and the picture
  comes back by itself.
- **Timing:** frames go out at the stream's own rate through a short buffer
  (`"buffer_ms"`, default 300) that smooths bursty delivery. The decoding is shared with the
  multiview tile, so a channel is pulled from the server only once.
- Changing a channel's output type or format restarts only that channel (about 1–2 s).
- Each output's status (format, audio channels, number of connections, errors) is shown under
  it in the settings.

In config.json it's an `"out"` block per input:

```json
{"name": "Camera 2", "url": "srt://…", "out": {"type": "omt", "name": "Camera 2", "format": "source"}}
```

Cost per 1080p50 channel output: about 0.3–0.5 CPU core and 100–300 MB of memory on top of the
multiview. In Docker use `docker-compose.ingest.yml` (host network, 3 GB limit).

**NDI in Docker / Linux:** download the NDI SDK for Linux from ndi.video, then copy
`lib/x86_64-linux-gnu/libndi.so.6` into `./ndi` next to the compose files (Docker) or run
`./install.sh --ndi` (LXC/VM). On Windows install NDI Tools or the NDI Runtime.

**OMT discovery (Linux/Docker):** vMix only lists OMT sources it finds on the network (mDNS);
there is nowhere to type an address. When an avahi-daemon is reachable, libomt announces the
sources through it. When there is none (the Docker image, a plain server), the program
announces them itself with a built-in mDNS responder, so no host setup is needed. Requirements:
the container must be on the host network (`docker-compose.ingest.yml`), the receiver in the
same subnet/VLAN, and UDP 5353 allowed. The settings show under each output whether it is
visible on the network. CI checks this by browsing for the source like vMix does and
receiving from the address it finds.

**OMT outside Docker:** `./install.sh --omt` builds it (see [OMT](#omt)); on Windows put
`libomt.dll` and `libvmx.dll` next to the exe.

## 6. Watching it

- **Mac:** NDI Video Monitor (free, part of NDI Tools for macOS)
- **vMix / OBS / TriCaster:** add it as an NDI (or OMT) input
- **Raspberry Pi:** an NDI player (e.g. Dicaffeine). A Pi 4 struggles to decode full NDI
  1080p50. If it stutters, set `"fps": 25` in the config, which halves the load on the viewer.
- Bandwidth: 1080p50 NDI uses roughly 130–170 Mbit/s, which is fine on gigabit.
- If a source doesn't show up: the container must use the host network
  (`docker-compose.ingest.yml`), the viewer must be in the same subnet/VLAN, and mDNS
  (UDP 5353) must not be blocked. On networks where mDNS is blocked, use an NDI Discovery
  Server for NDI.
- **Simplest:** any screen with a browser shows the multiview directly (see
  [A TV as the display](#a-tv-as-the-display)); no NDI/OMT receiver needed.

## 7. Windows version

`rtmp-multiview.exe` is the same program as a single Windows file (build it with
`build_windows.ps1`, which needs Python on PATH). It's a console program: it runs the server,
and you use it in the browser.

1. Put `rtmp-multiview.exe` in a folder with `ffmpeg.exe` (e.g. from the gyan.dev
   "essentials" build), or have ffmpeg on PATH.
2. For OMT outputs, put `libomt.dll` + `libvmx.dll` (from the openmediatransport/libomtnet
   releases) next to the exe. For NDI install **NDI Tools** or the **NDI 6 Runtime**; the exe
   finds it through `NDI_RUNTIME_DIR_V6`. Without them the web UI still works and shows the
   outputs as not available.
3. Double-click the exe. On first start it creates `config.json` next to itself; open
   `http://localhost:8585/` in a browser. Allow it through the Windows firewall when asked, so
   other machines can open the web page and see the NDI/OMT sources.
4. Closing the console window (or Ctrl+C) stops it and every ffmpeg it started.

## Monitoring, logs and alerts

**Log files.** Besides the console / `docker logs` / journald, the program writes
`logs/multiview.log` next to the config file (Docker: `./config/logs/`), rotated at 5 MB with
5 old files kept (`log_dir`, `log_max_mb`, `log_keep`; `"log_dir": "-"` turns files off).

**Event history.** ⚙ settings → *Events* lists what happened: start/stop, channels losing
signal and coming back (with the reason and how long), output failures, a stalled picture,
and a start after the previous run ended unexpectedly (crash, power loss, killed). It's kept in
`logs/events.jsonl`, so it survives restarts.

**Uptime monitoring** (Uptime Kuma, Zabbix, Nagios, a load balancer ...): HTTP check of

| URL | 200 when | 503 when |
|-----|----------|----------|
| `/health` | the program runs | the picture is stalled or the multiview output fails |
| `/health?feeds=1` | ... and every channel with a URL is LIVE | any configured channel has no signal |
| `/health?ch=2` | ... and channel 2 is LIVE (or has no URL) | channel 2 has no signal |

The JSON body lists each channel's state and for how long, without names or URLs. It needs
no login (`web.health_public`, default on). `/healthz` is the plain liveness check used by
Docker's healthcheck. In Uptime Kuma add an *HTTP(s)* monitor with the URL and an interval of
30–60 s; for game days use `?feeds=1` or one monitor per channel.

**Alerts to a chat.** Put a webhook URL in ⚙ settings → *Alerts* (or `MV_ALERT_WEBHOOK`) and
press **Test**. Slack (incoming webhook), Discord (channel webhook) and Microsoft Teams (the
*Post to a channel when a webhook request is received* workflow) are recognised by their URL.
Anything else gets `{"text": ..., "content": ...}`. At most 20 per minute.

Under *Send alerts for* you choose what is sent:

| Switch | Default | Message |
|--------|---------|---------|
| Program started (or crashed) | on | the program started / the previous run ended unexpectedly |
| Back to normal after an alert | on | a channel or the picture is fine again after a problem alert |
| OMT / NDI output failures | on | a channel output or the multiview output failed |
| Multiview picture stalled | on | no new picture for 10 s |
| per channel: *Signal lost* | on | the channel has had no signal for the alert time (default 30 s) |
| per channel: *Stream started* | off | the channel went live after being down at least the alert time (e.g. the encoder was started) |

Short drops that recover within the alert time only show up in the event history. In
config.json: `"alerts": {"on_start", "on_recovery", "on_output", "on_stall": true/false,
"channels": [{"down": true, "live": false}, ...]}` (one entry per channel).

## Tuning

- `stall_timeout` (s): no frames for this long → NO SIGNAL + reconnect
- `connect_timeout` (s): give up a connection attempt after this long
- `reconnect_delay` (s, default 10): pause between retries of an empty channel
- `reconnect_delay_after_drop` (s, default 2): first retry after a live feed drops
- `idle_fps` (default 10): frame rate while nothing is live; `0` = always full rate
- `standby_after` (s, default 900 = 15 min), `standby_retry` (s, default 60), `standby_fps`
  (default 5): power saving, see above
- `hwaccel`: `""` (software), `"auto"`, `"vaapi"` (Intel GPU on Linux), `"d3d11va"` (Windows)
- `decoder_threads` (default 2): threads per input. `0` = ffmpeg's default of one per CPU
  core, which measured 3–4× more CPU for the same result.
- `input_args`: extra ffmpeg input args for every feed, e.g. `["-rw_timeout", "10000000"]`
- per-input `"args"` work the same for a single feed
- `clock`: `false` hides the clock; `clock_caption`: text under it (also editable in the web UI)
- `clock_timezone` (default `""` = the machine's zone, or an IANA name), `ntp_servers`
  (default `["pool.ntp.org", "time.cloudflare.com"]`, `[]` = machine clock only), `ntp_interval`
  (s, default 900)
- `audio_meters`: `false` disables audio metering (saves a little CPU)
- per input, `"meter_channels": 8` shows a meter for every audio channel of that feed (up to 8;
  default `2` = channels 1–2). Also in the web settings: *Audio meters on the multiview*.
