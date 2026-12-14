#!/usr/bin/env python3
"""
RTMP Multiview
--------------
Pulls up to 4 RTMP/HLS/SRT feeds with ffmpeg, composites a labelled 2x2 grid
(default 1920x1080 @ 50 fps) and shows it live in the browser, optionally also as an NDI or
OMT source. Optionally every channel can also be sent on as its own NDI/OMT source in full
quality with all its audio (ingest server).

Each tile shows the channel name, a LIVE / NO SIGNAL / CONNECTING / NOT SET
tally, the incoming resolution, codec and the frame rate actually being
received, audio peak meters for embedded channels 1-2 and, when a feed is down,
the reason. A clock in the middle makes a frozen output obvious.

Everything is used from the browser (default http://<host>:8585/): the live multiview, the
channel settings, listening to a channel. The program itself is a server without a window.

Usage:  multiview.py [/path/to/config.json]
"""
import base64
import ctypes
import ctypes.util
import datetime
import faulthandler
import hashlib
import hmac
import ipaddress
import io
import json
import logging
import math
import os
import re
import secrets
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import numpy as np
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("multiview")

IS_WIN = os.name == "nt"
# folder of the .exe when frozen with PyInstaller, else of this script
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))
DEFAULT_CONFIG_PATH = (os.path.join(APP_DIR, "config.json") if IS_WIN
                       else "/etc/rtmp-multiview/config.json")
FONT_FALLBACKS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                  r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\segoeuib.ttf",
                  "/System/Library/Fonts/Supplemental/Arial Bold.ttf"]

DEFAULT_CONFIG = {
    "output": {
        # ndi        - in-process NDI sender (libndi.so.6, install.sh --ndi)
        # omt        - in-process OMT sender (libomt.so, install.sh --omt)
        # ndi-gst    - gst-launch + ndisink from gst-plugins-rs
        # omt-ffmpeg - OMT-patched ffmpeg with -f libomt
        # custom     - pipe raw UYVY into output.command
        # null       - no network output (web preview only)
        "enabled": False,              # true = send the multiview to the network as NDI/OMT
        "type": "omt",
        "name": "RTMP Multiview",      # NDI / OMT source name
        "width": 1920,
        "height": 1080,
        "fps": 50,
        "ndi_lib": "",                 # path to libndi.so.6 (empty = search)
        "ndi_groups": "",              # NDI groups, empty = public
        "omt_lib": "",                 # path to libomt.so (empty = search)
        "omt_quality": "default",      # default | low | medium | high
        "omt_ffmpeg": "/opt/ffmpeg-omt/bin/ffmpeg",
        "command": None,               # for type=custom: list, placeholders {width} {height} {fps} {name}
    },
    "web": {
        "bind": "0.0.0.0", "port": 8585,  # env MV_PORT overrides the port
        # Login. Plain text or a hash from `multiview.py --hash-password`. Env MV_PASSWORD /
        # MV_ADMIN_PASSWORD override these. Empty password = no login (only for a trusted LAN).
        "password": "",
        "admin_password": "",          # optional: needed to open the settings (else same as password)
        "session_hours": 168,          # stay logged in this long (sliding)
        "admin_minutes": 30,           # settings access after entering the admin password
        "trusted_proxies": [],         # reverse proxy IPs/hostnames whose X-Forwarded-* to trust
        "tls_cert": "", "tls_key": "", # serve HTTPS directly (else use a reverse proxy)
        "max_viewers": 20,             # simultaneous live streams
        # /health (for Uptime Kuma etc.) without login. It shows only channel numbers and states.
        "health_public": True,
        # true = anyone who can open the page sees the live multiview without logging in; the
        # settings (stream keys) and Retry still need the password. Env MV_PUBLIC_VIEW=1.
        "public_view": False,
        # live stream profiles: [width, height, fps, jpeg quality 2 (best) .. 31]
        "stream_profiles": {"hd": [1920, 1080, 25, 7], "sd": [1280, 720, 15, 6],
                            "mobile": [960, 540, 10, 7]},
    },
    "ffmpeg": "ffmpeg",
    "input_args": [],                  # extra ffmpeg args before -i for every input (e.g. hwaccel)
    "connect_timeout": 15.0,           # seconds to wait for the first frame
    "stall_timeout": 4.0,              # no frames for this long -> NO SIGNAL + reconnect
    "reconnect_delay": 10.0,           # retry interval for a channel with no stream
    "reconnect_delay_after_drop": 2.0, # first retry after a LIVE feed drops (quick recovery)
    "idle_fps": 10,                    # frame rate while no feed is live (saves CPU/bandwidth); 0 = full rate
    # Power saving: a channel with no stream for standby_after seconds goes to STANDBY and is
    # then only checked every standby_retry seconds. It still wakes up by itself as soon as a
    # stream is pushed. When every channel is in standby (or has no URL) the output runs at
    # standby_fps.
    "standby_after": 900,              # 15 min; 0 = never go to standby
    "standby_retry": 60,               # seconds between checks in standby (min 5)
    "standby_fps": 5,
    "hwaccel": "",                     # "" = software decode; "auto", "vaapi" (Intel iGPU on Linux), "d3d11va" ...
    "decoder_threads": 2,              # threads per input (0 = ffmpeg default: one per core, much more CPU)
    "clock": True,
    "clock_caption": "",               # text under the clock, e.g. "LOCAL TIME"
    "clock_timezone": "",              # IANA name for the clock (e.g. "Europe/London"); "" = the machine's own zone
    # The clock is corrected against these NTP servers (first that answers). If none answers
    # it shows the machine's own time. [] = machine time only.
    "ntp_servers": ["pool.ntp.org", "time.cloudflare.com"],
    "ntp_interval": 900,               # seconds between NTP checks
    "audio_meters": True,
    # Listen to one channel's sound in the browser (speaker buttons on the tiles). While
    # someone listens to a channel it is encoded to AAC at this bit rate (shared by all its
    # listeners); nothing is encoded or sent while nobody listens.
    "audio_monitor": True,
    "audio_monitor_kbps": 128,
    "max_listeners": 20,
    # Jitter buffer per input: frames are held this long and played out at the source's own
    # frame rate, so bursty RTMP delivery looks smooth. Adds this much delay. 0 = show frames
    # as soon as they arrive (lowest latency). Per input: "buffer_ms" in that input's entry.
    "input_buffer_ms": 1000,
    # Ingest: an input entry may have "out": {"type": "ndi"|"omt"|"off", "name": "...",
    # "format": "source"|"1080p50"|"1080i50"|"1280x720p25"..., "buffer_ms": 300} to send that
    # channel on as its own NDI/OMT source with all its audio (see README "Ingest outputs").
    # Log files: <log_dir>/multiview.log (rotated) and events.jsonl (event history shown in
    # the web UI). "" = a "logs" folder next to the config file, "-" = no files.
    "log_dir": "",
    "log_max_mb": 5,
    "log_keep": 5,
    # Alerts to a chat webhook (Slack, Discord, Teams workflow, ...): a channel without signal
    # for after_s seconds, its recovery, output failures, a stalled picture, (re)starts.
    # channels: per channel {"down": alert on lost signal (default on), "live": alert when the
    # stream starts after being down at least after_s (default off)}
    "alerts": {"webhook_url": "", "after_s": 30, "on_recovery": True, "on_start": True,
               "on_output": True, "on_stall": True, "channels": []},
    "font": "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "inputs": [
        {"name": "Channel 1", "url": ""},
        {"name": "Channel 2", "url": ""},
        {"name": "Channel 3", "url": ""},
        {"name": "Channel 4", "url": ""},
    ],
}

VERSION = "1.3.2"

ALLOWED_SCHEMES = ("rtmp://", "rtmps://", "rtmpt://", "rtmpe://", "srt://", "http://",
                   "https://", "rtsp://", "rtsps://", "udp://", "rtp://", "tcp://")

# ----------------------------------------------------------------------------
# Colour helpers (BT.709 limited range, packed UYVY 4:2:2)
# ----------------------------------------------------------------------------

def rgb_to_uyvy(rgb: np.ndarray) -> np.ndarray:
    """(h, w, 3) uint8 RGB, w even -> (h, w*2) uint8 UYVY."""
    f = rgb.astype(np.float32)
    r, g, b = f[..., 0], f[..., 1], f[..., 2]
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    cb = (b - y) / 1.8556
    cr = (r - y) / 1.5748
    Y = 16 + y * (219 / 255)
    U = 128 + cb * (224 / 255)
    V = 128 + cr * (224 / 255)
    U = (U[:, 0::2] + U[:, 1::2]) / 2
    V = (V[:, 0::2] + V[:, 1::2]) / 2
    h, w = y.shape
    out = np.empty((h, w // 2, 4), np.float32)
    out[..., 0] = U
    out[..., 1] = Y[:, 0::2]
    out[..., 2] = V
    out[..., 3] = Y[:, 1::2]
    return np.clip(out + 0.5, 0, 255).astype(np.uint8).reshape(h, w * 2)


def uyvy_to_rgb_half(frame: np.ndarray) -> np.ndarray:
    """(h, w*2) UYVY -> (h/2, w/2, 3) RGB preview (one pixel per UYVY pair)."""
    p = frame[0::2].reshape(frame.shape[0] // 2, -1, 4).astype(np.float32)
    U, Y0, V, Y1 = p[..., 0], p[..., 1], p[..., 2], p[..., 3]
    y = ((Y0 + Y1) / 2 - 16) * (255 / 219)
    cb = (U - 128) * (255 / 224)
    cr = (V - 128) * (255 / 224)
    r = y + 1.5748 * cr
    g = y - 0.1873 * cb - 0.4681 * cr
    b = y + 1.8556 * cb
    return np.clip(np.stack([r, g, b], -1) + 0.5, 0, 255).astype(np.uint8)


def even(n):
    return int(n) // 2 * 2


def fmt_dur(s):
    s = int(s)
    h, m, x = s // 3600, s % 3600 // 60, s % 60
    return f"{h}h {m:02d}m" if h else (f"{m}m {x:02d}s" if m else f"{x}s")


# ----------------------------------------------------------------------------
# Layout
# ----------------------------------------------------------------------------

class Layout:
    def __init__(self, width, height):
        self.W, self.H = even(width), even(height)
        self.tile_w, self.tile_h = even(self.W // 2), even(self.H // 2)
        self.label_h = max(24, even(self.tile_h * 0.075))
        self.gap = 4
        self.vid_h = even(self.tile_h - self.label_h - self.gap)
        self.vid_w = min(even(self.vid_h * 16 / 9), self.tile_w - 2 * self.gap)
        self.vid_w = even(self.vid_w)
        # audio meter strip, overlaid on the right edge of each video area
        self.meter_w = max(32, even(self.vid_h * 0.1))
        self.meter_h = even(self.vid_h - 2 * even(self.vid_h * 0.03))
        # (x, y) of each tile's video area, label bar and meter.
        # Top row: label under the video. Bottom row: label above the video. All four label
        # bars meet in a band across the middle, where the clock box sits.
        self.video_pos, self.label_pos, self.meter_pos = [], [], []
        for i in range(4):
            tx, ty = (i % 2) * self.tile_w, (i // 2) * self.tile_h
            vx = even(tx + (self.tile_w - self.vid_w) // 2)
            if i < 2:
                vy = ty + self.gap // 2
                ly = vy + self.vid_h + self.gap // 2
            else:
                ly = ty
                vy = ty + self.label_h + self.gap // 2
            self.video_pos.append((vx, vy))
            self.label_pos.append((tx, ly))
        self.band_y = self.label_pos[0][1]             # centre band: 2 label rows high
        self.band_h = self.label_pos[2][1] + self.label_h - self.band_y
        for i in range(4):
            vx, vy = self.video_pos[i]
            m = even(self.vid_h * 0.03)
            self.meter_pos.append((even(vx + self.vid_w - self.meter_w - m), vy + m))

    def frame_bytes(self):
        return self.W * self.H * 2

    def video_bytes(self):
        return self.vid_w * self.vid_h * 2


def blit(frame, tile, x, y):
    """Copy a UYVY tile (h, w*2) into frame at pixel x (even), y."""
    h, w2 = tile.shape
    frame[y:y + h, 2 * x:2 * x + w2] = tile


# ----------------------------------------------------------------------------
# Input puller
# ----------------------------------------------------------------------------

STATE_UNSET, STATE_CONNECTING, STATE_LIVE, STATE_OFFLINE = "unset", "connecting", "live", "offline"
STATE_STANDBY = "standby"

VIDEO_RE = re.compile(r"Stream #\d+:\d+.*?: Video: (\w+).*?, (\d{2,5})x(\d{2,5})")
AUDIO_RE = re.compile(r"Stream #\d+:\d+.*?: Audio: (\w+).*?, (\d+) Hz, ([^,]+)")
FPS_RE = re.compile(r"([\d.]+) fps")
LEVEL_RE = re.compile(r"lavfi\.astats\.([1-8])\.Peak_level=(\S+)")
MAX_METERS = 8

# (substring in ffmpeg stderr, lower case) -> human readable reason. First match wins.
REASONS = [
    ("connection refused", "Connection refused (server down or wrong port)"),
    ("error number -138", "Connection refused (server down or wrong port)"),   # Windows builds
    ("name or service not known", "Host not found (DNS)"),
    ("temporary failure in name resolution", "Host not found (DNS)"),
    ("failed to resolve", "Host not found (DNS)"),
    ("no route to host", "No route to host"),
    ("network is unreachable", "Network unreachable"),
    ("streamnotfound", "Stream not found on server"),
    ("stream not found", "Stream not found on server"),
    ("404", "Not found (404)"),
    ("401", "Access denied (401)"),
    ("403", "Access denied (403)"),
    ("permission denied", "Access denied"),
    ("unauthorized", "Access denied"),
    ("server error", None),                 # use the server's own text
    ("connection reset", "Connection reset by server"),
    ("connection timed out", "Connection timed out"),
    ("input/output error", "Server closed the connection (not live?)"),
    ("end of file", "Stream ended"),
    ("invalid data found", "Invalid stream data"),
    ("protocol not found", "Unsupported URL type"),
    ("no such file", "Bad URL"),
    ("does not contain any stream", "No video in stream"),
    ("could not find codec parameters", "Could not detect video format"),
]
ERROR_HINTS = ("error", "failed", "refused", "not found", "timed out", "invalid", "denied",
               "no such", "unauthorized", "unreachable", "reset", "end of file", "40",
               "does not contain")


URL_PATH_RE = re.compile(r"((?:rtmps?|rtmpt|rtmpe|srt|https?|rtsps?|udp|rtp|tcp)://[^/\s?]+)[^\s'\"]*", re.I)


def redact(text, url=""):
    """Hide stream keys: drop everything after the host part of any URL in the text."""
    if not text:
        return text
    if url:
        text = text.replace(url, URL_PATH_RE.sub(r"\1/…", url))
    return URL_PATH_RE.sub(r"\1/…", text)


def classify(lines):
    """Pick the most meaningful reason from recent ffmpeg stderr lines."""
    for needle, text in REASONS:
        for line in reversed(lines):
            if needle in line.lower():
                if text is None:
                    m = re.search(r"server error:?\s*(.*)", line, re.I)
                    return ("Server error: " + (m.group(1) if m else line))[:120]
                return text
    return None


class Input:
    def __init__(self, idx, cfg, app):
        self.idx = idx
        self.app = app
        self.name = cfg.get("name") or f"Channel {idx + 1}"
        self.url = (cfg.get("url") or "").strip()
        self.args = list(cfg.get("args") or [])
        self.state = STATE_UNSET if not self.url else STATE_CONNECTING
        self.cfg_in = cfg
        self.frame = None            # UYVY tile currently shown (np array)
        self.q = deque()             # jitter buffer of received tiles: (tile, frame number)
        # media time of the tile on screen (timestamp of each tile from ffmpeg, PtsFeed);
        # the browser audio monitor follows it
        self._ptsfeed = None
        self._tatt = 0
        self._plock = threading.Lock()
        self._vk = 0                 # tiles received this attempt
        self._tpts = deque()         # timestamps of tiles _tpts0, _tpts0+1, ...
        self._tpts0 = 0
        self.shown_pts = None
        self.shown_t = 0.0
        self.src_ach = 0             # audio channels of the source this attempt (stream info)
        self.src_fps = 0.0           # nominal source frame rate from the stream info
        self._prebuffering = True
        self._acc = 0.5
        self._depth = 0.0            # smoothed buffer depth (frames)
        self._arr = deque(maxlen=400) # arrival times, for the real frame rate
        self._pb_t = None            # arrival time of the first frame while (re)buffering
        self.delay_s = 0.0           # current buffer depth in seconds
        self._last_b = None          # buffer setting last applied by playout()
        self.underruns = 0
        self._lv = deque(maxlen=2400) # (time, channel, dBFS) for delayed audio meters
        self.last_frame_t = 0.0
        self.started_t = 0.0
        self.live_since = 0.0
        self.down_since = 0.0
        self.failed = False          # had a failure since last LIVE / URL change -> stay NO SIGNAL
        self.standby = False         # no stream for standby_after seconds -> slow checks
        self.info = ""               # e.g. "h264 1920x1080 50fps"
        self.audio_info = ""         # e.g. "aac 48k stereo"
        self.has_audio = None        # None = unknown yet
        self.peak = [-math.inf] * MAX_METERS
        self.meter_n = 0             # audio channels measured this attempt (all-channel meters)
        self.audio_t = 0.0
        self.last_error = ""
        self.measured_fps = 0.0
        self.attempts = 0
        self._count = 0
        self._count_t = time.monotonic()
        self._got_frame = False
        self._kill_reason = None
        self._lines = deque(maxlen=30)
        self.proc = None
        self.wake = threading.Event()
        self._manual = False         # "Retry now" pressed: next attempt starts at once
        self._restart = False        # output settings changed: restart ffmpeg without a failure
        try:
            out = normalize_out(cfg.get("out"), idx)
        except ValueError as e:
            log.error("[%d] %s - channel output off", idx + 1, e)
            out = normalize_out({}, idx)
        self.chan = ChannelOutput(self, out)
        self.monitor = AudioMonitor(self)
        self.stopping = False
        self.thread = threading.Thread(target=self._run, name=f"input{idx + 1}", daemon=True)
        self.watch = threading.Thread(target=self._watchdog, name=f"watch{idx + 1}", daemon=True)

    # -- public ------------------------------------------------------------
    def start(self):
        self.thread.start()
        self.watch.start()
        self.chan.start()

    def update(self, name, url):
        url = (url or "").strip()
        self.name = name or f"Channel {self.idx + 1}"
        if url != self.url:
            log.info("[%d] URL changed", self.idx + 1)
            self.url = url
            self._reset_buffer()
            self.chan.no_audio = False
            self.monitor.no_audio = False
            self.failed = False
            self.standby = False
            self.down_since = 0.0
            self.last_error = ""
            self.state = STATE_UNSET if not url else STATE_CONNECTING
            self._kill()
            self.wake.set()

    def retry(self):
        """Reconnect now (web UI "Retry"): leaves standby, cancels the wait for the next
        attempt and restarts an attempt that hasn't produced a picture yet."""
        if not self.url or self.stopping or self.state == STATE_LIVE:
            return False
        log.info("[%d] retry requested", self.idx + 1)
        self.failed = False
        self.standby = False
        self.down_since = 0.0
        self.state = STATE_CONNECTING
        self._manual = True
        if not self._got_frame:
            self._kill()
        self.wake.set()
        return True

    def restart_attempt(self):
        """Restart a running ffmpeg at once (its outputs changed); not counted as a failure."""
        p = self.proc
        if p and p.poll() is None:
            self._restart = True
            self._kill()

    def stop(self):
        self.stopping = True
        if self._ptsfeed is not None:
            self._ptsfeed.close()
        self._kill()
        self.wake.set()
        self.chan.end_attempt()

    def buffer_s(self):
        v = self.cfg_in.get("buffer_ms", self.app.cfg.get("input_buffer_ms", 1000))
        try:
            return max(0.0, min(MAX_BUFFER_MS / 1000.0, float(v or 0) / 1000.0))
        except (TypeError, ValueError):
            return 1.0

    def _reset_buffer(self):
        self.q.clear()
        self.frame = None
        with self._plock:
            self._vk, self._tpts0, self.shown_pts = 0, 0, None
            self._tpts.clear()
        self._prebuffering = True
        self._acc = 0.5
        self._depth = 0.0
        self._arr.clear()
        self._pb_t = None
        self.delay_s = 0.0
        self._lv.clear()

    def _push(self, tile, t):
        """A decoded tile arrived from ffmpeg at time t."""
        self._arr.append(t)
        if self._prebuffering and self._pb_t is None:
            self._pb_t = t
        item = (tile, self._vk)
        self._vk += 1
        if self.buffer_s() > 0:
            self.q.append(item)
            if len(self.q) > 600:               # safety cap (~12 s at 50 fps)
                self.q.popleft()
        else:
            self._show(item)

    def on_tile_pts(self, t):
        with self._plock:
            self._tpts.append(t)
            if len(self._tpts) > 1200:
                self._tpts.popleft()
                self._tpts0 += 1

    def _show(self, item):
        """Put a tile on screen and note its media time."""
        self.frame, k = item
        now = time.monotonic()
        with self._plock:
            i = k - self._tpts0
            if 0 <= i < len(self._tpts):
                t = self._tpts[i]
            elif self.shown_pts is not None:
                t = self.shown_pts + 1.0 / (self.src_fps or 25.0)
            else:
                t = None
            while self._tpts and self._tpts0 < k:
                self._tpts.popleft()
                self._tpts0 += 1
            self.shown_pts, self.shown_t = t, now

    def media_pos(self):
        """Media time (s, same clock as the monitor audio) of what the tile shows now, or
        None. Runs on with the clock between frames: up to 1 s while the buffer plays out
        normally (the compositor may take frames only a few times a second), otherwise up to
        1.5 frame durations (picture held: refilling, or no buffer and no new frame)."""
        with self._plock:
            if self.shown_pts is None or self.state != STATE_LIVE:
                return None
            fd = 1.0 / (self.src_fps or 25.0)
            cap = 1.0 if (not self._prebuffering and self.q) else 1.5 * fd
            return self.shown_pts + min(time.monotonic() - self.shown_t, cap)

    def play_fps(self):
        """Rate to play the buffer out at: the stream's nominal fps, unless the frames really
        arrive at a clearly different rate (measured over the last ~5 s)."""
        nominal = self.src_fps
        a = self._arr
        est = 0.0
        if len(a) >= 10:
            i = 0
            while a[-1] - a[i] > 5.0 and i < len(a) - 10:
                i += 1
            span = a[-1] - a[i]
            if span >= 1.0:
                est = (len(a) - 1 - i) / span
        if nominal and (not est or abs(est - nominal) / nominal < 0.1):
            return nominal
        return est or nominal or 25.0

    def playout(self, dt):
        """Called by the compositor every output frame: returns the tile to show now.

        Frames leave the buffer at the source frame rate, nudged by up to +-5% to keep the
        buffer near its target depth (absorbs clock drift without visible jumps). If the
        buffer runs dry the last picture is held until it has refilled."""
        b = self.buffer_s()
        if b != self._last_b:                      # buffer changed in the settings: apply now
            self._apply_buffer_change(self._last_b, b)
            self._last_b = b
        if b <= 0:
            self.delay_s = 0.0
            return self.frame
        fps = self.play_fps()
        target = max(1, int(round(b * fps)))
        q = self.q
        if self._prebuffering:
            # Start only after the buffer time has really passed since the first frame came
            # in: right after connecting ffmpeg delivers a backlog burst, which fills the
            # queue instantly but gives no real cushion. Then drop that backlog so the delay
            # is exactly the configured one.
            need = target
            waited = (self._arr[-1] - self._pb_t) if (self._arr and self._pb_t is not None) else 0.0
            if len(q) < need or waited < need / fps:
                return self.frame
            while len(q) > need:
                q.popleft()
            self._prebuffering, self._acc, self._depth = False, 0.5, float(len(q))
        if len(q) > 2 * target + 2:                 # far behind (e.g. a big burst): catch up
            while len(q) > target:
                q.popleft()
            self._depth = float(len(q))
        # Speed correction from the depth averaged over ~3 s, so the sawtooth of bursty
        # delivery doesn't wobble the rate (which would show as freeze+skip pairs).
        self._depth += (len(q) - self._depth) * min(1.0, dt / 3.0)
        adj = max(-0.05, min(0.05, 0.05 * (self._depth - target) / target))
        self._acc += dt * fps * (1.0 + adj)
        n = int(self._acc)
        self._acc -= n
        for _ in range(n):
            if not q:
                self._prebuffering = True
                self._pb_t = None
                self.underruns += 1
                break
            self._show(q.popleft())
        self.delay_s = len(q) / fps
        return self.frame

    def _apply_buffer_change(self, old, new):
        """Larger: hold the picture for the difference while the buffer fills (one short
        freeze). Smaller: skip ahead to the new depth at once. Off: show frames as they come."""
        if old is None:
            return
        log.info("[%d] buffer %d -> %d ms", self.idx + 1, int(old * 1000), int(new * 1000))
        if new <= 0:
            if self.q:
                self._show(self.q[-1])
            self.q.clear()
            return
        fps = self.play_fps()
        target = max(1, int(round(new * fps)))
        if new > old:
            self._prebuffering = True
            # count the time the frames already queued have been waiting as buffer time
            now = time.monotonic()
            self._pb_t = now - len(self.q) / fps if self.q else None
        else:
            while len(self.q) > target:
                self._show(self.q.popleft())
            self._depth = float(len(self.q))

    def meter_channels(self):
        """Meters asked for in the settings: 2 (channels 1-2, default) or 8 (all, up to 8)."""
        try:
            return MAX_METERS if int(self.cfg_in.get("meter_channels") or 2) > 2 else 2
        except (TypeError, ValueError):
            return 2

    def levels(self):
        """Peak dBFS per channel matching the picture currently shown; -inf when silent/stale.
        Two values, or one per channel of the source (up to 8) with all-channel meters."""
        n = 2 if self.meter_channels() == 2 else max(1, min(MAX_METERS, self.meter_n or 2))
        t = time.monotonic() - self.delay_s
        found = [None] * n                      # (timestamp, dB) per channel
        left = n
        for ts, ch, v in reversed(self._lv):
            if ch < n and ts <= t and found[ch] is None:
                found[ch] = (ts, v)
                left -= 1
                if not left:
                    break
        return [f[1] if f and t - f[0] < 0.6 else -math.inf for f in found]

    def status(self):
        now = time.monotonic()
        lv = self.levels() if self.state == STATE_LIVE else []
        return {
            "index": self.idx + 1,
            "name": self.name,
            "has_url": bool(self.url),
            "state": self.state,
            "info": self.info,
            "audio": self.audio_info if self.has_audio else ("no audio" if self.has_audio is False else ""),
            "has_audio": self.has_audio,
            "monitor": self.monitor.available(),
            "levels": [round(x, 1) if x > -100 else None for x in lv],
            "fps": round(self.measured_fps, 1),
            "buffer_ms": int(self.buffer_s() * 1000),
            "buffered_ms": int(self.delay_s * 1000),
            "underruns": self.underruns,
            "live_for": int(now - self.live_since) if self.state == STATE_LIVE else 0,
            "down_for": int(now - self.down_since)
            if self.state in (STATE_OFFLINE, STATE_STANDBY) and self.down_since else 0,
            "error": self.last_error,
            "attempts": self.attempts,
            "out": self.chan.status(),
        }

    # -- internals ---------------------------------------------------------
    def _kill(self):
        p = self.proc
        if p and p.poll() is None:
            try:
                p.kill()
            except Exception:
                pass

    def _cmd(self):
        L, cfg = self.app.layout, self.app.cfg
        vf = (f"scale={L.vid_w}:{L.vid_h}:force_original_aspect_ratio=decrease:flags=bilinear,"
              f"format=yuv420p,pad={L.vid_w}:{L.vid_h}:(ow-iw)/2:(oh-ih)/2,format=uyvy422")
        if self._ptsfeed is not None:
            self._ptsfeed.close()
        self._tatt += 1
        att = self._tatt
        self._ptsfeed = PtsFeed(self.on_tile_pts, lambda: att == self._tatt and not self.stopping)
        vf += "," + self._ptsfeed.vf()
        hw = str(cfg.get("hwaccel") or "").strip()
        # Few threads per input: ffmpeg's default (one per CPU core, for decoder AND filters)
        # costs 3-4x more CPU in thread overhead than it saves for a 1080p50 tile.
        th = int(cfg.get("decoder_threads") or 0)
        cmd = ([cfg["ffmpeg"], "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info",
                "-fflags", "+discardcorrupt"]
               + (["-filter_threads", "1", "-threads", str(th)] if th > 0 else [])
               + (["-hwaccel", hw] if hw else [])
               + (["-rtmp_buffer", str(int(self.buffer_s() * 1000))]
                  if self.url.lower().startswith("rtmp") and self.buffer_s() > 0 else [])
               + list(cfg.get("input_args") or []) + self.args
               + ["-i", self.url,
                  # output 1: scaled video as raw UYVY on stdout
                  "-map", "0:v:0", "-an", "-sn", "-dn",
                  "-vf", vf, "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "uyvy422",
                  "pipe:1"])
        if cfg.get("audio_meters", True):
            # output 2: peak levels of embedded channels 1-2 (or of every channel, up to 8),
            # printed to stderr. The video is stream-copied into the null muxer as well, so this
            # output always has a stream even when the source has no audio (ffmpeg would abort
            # otherwise).
            n = self.meter_channels()
            af = ("aformat=channel_layouts=stereo," if n == 2 else "") + (
                "asetnsamples=n=2048:p=0,astats=metadata=1:reset=1,"
                + ",".join(f"ametadata=mode=print:key=lavfi.astats.{c}.Peak_level"
                           for c in range(1, n + 1)))
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-af", af, "-f", "null", "-"]
        # output 3: small PCM copy of the audio for listening in the browser
        cmd += self.monitor.ffmpeg_args(bool(cfg.get("audio_monitor", True)))
        # outputs 4/5 (ingest): full picture + all audio to local sockets for NDI/OMT
        return cmd + self.chan.ffmpeg_args()

    def _stderr_reader(self, proc):
        in_output = False
        out_port = None
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            m = LEVEL_RE.search(line)
            if m:
                try:
                    v = float(m.group(2))
                except ValueError:
                    v = -math.inf
                ch = int(m.group(1)) - 1
                self.peak[ch] = v
                if ch >= self.meter_n:
                    self.meter_n = ch + 1
                self.audio_t = time.monotonic()
                self._lv.append((self.audio_t, ch, v))
                continue
            if "Parsed_ametadata" in line:      # "frame:N pts:..." headers
                continue
            if line.startswith("Output #"):
                in_output = True          # ignore our own output streams
                m = OUT_PORT_RE.search(line)
                out_port = int(m.group(1)) if m else None
            elif line.startswith("Stream mapping"):
                in_output, out_port = True, None
            elif line.startswith("Input #"):
                in_output, out_port = False, None
            if in_output and out_port:
                self.chan.on_output_line(out_port, line)
            if not in_output:
                m = VIDEO_RE.search(line)
                if m:
                    fps = FPS_RE.search(line)
                    if fps and 1.0 <= float(fps.group(1)) <= 120.0:
                        self.src_fps = float(fps.group(1))
                    self.info = f"{m.group(1)} {m.group(2)}x{m.group(3)}" + (
                        f"@{float(fps.group(1)):g}" if fps else "")
                    if self.has_audio is None:
                        self.has_audio = False   # until an audio stream line shows up
                m = AUDIO_RE.search(line)
                if m:
                    hz = int(m.group(2))
                    self.has_audio = True
                    self.audio_info = f"{m.group(1)} {hz / 1000:g}k {m.group(3).strip()}"
                    if not self.src_ach:          # first audio track: the one listened to
                        self.src_ach = layout_channels(m.group(3)) or 2
            low = line.lower()
            if any(k in low for k in ERROR_HINTS):
                self._lines.append(line[-200:])

    def _watchdog(self):
        while not self.stopping:
            time.sleep(0.5)
            now = time.monotonic()
            dt = now - self._count_t
            if dt >= 1.0:
                self.measured_fps = self._count / dt
                self._count, self._count_t = 0, now
            p = self.proc
            if not p or p.poll() is not None:
                continue
            ct, st = self.app.cfg["connect_timeout"], self.app.cfg["stall_timeout"]
            if self._got_frame and now - self.last_frame_t > st:
                log.warning("[%d] stalled, reconnecting", self.idx + 1)
                self._kill_reason = "stall"
                self._kill()
            elif not self._got_frame and now - self.started_t > ct:
                self._kill_reason = "timeout"
                self._kill()

    def _reason(self, was_live, rc):
        cfg = self.app.cfg
        if self._kill_reason == "stall":
            return f"Stream stalled (no video for {cfg['stall_timeout']:g}s)"
        found = classify(list(self._lines))
        if self._kill_reason == "timeout":
            return found or f"No stream (nothing received in {cfg['connect_timeout']:g}s)"
        if found:
            return found
        if was_live:
            return "Stream ended"
        if self._lines:
            return self._lines[-1][-120:]
        return f"ffmpeg exited (code {rc})"

    def _run(self):
        size = self.app.layout.video_bytes()
        shape = (self.app.layout.vid_h, self.app.layout.vid_w * 2)
        while not self.stopping:
            if not self.url:
                self.state = STATE_UNSET
                self.wake.wait()
                self.wake.clear()
                continue
            url = self.url
            # A feed that already failed keeps showing NO SIGNAL (or STANDBY) while we retry;
            # CONNECTING is only shown for the first attempt after start / URL change.
            self.state = (STATE_STANDBY if self.standby else
                          STATE_OFFLINE if self.failed else STATE_CONNECTING)
            self.info, self.audio_info, self.has_audio = "", "", None
            self.src_fps = 0.0
            self._reset_buffer()
            self.peak = [-math.inf] * MAX_METERS
            self.meter_n = 0
            self.src_ach = 0
            self._lines.clear()
            self._kill_reason = None
            self._got_frame = False
            self._manual = False
            self._restart = False
            self.started_t = time.monotonic()
            self.attempts += 1
            log.debug("[%d] connecting (attempt %d)", self.idx + 1, self.attempts)
            try:
                self.proc = subprocess.Popen(self._cmd(), stdin=subprocess.DEVNULL,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                             bufsize=size * 2)
            except Exception as e:
                self.last_error = f"Cannot start ffmpeg: {e}"
                log.error("[%d] %s", self.idx + 1, self.last_error)
                self._fail(False)
                continue
            proc = self.proc
            reader = threading.Thread(target=self._stderr_reader, args=(proc,), daemon=True)
            reader.start()
            was_live = False
            while not self.stopping and url == self.url:
                buf = proc.stdout.read(size)
                if not buf or len(buf) < size:
                    break
                self.last_frame_t = time.monotonic()
                self._push(np.frombuffer(buf, np.uint8).reshape(shape), self.last_frame_t)
                self._got_frame = True
                self._count += 1
                if self.state != STATE_LIVE:
                    self.state = STATE_LIVE
                    self.live_since = self.last_frame_t
                    self.failed = False
                    self.standby = False
                    self.down_since = 0.0
                    self.last_error = ""
                    was_live = True
                    log.info("[%d] LIVE %s %s", self.idx + 1, self.info, self.audio_info)
            self._kill()
            try:
                rc = proc.wait(timeout=5)
            except Exception:
                rc = None
            reader.join(timeout=1)       # make sure all stderr lines are in before classifying
            self.chan.end_attempt()
            self.monitor.end_attempt()
            if self.stopping:
                break
            if self._restart:            # output settings changed: start again at once
                self._restart = False
                continue
            if url != self.url:          # changed by the web UI; reconnect at once
                continue
            if ((self.chan.mapped_audio or self.monitor.mapped) and self.has_audio is False
                    and not was_live
                    and any("does not contain any stream" in ln.lower() for ln in self._lines)):
                # the source has no audio, so ffmpeg refused the empty audio output(s)
                if self.chan.mapped_audio:
                    log.info("[%d] source has no audio - its network output sends silence",
                             self.idx + 1)
                self.chan.no_audio = self.monitor.no_audio = True
                continue
            if self._manual and not was_live:   # "Retry now" killed this attempt: start over
                self._manual = False
                self.wake.clear()
                continue
            self.last_error = redact(self._reason(was_live, rc), url)
            if was_live or not self.failed:
                log.info("[%d] %s: %s", self.idx + 1, "signal lost" if was_live else "no signal",
                         self.last_error)
            self._fail(was_live)

    def _fail(self, was_live):
        now = time.monotonic()
        self.chan.no_audio = self.monitor.no_audio = False   # probe again on the next connect
        if was_live or not self.failed or not self.down_since:
            self.down_since = now
        self.failed = True
        self._reset_buffer()
        cfg = self.app.cfg
        after = float(cfg.get("standby_after") or 0)
        if not self.standby and after > 0 and now - self.down_since >= after:
            self.standby = True
            log.info("[%d] no stream for %s - standby", self.idx + 1, fmt_dur(now - self.down_since))
        self.state = STATE_STANDBY if self.standby else STATE_OFFLINE
        if self.standby:
            # keep checking on our own (never stop), so a channel wakes up by itself when
            # someone starts streaming to it
            delay = max(5.0, float(cfg.get("standby_retry") or 60))
        elif was_live:
            delay = cfg.get("reconnect_delay_after_drop", 2.0)
        else:
            delay = cfg["reconnect_delay"]
        self.wake.wait(delay)
        self.wake.clear()


# ----------------------------------------------------------------------------
# Output sinks
# ----------------------------------------------------------------------------

def _load_lib(explicit, env_dir, names, what):
    cands = []
    if explicit:
        cands.append(explicit)
    dirs = []
    if env_dir and os.environ.get(env_dir):
        dirs.append(os.environ[env_dir])
    dirs.append(APP_DIR)
    if not IS_WIN:
        dirs += ["/usr/local/lib", "/usr/lib"]
    cands += [os.path.join(d, n) for d in dirs for n in names]
    cands += names
    for c in cands:
        if os.path.isabs(c) and not os.path.exists(c):
            continue
        try:
            if IS_WIN and os.path.isabs(c):
                os.add_dll_directory(os.path.dirname(c))   # so e.g. libvmx.dll next to libomt.dll loads
            return ctypes.CDLL(c)
        except OSError:
            pass
    if not IS_WIN:
        fix = f"run install.sh --{what.lower()}"
    elif what == "OMT":
        fix = "put libomt.dll and libvmx.dll next to the program"
    else:
        fix = "install the NDI 6 Runtime (or NDI Tools)"
    raise RuntimeError(f"cannot load the {what} library ({', '.join(names)}); "
                       f"set output.{what.lower()}_lib or {fix}")


FOURCC_UYVY = 0x59565955   # 'U','Y','V','Y'
FOURCC_FPA1 = 0x31415046   # OMT: 32 bit float planar audio
NDI_TC_SYNTH = 0x7fffffffffffffff
_LIBS = {}
_LIBS_LOCK = threading.Lock()


def ndi_lib(ocfg):
    """The NDI runtime, loaded and initialised once for all senders."""
    with _LIBS_LOCK:
        lib = _LIBS.get("ndi")
        if lib is None:
            lib = _load_lib(ocfg.get("ndi_lib"), "NDI_RUNTIME_DIR_V6",
                            ["Processing.NDI.Lib.x64.dll"] if IS_WIN else ["libndi.so.6", "libndi.so"],
                            "NDI")
            lib.NDIlib_initialize.restype = ctypes.c_bool
            lib.NDIlib_send_create.restype = ctypes.c_void_p
            lib.NDIlib_send_create.argtypes = [ctypes.POINTER(NDISink.SendCreate)]
            lib.NDIlib_send_send_video_async_v2.restype = None
            lib.NDIlib_send_send_video_async_v2.argtypes = [ctypes.c_void_p, ctypes.POINTER(NDISink.VideoFrame)]
            lib.NDIlib_send_send_audio_v2.restype = None
            lib.NDIlib_send_send_audio_v2.argtypes = [ctypes.c_void_p, ctypes.POINTER(NDISink.AudioFrame)]
            lib.NDIlib_send_get_no_connections.restype = ctypes.c_int
            lib.NDIlib_send_get_no_connections.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            lib.NDIlib_send_destroy.argtypes = [ctypes.c_void_p]
            if not lib.NDIlib_initialize():
                raise RuntimeError("NDIlib_initialize failed (CPU not supported?)")
            _LIBS["ndi"] = lib
        return lib


def omt_lib(ocfg):
    with _LIBS_LOCK:
        lib = _LIBS.get("omt")
        if lib is None:
            lib = _load_lib(ocfg.get("omt_lib"), None,
                            ["libomt.dll"] if IS_WIN else ["libomt.so"], "OMT")
            lib.omt_send_create.restype = ctypes.c_void_p
            lib.omt_send_create.argtypes = [ctypes.c_char_p, ctypes.c_int]
            lib.omt_send.restype = ctypes.c_int
            lib.omt_send.argtypes = [ctypes.c_void_p, ctypes.POINTER(OMTSink.MediaFrame)]
            lib.omt_send_connections.restype = ctypes.c_int
            lib.omt_send_connections.argtypes = [ctypes.c_void_p]
            lib.omt_send_destroy.argtypes = [ctypes.c_void_p]
            try:
                lib.omt_send_getaddress.restype = ctypes.c_int
                lib.omt_send_getaddress.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
            except AttributeError:
                pass
            _LIBS["omt"] = lib
            _LIBS["omt_mdns"] = mdns = avahi_available()
            if mdns is False:
                log.info("OMT: no avahi-daemon reachable - the program announces its OMT sources "
                         "on the network itself (built-in mDNS)")
            elif mdns:
                log.info("OMT: sources are announced on the network via avahi (mDNS)")
        return lib


def avahi_available():
    """Linux: True if an avahi-daemon is reachable (OMT announces its sources via mDNS),
    False if not. None on other systems (they have their own discovery)."""
    if IS_WIN or sys.platform == "darwin":
        return None
    try:
        common = ctypes.CDLL("libavahi-common.so.3")
        client = ctypes.CDLL("libavahi-client.so.3")
        cbtype = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p)
        cb = cbtype(lambda *a: None)
        common.avahi_simple_poll_new.restype = ctypes.c_void_p
        common.avahi_simple_poll_get.restype = ctypes.c_void_p
        common.avahi_simple_poll_get.argtypes = [ctypes.c_void_p]
        common.avahi_simple_poll_free.argtypes = [ctypes.c_void_p]
        client.avahi_client_new.restype = ctypes.c_void_p
        client.avahi_client_new.argtypes = [ctypes.c_void_p, ctypes.c_int, cbtype, ctypes.c_void_p,
                                            ctypes.POINTER(ctypes.c_int)]
        client.avahi_client_free.argtypes = [ctypes.c_void_p]
        sp = common.avahi_simple_poll_new()
        if not sp:
            return False
        err = ctypes.c_int()
        c = client.avahi_client_new(common.avahi_simple_poll_get(sp), 0, cb, None, ctypes.byref(err))
        if c:
            client.avahi_client_free(c)
        common.avahi_simple_poll_free(sp)
        return bool(c)
    except (OSError, AttributeError):
        return False


_OMT_CREATE_LOCK = threading.Lock()


def _own_listen_ports():
    """TCP ports this process is listening on (Linux /proc; empty set elsewhere)."""
    try:
        inodes = set()
        for fd in os.listdir("/proc/self/fd"):
            try:
                t = os.readlink("/proc/self/fd/" + fd)
            except OSError:
                continue
            if t.startswith("socket:["):
                inodes.add(t[8:-1])
        ports = set()
        for f in ("/proc/self/net/tcp", "/proc/self/net/tcp6"):
            try:
                with open(f) as fh:
                    next(fh, None)
                    for line in fh:
                        c = line.split()
                        if len(c) > 9 and c[3] == "0A" and c[9] in inodes:   # 0A = LISTEN
                            ports.add(int(c[1].rsplit(":", 1)[1], 16))
            except OSError:
                pass
        return ports
    except OSError:
        return set()


def omt_send_create(lib, name, quality):
    """omt_send_create + the TCP port the sender listens on (0 if unknown). libomt has no
    call for the port, and receivers need it to connect by address when there is no mDNS."""
    with _OMT_CREATE_LOCK:
        before = _own_listen_ports()
        inst = lib.omt_send_create(name.encode(), quality)
        new = sorted(_own_listen_ports() - before) if inst else []
    return inst, (new[0] if new else 0)


def omt_address(lib, inst):
    try:
        buf = ctypes.create_string_buffer(1024)
        n = lib.omt_send_getaddress(inst, buf, 1024)
        return buf.value.decode("utf-8", "replace") if n else ""
    except Exception:
        return ""


def lan_interfaces():
    """[(name, IPv4)] of this machine's network interfaces, without loopback and container /
    VPN bridges. Linux only (falls back to the outgoing address elsewhere)."""
    out = []
    try:
        import fcntl
        for _, name in socket.if_nameindex():
            if name == "lo" or name.startswith(("docker", "veth", "br-", "virbr", "cni", "flannel",
                                                "cali", "tun", "tap", "wg", "zt", "tailscale")):
                continue
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                r = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", name[:15].encode()))  # SIOCGIFADDR
                out.append((name, socket.inet_ntoa(r[20:24])))
            except OSError:
                pass
            finally:
                s.close()
    except (ImportError, OSError, AttributeError):
        pass
    return out or [("", primary_ip())]


_BRIDGE = []


def docker_bridge_network():
    """True when running in a Docker container on its own (bridge) network, where neither
    mDNS discovery nor the OMT/NDI ports reach the LAN. (Host network: the container sees the
    host's interfaces, incl. docker0.)"""
    if not _BRIDGE:
        r = False
        if os.environ.get("MV_HOST_NETWORK") != "1" and os.path.exists("/.dockerenv"):
            try:
                names = {n for _, n in socket.if_nameindex()}
                r = names <= {"lo", "eth0"}
            except OSError:
                pass
        _BRIDGE.append(r)
    return _BRIDGE[0]


class MdnsResponder:
    """Minimal mDNS / DNS-SD responder (RFC 6762/6763) that announces OMT sources on the LAN.

    libomt on Linux announces its sources through an avahi-daemon. Where none is reachable (a
    server or container without avahi) the sources would be invisible to vMix, which finds
    OMT sources only by discovery, so this announces them instead: PTR _omt._tcp.local ->
    "HOST (Name)", SRV -> <host>-mv.local:port, an empty TXT and the host's A record per
    network interface. Answers queries, announces new sources and says goodbye (TTL 0) when
    a source goes away."""
    GROUP, PORT = "224.0.0.251", 5353
    SERVICE = ("_omt", "_tcp", "local")
    ENUM = ("_services", "_dns-sd", "_udp", "local")
    TTL_PTR, TTL = 4500, 120

    def __init__(self):
        self.services = {}                    # instance name -> port
        self.lock = threading.Lock()
        self.sock = None
        self.ifaces = []
        host = re.sub(r"[^a-z0-9-]", "-", socket.gethostname().split(".")[0].lower()) or "multiview"
        self.host = (host[:50] + "-mv", "local")
        self.error = ""

    # -- public ---------------------------------------------------------------
    def register(self, instance, port):
        if not instance or not port:
            return
        if not self._start():
            return
        with self.lock:
            self.services[instance] = port
        log.info("mDNS: announcing OMT source %r on port %d (%s)", instance, port,
                 ", ".join(ip for _, ip in self.ifaces))
        self._announce([instance], self.TTL_PTR, self.TTL)
        threading.Timer(1.0, self._announce, args=([instance], self.TTL_PTR, self.TTL)).start()

    def unregister(self, instance):
        with self.lock:
            port = self.services.pop(instance, None)
        if port and self.sock:
            self._announce([instance], 0, 0, ports={instance: port})      # goodbye

    def status(self):
        return {"running": self.sock is not None, "error": self.error,
                "interfaces": [ip for _, ip in self.ifaces], "sources": sorted(self.services)}

    # -- socket -----------------------------------------------------------------
    def _start(self):
        with self.lock:
            if self.sock is not None:
                return True
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if hasattr(socket, "SO_REUSEPORT"):
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                    except OSError:
                        pass
                s.bind(("", self.PORT))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
                self.ifaces = lan_interfaces()
                joined = []
                for name, ip in self.ifaces:
                    try:
                        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                     socket.inet_aton(self.GROUP) + socket.inet_aton(ip))
                        joined.append((name, ip))
                    except OSError as e:
                        log.warning("mDNS: cannot join on %s (%s): %s", name or ip, ip, e)
                if not joined:
                    raise OSError("no network interface to announce on")
                self.ifaces = joined
                s.settimeout(1.0)
                self.sock = s
                self.error = ""
            except OSError as e:
                self.error = f"mDNS announcing not possible: {e}"
                log.warning("%s - OMT sources have to be added by address", self.error)
                return False
        threading.Thread(target=self._run, name="mdns", daemon=True).start()
        return True

    def _run(self):
        while True:
            s = self.sock
            if s is None:
                return
            try:
                data, src = s.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                self._handle(data, src)
            except Exception as e:              # malformed packets must never stop us
                log.debug("mDNS: bad packet from %s: %s", src, e)

    # -- DNS encoding -----------------------------------------------------------
    @staticmethod
    def _name(labels):
        out = b""
        for lab in labels:
            b = lab.encode("utf-8")[:63]
            out += bytes([len(b)]) + b
        return out + b"\0"

    @staticmethod
    def _rr(labels, rtype, ttl, rdata, flush=False):
        return (MdnsResponder._name(labels)
                + struct.pack("!HHIH", rtype, (0x8001 if flush else 1), ttl, len(rdata)) + rdata)

    @staticmethod
    def _read_name(data, off):
        labels, jumps, end = [], 0, None
        while True:
            n = data[off]
            if n == 0:
                off += 1
                break
            if n & 0xC0 == 0xC0:                    # compression pointer
                if end is None:
                    end = off + 2
                off = ((n & 0x3F) << 8) | data[off + 1]
                jumps += 1
                if jumps > 20:
                    raise ValueError("name loop")
                continue
            labels.append(data[off + 1:off + 1 + n].decode("utf-8", "replace"))
            off += 1 + n
        return tuple(labels), (end if end is not None else off)

    def _records(self, instances, ttl_ptr, ttl, ip, ports=None):
        """(answers, additionals) for the given instances, with this interface's address."""
        ports = ports or self.services
        ans, add = [], []
        for inst in instances:
            port = ports.get(inst)
            if not port:
                continue
            full = (inst,) + self.SERVICE
            ans.append(self._rr(self.SERVICE, 12, ttl_ptr, self._name(full)))
            add.append(self._rr(full, 33, ttl, struct.pack("!HHH", 0, 0, port) + self._name(self.host), True))
            add.append(self._rr(full, 16, ttl, b"\0", True))
        if instances:
            add.append(self._rr(self.host, 1, ttl, socket.inet_aton(ip), True))
        return ans, add

    @staticmethod
    def _message(answers, additionals, qid=0, questions=b"", qcount=0):
        return (struct.pack("!HHHHHH", qid, 0x8400, qcount, len(answers), 0, len(additionals))
                + questions + b"".join(answers) + b"".join(additionals))

    def _send_all(self, build):
        """Send a multicast message out of every interface, built for that interface's IP."""
        s = self.sock
        if s is None:
            return
        for _, ip in self.ifaces:
            msg = build(ip)
            if not msg:
                continue
            try:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.sendto(msg, (self.GROUP, self.PORT))
            except OSError as e:
                log.debug("mDNS: send on %s failed: %s", ip, e)

    def _announce(self, instances, ttl_ptr, ttl, ports=None):
        def build(ip):
            ans, add = self._records(instances, ttl_ptr, ttl, ip, ports)
            # announcements carry everything as answers
            return self._message(ans + add, []) if ans else b""
        self._send_all(build)

    def _handle(self, data, src):
        if len(data) < 12:
            return
        qid, flags, qd = struct.unpack("!HHH", data[:6])
        if flags & 0x8000:                          # a response, not a query
            return
        off, wanted, qbytes = 12, [], b""
        for _ in range(qd):
            start = off
            labels, off = self._read_name(data, off)
            qtype, qclass = struct.unpack("!HH", data[off:off + 4])
            off += 4
            wanted.append((tuple(x.lower() for x in labels), labels, qtype))
            qbytes += data[start:off] if not (data[start] & 0xC0) else b""
        with self.lock:
            services = dict(self.services)
        if not services:
            return
        lower = {i.lower(): i for i in services}
        instances, enum, host = set(), False, False
        for low, labels, qtype in wanted:
            if low == self.SERVICE and qtype in (12, 255):
                instances.update(services)
            elif low == self.ENUM and qtype in (12, 255):
                enum = True
            elif len(low) == 4 and low[1:] == self.SERVICE and qtype in (33, 16, 255):
                if low[0] in lower:
                    instances.add(lower[low[0]])
            elif low == self.host and qtype in (1, 255):
                host = True
        if not (instances or enum or host):
            return
        legacy = src[1] != self.PORT               # one-shot querier: unicast reply, its id
        ttl_cap = 10 if legacy else None

        def build(ip):
            ans, add = self._records(sorted(instances), ttl_cap or self.TTL_PTR,
                                     ttl_cap or self.TTL, ip, services)
            if enum:
                ans.append(self._rr(self.ENUM, 12, ttl_cap or self.TTL_PTR, self._name(self.SERVICE)))
            if host and not instances:
                ans.append(self._rr(self.host, 1, ttl_cap or self.TTL, socket.inet_aton(ip), True))
            if not ans:
                return b""
            if legacy:
                return self._message(ans, add, qid, qbytes, qd if qbytes else 0)
            return self._message(ans, add)

        if legacy:
            ip = primary_ip()
            for _, i in self.ifaces:                 # answer with the address in the asker's net
                if i.rsplit(".", 1)[0] == src[0].rsplit(".", 1)[0]:
                    ip = i
            try:
                self.sock.sendto(build(ip), src)
            except OSError:
                pass
        else:
            self._send_all(build)


MDNS = MdnsResponder()


def omt_announce(address, port):
    """Announce an OMT source ourselves when libomt can't (no avahi-daemon reachable)."""
    if _LIBS.get("omt_mdns") is False and address and port:
        MDNS.register(address, port)


def omt_unannounce(address):
    if address:
        MDNS.unregister(address)


class NDISink:
    """In-process NDI sender via the NDI 6 runtime (libndi.so.6)."""

    class SendCreate(ctypes.Structure):
        _fields_ = [("p_ndi_name", ctypes.c_char_p), ("p_groups", ctypes.c_char_p),
                    ("clock_video", ctypes.c_bool), ("clock_audio", ctypes.c_bool)]

    class VideoFrame(ctypes.Structure):
        _fields_ = [("xres", ctypes.c_int), ("yres", ctypes.c_int), ("FourCC", ctypes.c_int),
                    ("frame_rate_N", ctypes.c_int), ("frame_rate_D", ctypes.c_int),
                    ("picture_aspect_ratio", ctypes.c_float), ("frame_format_type", ctypes.c_int),
                    ("timecode", ctypes.c_int64), ("p_data", ctypes.c_void_p),
                    ("line_stride_in_bytes", ctypes.c_int), ("p_metadata", ctypes.c_char_p),
                    ("timestamp", ctypes.c_int64)]

    class AudioFrame(ctypes.Structure):           # NDIlib_audio_frame_v2 (float planar)
        _fields_ = [("sample_rate", ctypes.c_int), ("no_channels", ctypes.c_int),
                    ("no_samples", ctypes.c_int), ("timecode", ctypes.c_int64),
                    ("p_data", ctypes.c_void_p), ("channel_stride_in_bytes", ctypes.c_int),
                    ("p_metadata", ctypes.c_char_p), ("timestamp", ctypes.c_int64)]

    def __init__(self, ocfg):
        self.ocfg = ocfg
        self.lib = None
        self.inst = None

    def open(self):
        if self.lib is None:
            self.lib = ndi_lib(self.ocfg)
        groups = self.ocfg.get("ndi_groups") or None
        self._create = self.SendCreate(self.ocfg["name"].encode(),
                                       groups.encode() if groups else None, False, False)
        self.inst = self.lib.NDIlib_send_create(ctypes.byref(self._create))
        if not self.inst:
            raise RuntimeError("NDIlib_send_create failed")
        w, h, fps = self.ocfg["width"], self.ocfg["height"], self.ocfg["fps"]
        n, d = (int(round(fps * 1000)), 1000) if fps != int(fps) else (int(fps), 1)
        self.vf = self.VideoFrame(w, h, FOURCC_UYVY, n, d, w / h, 1,   # 1 = progressive
                                  0x7fffffffffffffff, None, w * 2, None, 0)
        log.info("NDI source %r created", self.ocfg["name"])

    def send(self, frame):
        # Async send: NDI compresses this frame in the background while we prepare the next.
        # The buffer must stay valid until the next call, so keep a reference to it.
        self.vf.p_data = frame.ctypes.data
        self.lib.NDIlib_send_send_video_async_v2(self.inst, ctypes.byref(self.vf))
        self._inflight = frame

    def connections(self):
        if self.inst:
            return self.lib.NDIlib_send_get_no_connections(self.inst, 0)
        return None

    def close(self):
        if self.inst:
            self.lib.NDIlib_send_send_video_async_v2(self.inst, None)   # flush, release buffer
            self.lib.NDIlib_send_destroy(self.inst)
            self.inst = None
            self._inflight = None

    def kill(self):
        pass


class OMTSink:
    """In-process OMT sender via libomt.so (Open Media Transport, MIT licence)."""

    class MediaFrame(ctypes.Structure):
        _fields_ = [("Type", ctypes.c_int), ("Timestamp", ctypes.c_int64), ("Codec", ctypes.c_int),
                    ("Width", ctypes.c_int), ("Height", ctypes.c_int), ("Stride", ctypes.c_int),
                    ("Flags", ctypes.c_int), ("FrameRateN", ctypes.c_int),
                    ("FrameRateD", ctypes.c_int), ("AspectRatio", ctypes.c_float),
                    ("ColorSpace", ctypes.c_int), ("SampleRate", ctypes.c_int),
                    ("Channels", ctypes.c_int), ("SamplesPerChannel", ctypes.c_int),
                    ("Data", ctypes.c_void_p), ("DataLength", ctypes.c_int),
                    ("CompressedData", ctypes.c_void_p), ("CompressedLength", ctypes.c_int),
                    ("FrameMetadata", ctypes.c_void_p), ("FrameMetadataLength", ctypes.c_int)]

    QUALITY = {"default": 0, "low": 1, "medium": 50, "high": 100}

    def __init__(self, ocfg):
        self.ocfg = ocfg
        self.lib = None
        self.inst = None
        self.n = 0
        self.port = 0

    def open(self):
        if self.lib is None:
            self.lib = omt_lib(self.ocfg)
        q = self.QUALITY.get(str(self.ocfg.get("omt_quality", "default")).lower(), 0)
        self.inst, self.port = omt_send_create(self.lib, self.ocfg["name"], q)
        if not self.inst:
            raise RuntimeError("omt_send_create failed")
        w, h, fps = self.ocfg["width"], self.ocfg["height"], self.ocfg["fps"]
        n, d = (int(round(fps * 1000)), 1000) if fps != int(fps) else (int(fps), 1)
        self.fr = self.MediaFrame()
        self.fr.Type, self.fr.Codec = 2, FOURCC_UYVY            # Video, UYVY
        self.fr.Width, self.fr.Height, self.fr.Stride = w, h, w * 2
        self.fr.FrameRateN, self.fr.FrameRateD = n, d
        self.fr.AspectRatio, self.fr.ColorSpace = w / h, 709
        self.fr.DataLength = w * h * 2
        self.tick = 10_000_000 * d / n                         # OMT timestamps: 100 ns units
        self.address = omt_address(self.lib, self.inst)
        log.info("OMT source %r created %s%s", self.ocfg["name"], self.address,
                 f", port {self.port}" if self.port else "")
        omt_announce(self.address, self.port)

    def send(self, frame):
        self.fr.Data = frame.ctypes.data
        self.fr.Timestamp = int(self.n * self.tick)
        self.n += 1
        self.lib.omt_send(self.inst, ctypes.byref(self.fr))

    def connections(self):
        return self.lib.omt_send_connections(self.inst) if self.inst else None

    def close(self):
        omt_unannounce(getattr(self, "address", ""))
        if self.inst:
            self.lib.omt_send_destroy(self.inst)
            self.inst = None

    def kill(self):
        pass


class PipeSink:
    """Raw UYVY frames into a child process's stdin."""

    def __init__(self, cmd):
        self.cmd = cmd
        self.proc = None

    def open(self):
        log.info("starting output: %s", " ".join(self.cmd))
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE)

    def send(self, frame):
        if self.proc.poll() is not None:
            raise RuntimeError(f"output process exited (code {self.proc.returncode})")
        self.proc.stdin.write(frame.data)

    def connections(self):
        return None

    def kill(self):
        p = self.proc
        if p and p.poll() is None:
            p.kill()

    def close(self):
        p, self.proc = self.proc, None
        if p:
            try:
                p.stdin.close()
            except Exception:
                pass
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except Exception:
                    p.kill()


def make_sink(ocfg):
    if not ocfg.get("enabled", True):
        return None
    t = (ocfg.get("type") or "ndi").lower()
    w, h, fps, name = ocfg["width"], ocfg["height"], ocfg["fps"], ocfg["name"]
    if t == "ndi":
        return NDISink(ocfg)
    if t == "omt":
        return OMTSink(ocfg)
    if t == "ndi-gst":
        return PipeSink(["gst-launch-1.0", "-q",
                         "fdsrc", "fd=0", f"blocksize={w * h * 2}", "!",
                         "rawvideoparse", f"width={w}", f"height={h}", "format=uyvy",
                         f"framerate={fps}/1", "!",
                         "queue", "max-size-buffers=3", "leaky=downstream", "!",
                         "ndisink", f"ndi-name={name}", "sync=false"])
    if t == "omt-ffmpeg":
        return PipeSink([ocfg.get("omt_ffmpeg") or "ffmpeg", "-hide_banner", "-loglevel", "warning",
                         "-f", "rawvideo", "-pix_fmt", "uyvy422", "-s", f"{w}x{h}", "-r", str(fps),
                         "-i", "pipe:0", "-f", "libomt", name])
    if t == "custom":
        cmd = ocfg.get("command")
        if not cmd:
            raise SystemExit("output.type=custom needs output.command")
        return PipeSink([str(c).format(width=w, height=h, fps=fps, name=name) for c in cmd])
    if t == "null":
        return None
    raise SystemExit(f"Unknown output.type {t!r}")


class Output:
    """Sends frames from its own thread so a slow or hung sink can never stall the
    compositor: if the sink is busy the newest frame replaces the waiting one."""

    def __init__(self, sink, kind):
        self.type = kind
        self.sink = sink
        self.ok = self.sink is None
        self.error = ""
        self.sent = 0
        self.dropped = 0
        self.conns = None
        self._pending = None
        self._cv = threading.Condition()
        self._busy_since = 0.0
        self._stop = False
        self._thread = None
        if self.sink is not None:
            self._thread = threading.Thread(target=self._run, name=f"output-{kind}", daemon=True)
            self._thread.start()

    @property
    def active(self):
        return self.sink is not None and not self._stop

    def write(self, f):
        """f must be a frame the caller won't modify any more (it is sent asynchronously)."""
        if not self.active:
            return
        with self._cv:
            if self._pending is not None:
                self.dropped += 1
            self._pending = f
            self._cv.notify()
        b = self._busy_since
        if b and time.monotonic() - b > 3.0:          # sink hung for 3 s: kill it
            log.error("%s stuck, restarting it", self.type)
            self._busy_since = 0.0
            try:
                self.sink.kill()
            except Exception:
                pass

    def _run(self):
        try:
            self._loop()
        finally:
            try:
                self.sink.close()
            except Exception:
                pass

    def _loop(self):
        opened = False
        next_try = 0.0
        backoff = 5.0
        n_conn_t = 0.0
        while not self._stop:
            with self._cv:
                while self._pending is None and not self._stop:
                    self._cv.wait(0.5)
                f, self._pending = self._pending, None
            if f is None:
                continue
            now = time.monotonic()
            if not opened:
                if now < next_try:
                    continue
                try:
                    self.sink.open()
                    opened, self.ok, self.error = True, True, ""
                    backoff = 5.0
                except FileNotFoundError as e:
                    self.ok, self.error = False, f"program not found: {e.filename}"
                    log.error("%s: %s - disabled", self.type, self.error)
                    self._stop = True
                    return
                except Exception as e:
                    self.ok, self.error = False, str(e)
                    log.error("cannot start %s output: %s (retry in %ds)", self.type, e, backoff)
                    next_try = now + backoff
                    backoff = min(60.0, backoff * 2)
                    continue
            try:
                self._busy_since = time.monotonic()
                self.sink.send(f)
                self._busy_since = 0.0
                self.sent += 1
            except Exception as e:
                self._busy_since = 0.0
                self.ok, self.error = False, str(e) or e.__class__.__name__
                log.error("%s output failed: %s - restarting in 3 s", self.type, self.error)
                try:
                    self.sink.close()
                except Exception:
                    pass
                opened, next_try = False, time.monotonic() + 3
                continue
            if now - n_conn_t > 1.0:
                n_conn_t = now
                try:
                    self.conns = self.sink.connections()
                except Exception:
                    self.conns = None

    def stop(self):
        self._stop = True
        with self._cv:
            self._cv.notify()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=3)
            if t.is_alive():                    # stuck in a send: force it
                try:
                    self.sink.kill()
                    self.sink.close()
                except Exception:
                    pass


# ----------------------------------------------------------------------------
# Per-channel network outputs (ingest)
# ----------------------------------------------------------------------------

FORMAT_PRESETS = ["source", "1080p50", "1080p25", "1080i50", "1080p59.94", "1080p29.97",
                  "1080i59.94", "720p50", "720p59.94", "720p25"]
FORMAT_RE = re.compile(r"^(?:(\d{3,4})x)?(\d{3,4})([pi])(\d{1,3}(?:\.\d{1,3})?)$")
OUT_PORT_RE = re.compile(r"to 'tcp://127\.0\.0\.1:(\d+)")
FIELD_ORDER_RE = re.compile(r"(top|bottom)( coded)? first")
LAYOUT_CHANNELS = {"mono": 1, "stereo": 2, "downmix": 2, "2.1": 3, "3.0": 3, "3.0(back)": 3,
                   "4.0": 4, "quad": 4, "quad(side)": 4, "3.1": 4, "5.0": 5, "5.0(side)": 5,
                   "4.1": 5, "5.1": 6, "5.1(side)": 6, "6.0": 6, "6.0(front)": 6, "hexagonal": 6,
                   "6.1": 7, "6.1(back)": 7, "6.1(front)": 7, "7.0": 7, "7.0(front)": 7,
                   "7.1": 8, "7.1(wide)": 8, "7.1(wide-side)": 8, "octagonal": 8,
                   "hexadecagonal": 16, "22.2": 24}


def layout_channels(text):
    t = (text or "").strip().lower()
    m = re.match(r"(\d+) channels", t)
    return int(m.group(1)) if m else LAYOUT_CHANNELS.get(t, 0)


def parse_format(fmt):
    """'source' -> None (send as received); '1080i50', '1080p25', '1280x720p50' ->
    (width, height, interlaced, frames per second). For interlaced formats the number is the
    field rate, as usual in broadcast: 1080i50 = 25 interlaced frames a second."""
    f = (fmt or "source").strip().lower()
    if f in ("", "source"):
        return None
    m = FORMAT_RE.match(f)
    if not m:
        raise ValueError(f"Unknown format {fmt!r} (use source, 1080p50, 1080i50, 1280x720p25 ...)")
    h = int(m.group(2))
    w = int(m.group(1)) if m.group(1) else even(h * 16 / 9)
    inter = m.group(3) == "i"
    rate = float(m.group(4))
    fps = rate / 2 if inter else rate
    if not (16 <= w <= 4096 and 16 <= h <= 2160 and 1 <= fps <= 120):
        raise ValueError(f"Format {fmt!r} is out of range")
    return even(w), even(h), inter, fps


def fps_ratio(fps):
    for n, d in ((24000, 1001), (30000, 1001), (60000, 1001), (120000, 1001)):
        if abs(fps - n / d) < 0.005:
            return n, d
    if abs(fps - round(fps)) < 0.005:
        return int(round(fps)), 1
    return int(round(fps * 1000)), 1000


PTS_TIME_RE = re.compile(rb"pts_time:(-?[0-9.]+(?:e[-+]?[0-9]+)?)")


class PtsFeed:
    """Timestamp of every frame of one ffmpeg output, from the metadata filter printing to
    its own local TCP socket. (Not from showinfo on stderr: ffmpeg 7 runs filter graphs in
    parallel threads and their multi-part log lines get mixed up.)"""

    def __init__(self, cb, alive):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        s.settimeout(0.5)
        self.sock, self.cb, self.alive = s, cb, alive
        threading.Thread(target=self._run, daemon=True, name="pts").start()

    def vf(self):
        """Filters to append to the output's -vf (no effect on the picture)."""
        port = self.sock.getsockname()[1]
        return ("metadata=mode=add:key=mvts:value=1,metadata=mode=print:key=mvts:direct=1:"
                f"file=tcp\\\\://127.0.0.1\\\\:{port}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _run(self):
        conn = None
        while conn is None:
            if not self.alive():
                return
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
        conn.settimeout(None)
        buf = b""
        try:
            while True:
                d = conn.recv(4096)
                if not d or not self.alive():
                    return
                buf += d
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    m = PTS_TIME_RE.search(line)
                    if m:
                        self.cb(float(m.group(1)))
        except OSError:
            pass
        finally:
            conn.close()


def chan_vf(preset):
    """ffmpeg filters for a channel output: nothing but the pixel format for 'source',
    else deinterlace (only interlaced input) -> scale/pad -> frame rate -> interlace."""
    if preset is None:
        return "format=uyvy422"
    w, h, inter, fps = preset
    n, d = fps_ratio(fps * 2 if inter else fps)
    vf = (f"yadif=mode=send_field:deint=interlaced,"
          f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
          f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={n}/{d}")
    if inter:
        vf += ",interlace=scan=tff:lowpass=complex"
    return vf + ",format=uyvy422"


# largest buffer the settings allow (multiview and ingest output). Memory: a second of buffer
# holds ~50 MB per multiview tile and ~200 MB per 1080p50 ingest output.
MAX_BUFFER_MS = 3000


def normalize_out(o, idx):
    """Validate one channel's output settings -> {type, name, format, buffer_ms, quality}."""
    o = o if isinstance(o, dict) else {}
    t = str(o.get("type") or "off").strip().lower()
    if t not in ("off", "ndi", "omt"):
        raise ValueError(f"Channel {idx + 1}: output type must be off, ndi or omt")
    fmt = str(o.get("format") or "source").strip().lower() or "source"
    try:
        parse_format(fmt)
    except ValueError as e:
        raise ValueError(f"Channel {idx + 1}: {e}")
    name = " ".join(str(o.get("name") or "").split())[:60]
    try:
        buf = max(0, min(MAX_BUFFER_MS, int(o.get("buffer_ms", 300))))
    except (TypeError, ValueError):
        buf = 300
    q = str(o.get("quality") or "default").strip().lower()
    if q not in OMTSink.QUALITY:
        raise ValueError(f"Channel {idx + 1}: OMT quality must be default, low, medium or high")
    return {"type": t, "name": name, "format": fmt, "buffer_ms": buf, "quality": q}


class ChanNDI:
    def __init__(self, gcfg, name):
        self.lib = ndi_lib(gcfg)
        groups = gcfg.get("ndi_groups") or None
        self._create = NDISink.SendCreate(name.encode(), groups.encode() if groups else None,
                                          False, False)
        self.inst = self.lib.NDIlib_send_create(ctypes.byref(self._create))
        if not self.inst:
            raise RuntimeError("NDIlib_send_create failed")
        self.vf, self.af = NDISink.VideoFrame(), NDISink.AudioFrame()
        self._inflight = None
        self.address, self.port = "", 0

    def send_video(self, frame, w, h, n, d, inter, ts):
        vf = self.vf
        vf.xres, vf.yres, vf.FourCC = w, h, FOURCC_UYVY
        vf.frame_rate_N, vf.frame_rate_D = n, d
        vf.picture_aspect_ratio = w / h
        vf.frame_format_type = 0 if inter else 1        # 0 = interleaved fields, 1 = progressive
        vf.timecode = NDI_TC_SYNTH
        vf.p_data = frame.ctypes.data
        vf.line_stride_in_bytes = w * 2
        self.lib.NDIlib_send_send_video_async_v2(self.inst, ctypes.byref(vf))
        self._inflight = frame                     # must stay valid until the next send

    def send_audio(self, planar, sr, ts):
        ch, ns = planar.shape
        af = self.af
        af.sample_rate, af.no_channels, af.no_samples = sr, ch, ns
        af.timecode = NDI_TC_SYNTH
        af.p_data = planar.ctypes.data
        af.channel_stride_in_bytes = ns * 4
        self.lib.NDIlib_send_send_audio_v2(self.inst, ctypes.byref(af))

    def connections(self):
        return self.lib.NDIlib_send_get_no_connections(self.inst, 0)

    def close(self):
        if self.inst:
            self.lib.NDIlib_send_send_video_async_v2(self.inst, None)
            self.lib.NDIlib_send_destroy(self.inst)
            self.inst = None
            self._inflight = None


class ChanOMT:
    def __init__(self, gcfg, name, quality=None):
        self.lib = omt_lib(gcfg)
        q = OMTSink.QUALITY.get(str(quality or gcfg.get("omt_quality", "default")).lower(), 0)
        self.inst, self.port = omt_send_create(self.lib, name, q)
        if not self.inst:
            raise RuntimeError("omt_send_create failed")
        self.address = omt_address(self.lib, self.inst)
        omt_announce(self.address, self.port)
        self.vf, self.af = OMTSink.MediaFrame(), OMTSink.MediaFrame()

    def send_video(self, frame, w, h, n, d, inter, ts):
        f = self.vf
        f.Type, f.Timestamp, f.Codec = 2, ts, FOURCC_UYVY
        f.Width, f.Height, f.Stride = w, h, w * 2
        f.Flags = 1 if inter else 0                 # OMTVideoFlags_Interlaced
        f.FrameRateN, f.FrameRateD = n, d
        f.AspectRatio = w / h
        f.ColorSpace = 709 if h >= 720 else 601
        f.Data, f.DataLength = frame.ctypes.data, w * h * 2
        self.lib.omt_send(self.inst, ctypes.byref(f))

    def send_audio(self, planar, sr, ts):
        ch, ns = planar.shape
        f = self.af
        f.Type, f.Timestamp, f.Codec = 4, ts, FOURCC_FPA1
        f.SampleRate, f.Channels, f.SamplesPerChannel = sr, ch, ns
        f.Data, f.DataLength = planar.ctypes.data, ch * ns * 4
        self.lib.omt_send(self.inst, ctypes.byref(f))

    def connections(self):
        return self.lib.omt_send_connections(self.inst)

    def close(self):
        omt_unannounce(self.address)
        if self.inst:
            self.lib.omt_send_destroy(self.inst)
            self.inst = None


class AudioMonitor:
    """Sound of one channel for listening in the browser (web UI speaker buttons).

    The channel's ffmpeg always writes a PCM copy of the audio (s16le, 48 kHz, stereo) to a
    local socket; while nobody listens it is read and dropped. While somebody listens, a
    small ffmpeg encodes it to AAC (128 kbit/s by default), delayed by the tile's jitter
    buffer so it stays in sync with the picture. One encoder per channel, shared by all of
    its listeners, stopped a few seconds after the last one leaves."""
    SR, CH = 48000, 2
    MAX_Q_S = 4.0
    ENC_IDLE_S = 3.0
    MAX_FRAMES = 200                      # per listener, ~4 s of AAC frames

    def __init__(self, inp):
        self.inp = inp
        self.no_audio = False
        self.mapped = False
        self.cv = threading.Condition()
        # PCM by media time: ffmpeg sends gap-free audio from time 0 (same clock as the tile
        # timestamps); sample number n = n / SR seconds
        self._att = 0
        self._fifo = deque()              # int16 arrays (samples x 2): the last MAX_Q_S seconds
        self._abase = 0                   # sample number of the first sample in _fifo
        self._aend = 0                    # sample number after the last received sample
        self._lsock = None
        self.last_data = 0.0
        self.acv = threading.Condition()  # AAC side
        self.aac_subs = []                # one deque of ADTS frames per listener
        self.enc = None
        self._enc_lock = threading.Lock()

    def available(self):
        return bool(self.mapped and self.inp.has_audio and self.inp.state == STATE_LIVE)

    def ffmpeg_args(self, enabled):
        self.end_attempt()
        self.mapped = bool(enabled and not self.no_audio)
        with self.cv:
            self._att += 1
            self._fifo.clear()
            self._abase = self._aend = 0
        if not self.mapped:
            return []
        # all channels as they are (no downmix); the reader keeps channels 1-2
        af = "aresample=async=1:min_hard_comp=0.02:first_pts=0"
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        s.settimeout(0.5)
        self._lsock = s
        threading.Thread(target=self._reader, args=(s,), daemon=True,
                         name=f"mon{self.inp.idx + 1}").start()
        return ["-map", "0:a:0?", "-vn", "-sn", "-dn", "-af", af, "-ar", str(self.SR),
                "-c:a", "pcm_s16le", "-f", "s16le", f"tcp://127.0.0.1:{s.getsockname()[1]}"]

    def end_attempt(self):
        s, self._lsock = self._lsock, None
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    def _reader(self, lsock):
        conn = None
        while conn is None:
            try:
                conn, _ = lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                return                    # attempt over
        conn.settimeout(None)
        att = self._att
        # the PCM has all the source's channels: their number is in ffmpeg's stream info,
        # printed before any audio flows
        t0 = time.monotonic()
        while not self.inp.src_ach and time.monotonic() - t0 < 5 and att == self._att:
            time.sleep(0.02)
        ch = self.inp.src_ach or 2
        step = ch * 2
        pend = b""
        cap = int(self.MAX_Q_S * self.SR)
        try:
            while True:
                data = conn.recv(16384)
                if not data:
                    return
                if pend:
                    data = pend + data
                n = len(data) // step
                pend = data[n * step:]
                if not n:
                    continue
                with self.cv:
                    if att != self._att:
                        return
                    self.last_data = time.monotonic()
                    a = np.frombuffer(data[:n * step], np.int16).reshape(n, ch)
                    # listen to channels 1-2 as they are; mono on both sides
                    a = np.repeat(a, 2, axis=1) if ch == 1 else a[:, :2].copy()
                    self._fifo.append(a)
                    self._aend += n
                    while self._fifo and self._aend - self._abase - len(self._fifo[0]) > cap:
                        self._abase += len(self._fifo.popleft())
                    if not self._fifo:
                        self._abase = self._aend
                    self.cv.notify_all()
        except OSError:
            pass
        finally:
            conn.close()

    def _take(self, start, end):
        """Samples [start, end) as s16 bytes (silence where none were received)."""
        out = np.zeros((max(0, end - start), self.CH), np.int16)
        pos = self._abase
        for blk in self._fifo:
            n = len(blk)
            a, b = max(start, pos), min(end, pos + n)
            if a < b:
                out[a - start:b - start] = blk[a - pos:b - pos]
            pos += n
            if pos >= end:
                break
        while self._fifo and self._abase + len(self._fifo[0]) <= start:
            self._abase += len(self._fifo.popleft())
        return out.tobytes()

    def listeners(self):
        return len(self.aac_subs)

    # -- AAC for the browsers ------------------------------------------------------
    def subscribe_aac(self):
        q = deque()
        with self.acv:
            self.aac_subs.append(q)
        self.ensure_encoder()
        return q

    def unsubscribe_aac(self, q):
        with self.acv:
            if q in self.aac_subs:
                self.aac_subs.remove(q)

    def next_frames(self, q, timeout):
        with self.acv:
            if not q:
                self.acv.wait(timeout)
            out = b"".join(q)
            q.clear()
        return out

    def ensure_encoder(self):
        with self._enc_lock:
            if self.enc is not None and self.enc.poll() is None:
                return
            cfg = self.inp.app.cfg
            kbps = max(32, min(320, int(cfg.get("audio_monitor_kbps") or 128)))
            # raw input with a known format: no probing (ffmpeg 7 would wait ~5 s first)
            cmd = [cfg["ffmpeg"], "-hide_banner", "-loglevel", "error",
                   "-probesize", "32", "-analyzeduration", "0", "-fflags", "+nobuffer",
                   "-f", "s16le", "-ar", str(self.SR), "-ac", str(self.CH), "-i", "pipe:0",
                   "-c:a", "aac", "-b:a", f"{kbps}k", "-f", "adts", "-flush_packets", "1", "pipe:1"]
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE)
            except OSError as e:
                log.error("[%d] audio monitor: cannot start encoder: %s", self.inp.idx + 1, e)
                return
            self.enc = proc
            log.info("[%d] audio monitor: listening started (AAC %d kbit/s)", self.inp.idx + 1, kbps)
            threading.Thread(target=self._feed, args=(proc,), daemon=True,
                             name=f"monfeed{self.inp.idx + 1}").start()
            threading.Thread(target=self._enc_reader, args=(proc,), daemon=True,
                             name=f"monenc{self.inp.idx + 1}").start()
            threading.Thread(target=self._enc_errors, args=(proc,), daemon=True).start()

    def _enc_errors(self, proc):
        for raw in proc.stderr:
            line = raw.decode("utf-8", "replace").strip()
            if line:
                log.warning("[%d] audio monitor encoder: %s", self.inp.idx + 1, line[:200])

    def _feed(self, proc):
        """PCM into the encoder, following the picture: the sound of the media time the tile
        shows now, sent `audio_monitor_lead_ms` ahead: in the browser the sound takes ~0.15 s
        longer than the picture (AAC encoder + the player's fixed 0.15 s buffer, minus the
        MJPEG picture's own delay; measured in Chrome). Silence while there is no picture to follow (not live, frozen)
        or no sound, until nobody has listened for ENC_IDLE_S."""
        try:
            lead = max(0.0, min(2.0, float(self.inp.app.cfg.get("audio_monitor_lead_ms", 150)) / 1000))
        except (TypeError, ValueError):
            lead = 0.15
        SR = self.SR
        idle = None
        cur, att = None, None
        last = time.monotonic()
        owed = 0.0                                   # real time not yet covered by sound sent
        try:
            while proc.poll() is None and not self.inp.stopping:
                now = time.monotonic()
                if self.aac_subs:
                    idle = None
                elif idle is None:
                    idle = now
                elif now - idle > self.ENC_IDLE_S:
                    break
                owed = min(owed + now - last, 0.5)
                last = now
                pos = self.inp.media_pos()
                data = b""
                with self.cv:
                    if att != self._att:
                        cur, att = None, self._att
                    if pos is not None:
                        want = int(round((pos + lead) * SR))
                        if cur is None or abs(want - cur) > SR // 2:     # start / jump: resync
                            cur = max(0, want - SR // 20)
                        want = min(want, self._aend)          # only sound that has arrived
                        if want > cur:
                            data = self._take(cur, want)
                            cur = want
                if data:
                    owed = max(0.0, owed - len(data) / (2 * self.CH * SR))
                elif owed >= 0.1:                    # nothing to follow: keep the sound going
                    ns = int(owed * SR)
                    data = bytes(ns * 2 * self.CH)
                    owed -= ns / SR
                if data:
                    proc.stdin.write(data)
                    proc.stdin.flush()
                time.sleep(0.02)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
            log.info("[%d] audio monitor: listening stopped", self.inp.idx + 1)

    def _enc_reader(self, proc):
        """Cut the encoder's ADTS stream into whole frames for the listeners."""
        buf = b""
        while True:
            try:
                d = proc.stdout.read1(16384)
            except (OSError, ValueError):
                return
            if not d:
                return
            buf += d
            frames = []
            while len(buf) >= 7:
                if buf[0] != 0xFF or (buf[1] & 0xF6) != 0xF0:          # lost sync: find it
                    i = buf.find(b"\xff", 1)
                    buf = buf[i:] if i > 0 else b""
                    continue
                n = ((buf[3] & 3) << 11) | (buf[4] << 3) | (buf[5] >> 5)
                if n < 7:
                    buf = buf[1:]
                    continue
                if len(buf) < n:
                    break
                frames.append(buf[:n])
                buf = buf[n:]
            if frames:
                with self.acv:
                    for q in self.aac_subs:
                        q.extend(frames)
                        while len(q) > self.MAX_FRAMES:
                            q.popleft()
                    self.acv.notify_all()


class ChannelOutput:
    """Sends one channel, in full quality with all its audio, as its own NDI or OMT source
    (ingest server). The channel's ffmpeg decodes once and also writes the full picture and
    the audio to two local TCP sockets; frames are paced out at the stream's own rate through
    a short jitter buffer. While the feed is down a slate with silence keeps the source up,
    so vMix etc. never lose it."""

    SLATE_FPS = 5
    SR = 48000

    def __init__(self, inp, out):
        self.inp, self.app = inp, inp.app
        self.cv = threading.Condition()
        self.q = deque()                  # (frame number, UYVY frame)
        # A/V pairing by media time: ffmpeg reports each frame's timestamp (PtsFeed) and sends
        # gap-free audio starting at time 0, so frame n gets exactly the samples of its time.
        self._att = 0                     # ffmpeg attempt; older readers stop adding data
        self._reset_sync()
        self.type, self.name, self.format, self.preset, self.buffer_s = "off", "", "source", None, 0.3
        self.quality = "default"
        self.sink, self.sink_key, self.address, self.port = None, None, "", 0
        self.error = ""
        self.conns = None
        self.sent = self.dropped = self.underruns = 0
        self.vfmt = None                  # (w, h, interlaced, fps) of the picture ffmpeg sends
        self.achan = 0                    # audio channels ffmpeg sends (0 = unknown / none)
        self.no_audio = False             # source has no audio: don't ask ffmpeg for it
        self.mapped_audio = False
        self.ports = (None, None)
        self._listeners = []
        self.last_push = 0.0
        self.live = False
        self._prebuf, self._pb_t, self._depth = True, None, 0.0
        self._afrac = 0.0
        self._slate_key, self._slate = None, None
        self._silence = {}
        self._t0 = time.monotonic()
        self.configure(out)
        self.thread = threading.Thread(target=self._sender, name=f"out{inp.idx + 1}", daemon=True)

    def start(self):
        self.thread.start()

    @property
    def enabled(self):
        return self.type in ("ndi", "omt")

    def source_name(self):
        return self.name or f"Multiview CH{self.inp.idx + 1}"

    def config(self):
        return {"type": self.type, "name": self.name, "format": self.format,
                "buffer_ms": int(round(self.buffer_s * 1000)), "quality": self.quality}

    def configure(self, o):
        """Apply normalised settings. -> True if the channel's ffmpeg has to restart."""
        was, old_fmt = self.enabled, self.format
        self.type, self.name, self.format = o["type"], o["name"], o["format"]
        self.preset = parse_format(self.format)
        self.buffer_s = o["buffer_ms"] / 1000.0
        self.quality = o.get("quality") or "default"     # a change recreates the source
        with self.cv:
            self.cv.notify_all()
        return was != self.enabled or (self.enabled and old_fmt != self.format)

    # -- ffmpeg side ---------------------------------------------------------
    def ffmpeg_args(self):
        """Extra ffmpeg outputs for the next attempt (called right before ffmpeg starts)."""
        self.end_attempt()
        if not self.enabled:
            self.mapped_audio = False
            return []
        self.vfmt, self.achan = None, 0
        with self.cv:
            self._att += 1                    # readers of an older attempt stop adding data
            self._reset_sync()
        lv = self._listen()
        vport = lv.getsockname()[1]
        att = self._att
        pf = PtsFeed(self.on_frame_pts, lambda: att == self._att)
        self._listeners.append(pf.sock)
        # passthrough: every filtered frame exactly once (no duplicates), so the frames on the
        # socket match the timestamps one to one
        args = ["-map", "0:v:0", "-an", "-sn", "-dn", "-vf", chan_vf(self.preset) + "," + pf.vf(),
                "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "uyvy422", f"tcp://127.0.0.1:{vport}"]
        threading.Thread(target=self._video_reader, args=(lv,), daemon=True).start()
        aport = None
        self.mapped_audio = not self.no_audio
        if self.mapped_audio:
            la = self._listen()
            aport = la.getsockname()[1]
            # aresample: fill gaps / trim overlaps so sample number = time since 0, the same
            # clock as the video timestamps
            args += ["-map", "0:a:0?", "-vn", "-sn", "-dn",
                     "-af", "aresample=async=1:min_hard_comp=0.02:first_pts=0", "-c:a", "pcm_f32le",
                     "-ar", str(self.SR), "-f", "f32le", f"tcp://127.0.0.1:{aport}"]
            threading.Thread(target=self._audio_reader, args=(la,), daemon=True).start()
        self.ports = (vport, aport)
        return args

    def _listen(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        s.settimeout(0.5)
        self._listeners.append(s)
        return s

    def end_attempt(self):
        ls, self._listeners = self._listeners, []
        for s in ls:
            try:
                s.close()
            except OSError:
                pass
        self.ports = (None, None)

    def on_output_line(self, port, line):
        """ffmpeg's description of one of our outputs (stderr): picture size, rate, channels."""
        vport, aport = self.ports
        if port == vport:
            m = re.search(r", (\d{2,5})x(\d{2,5})", line)
            if m:
                f = FPS_RE.search(line)
                fps = float(f.group(1)) if f else 0.0
                if not 1 <= fps <= 120:
                    fps = self.preset[3] if self.preset else (self.inp.src_fps or 25.0)
                inter = self.preset[2] if self.preset else bool(FIELD_ORDER_RE.search(line))
                self.vfmt = (int(m.group(1)), int(m.group(2)), inter, fps)
        elif port == aport:
            m = AUDIO_RE.search(line)
            if m:
                self.achan = layout_channels(m.group(3)) or 2

    def _accept(self, lsock):
        while True:
            try:
                conn, _ = lsock.accept()
            except socket.timeout:
                continue
            except OSError:
                return None                       # attempt over, listener closed
            conn.settimeout(None)
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 << 20)
            except OSError:
                pass
            return conn

    def _video_reader(self, lsock):
        conn = self._accept(lsock)
        if conn is None:
            return
        try:
            t = time.monotonic()
            while self.vfmt is None:              # size comes from ffmpeg's stderr
                if time.monotonic() - t > 10:
                    if not self.preset:
                        log.warning("[%d] output: could not read the picture format", self.inp.idx + 1)
                        return
                    w, h, inter, fps = self.preset
                    self.vfmt = (w, h, inter, fps)
                    break
                time.sleep(0.02)
            w, h = self.vfmt[0], self.vfmt[1]
            size = w * h * 2
            while True:
                buf = np.empty(size, np.uint8)
                mv, got = memoryview(buf), 0
                while got < size:
                    n = conn.recv_into(mv[got:])
                    if not n:
                        return
                    got += n
                self._push(buf.reshape(h, w * 2))
        except OSError:
            pass
        finally:
            conn.close()

    def _audio_reader(self, lsock):
        conn = self._accept(lsock)
        if conn is None:
            return
        try:
            t = time.monotonic()
            while not self.achan and time.monotonic() - t < 10:
                time.sleep(0.02)
            ch = self.achan = self.achan or 2
            step = ch * 4
            pend = b""
            att = self._att
            while True:
                data = conn.recv(262144)
                if not data:
                    return
                pend += data
                n = len(pend) // step * step
                if n:
                    a = np.frombuffer(pend[:n], np.float32).reshape(-1, ch)
                    pend = pend[n:]
                    with self.cv:
                        if att != self._att:
                            return
                        self._aq.append(a)
                        self._aend += len(a)
                        self._alast = time.monotonic()
                        while self._aend - self._abase > 10 * self.SR and len(self._aq) > 1:
                            self._abase += len(self._aq.popleft())     # no video: cap at 10 s
        except OSError:
            pass
        finally:
            conn.close()

    def _push(self, frame):
        now = time.monotonic()
        fps = self.vfmt[3] if self.vfmt else 50.0
        cap = int(fps * max(0.5, 2 * self.buffer_s)) + 5
        with self.cv:
            self.q.append((self._vn, frame))
            self._vn += 1
            while len(self.q) > cap:
                self.q.popleft()
                self.dropped += 1
            if self._pb_t is None:
                self._pb_t = now
            self.last_push = now
            self.cv.notify()

    # -- sending ---------------------------------------------------------------
    def _open_sink(self, key):
        kind, name, quality = key
        gcfg = self.app.cfg["output"]
        self.sink = ChanNDI(gcfg, name) if kind == "ndi" else ChanOMT(gcfg, name, quality)
        self.sink_key, self.address, self.port, self.error = key, self.sink.address, self.sink.port, ""
        log.info("[%d] %s source %r created %s%s%s", self.inp.idx + 1, kind.upper(), name, self.address,
                 f", port {self.port}" if self.port else "",
                 f", quality {quality}" if kind == "omt" else "")

    def _close_sink(self):
        s, self.sink, self.sink_key, self.conns = self.sink, None, None, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def _reset_live(self):
        with self.cv:
            self.q.clear()
            self._prebuf, self._pb_t = True, None

    def _reset_sync(self):
        self._vn = 0                      # frames received this attempt
        self._pts = deque()               # timestamps (s) of frames _pts0, _pts0+1, ...
        self._pts0 = 0
        self._aq = deque()                # received audio blocks (samples x channels)
        self._abase = 0                   # sample number of the first sample in _aq
        self._aend = 0                    # sample number after the last received sample
        self._acur = None                 # next sample to send
        self._alast = 0.0                 # when audio last arrived
        self._await = 0.0                 # since when the head frame waits for its audio
        self._last_pts = None

    def on_frame_pts(self, t):
        """Timestamp of the next output frame (PtsFeed)."""
        with self.cv:
            self._pts.append(t)
            if len(self._pts) > 2000:         # frames not coming: don't pile up
                self._pts.popleft()
                self._pts0 += 1

    def _frame_pts(self, k):
        i = k - self._pts0
        return self._pts[i] if 0 <= i < len(self._pts) else None

    def _take_audio(self, start, end):
        """Samples [start, end) from the received audio (silence where there is none)."""
        ch = self.achan or 2
        out = np.zeros((max(0, end - start), ch), np.float32)
        aq, pos = self._aq, self._abase
        for blk in aq:
            n = len(blk)
            a, b = max(start, pos), min(end, pos + n)
            if a < b and blk.shape[1] == ch:
                out[a - start:b - start] = blk[a - pos:b - pos]
            pos += n
            if pos >= end:
                break
        while aq and self._abase + len(aq[0]) <= end:      # done with these samples
            self._abase += len(aq.popleft())
        return out

    def _sender(self):
        next_t = slate_next = conn_t = retry_at = 0.0
        last_err = ""
        while not self.inp.stopping:
            if not self.enabled:
                self._close_sink()
                self.live = False
                self._reset_live()
                self.error = ""
                with self.cv:
                    self.cv.wait(0.5)
                continue
            now = time.monotonic()
            key = (self.type, self.source_name(), self.quality if self.type == "omt" else "")
            if self.sink_key != key:
                self._close_sink()
                if now < retry_at:
                    time.sleep(min(0.5, retry_at - now))
                    continue
                try:
                    self._open_sink(key)
                    last_err = ""
                except Exception as e:
                    self.error = str(e)
                    if self.error != last_err:
                        log.error("[%d] cannot create %s output: %s", self.inp.idx + 1,
                                  self.type.upper(), e)
                        last_err = self.error
                    retry_at = now + 10
                    continue
            if now - conn_t > 1.0:
                conn_t = now
                try:
                    self.conns = self.sink.connections()
                except Exception:
                    self.conns = None
            live = (self.vfmt is not None and self.inp.state == STATE_LIVE
                    and now - self.last_push < 1.0)
            try:
                if live:
                    if not self.live:
                        self.live, next_t = True, now
                    next_t = self._live_step(now, next_t)
                else:
                    if self.live:
                        self.live = False
                        self._reset_live()
                    if now >= slate_next:
                        self._send_slate()
                        slate_next = now + 1.0 / self.SLATE_FPS
                    with self.cv:
                        self.cv.wait(min(0.05, max(0.001, slate_next - now)))
            except Exception as e:
                self.error = f"send failed: {e}"
                log.error("[%d] %s output: %s", self.inp.idx + 1, self.type.upper(), self.error)
                self._close_sink()
                retry_at = time.monotonic() + 5
        self._close_sink()

    def _live_step(self, now, next_t):
        fps = self.vfmt[3]
        target = max(2, int(round(self.buffer_s * fps)))
        with self.cv:
            q = self.q
            if self._prebuf:
                if len(q) >= target and self._pb_t is not None and now - self._pb_t >= self.buffer_s:
                    while len(q) > target:
                        q.popleft()
                        self.dropped += 1
                    self._prebuf, self._depth, next_t = False, float(len(q)), now
                else:
                    self.cv.wait(0.01)
                    return next_t
            if len(q) > 2 * target + 2:           # far behind (burst): catch up
                while len(q) > target:
                    q.popleft()
                    self.dropped += 1
                self._depth = float(len(q))
            if now < next_t:
                self.cv.wait(min(next_t - now, 0.02))
                return next_t
            if not q:                             # ran dry: refill before going on
                self._prebuf, self._pb_t = True, None
                self.underruns += 1
                return next_t
            if not self._head_ready(q[0][0], fps, now):
                self.cv.wait(0.005)
                return next_t
            k, frame = q.popleft()
            audio = self._audio_for(k, fps)
            depth = len(q)
        dt = 1.0 / fps
        self._depth += (depth - self._depth) * min(1.0, dt / 3.0)
        adj = max(-0.05, min(0.05, 0.05 * (self._depth - target) / target))
        next_t += dt / (1.0 + adj)
        if now - next_t > 0.25:
            next_t = now
        self._send(frame, audio, self.vfmt)
        return next_t

    def _head_ready(self, k, fps, now):
        """Frame k may go out once its timestamp and its audio are here. Waits at most
        0.5 s for them (then: estimated time / silence), so a feed whose audio stops can't
        hold up the picture."""
        t = self._frame_pts(k)
        ready = t is not None
        if ready and self.mapped_audio and now - self._alast < 1.0:
            ready = self._aend >= int(round((t + 1.0 / fps) * self.SR))
        if ready:
            self._await = 0.0
            return True
        if not self._await:
            self._await = now
        return now - self._await > 0.5

    def _audio_for(self, k, fps):
        """The audio that belongs to frame k (samples x channels), or None without audio."""
        t = self._frame_pts(k)
        if t is None:                                 # no timestamp: assume the next one
            t = (self._last_pts + 1.0 / fps) if self._last_pts is not None else 0.0
        self._last_pts = t
        while self._pts and self._pts0 <= k:         # forget timestamps of sent frames
            self._pts.popleft()
            self._pts0 += 1
        if not (self.mapped_audio and self.achan):
            return None
        want = int(round(t * self.SR))
        end = int(round((t + 1.0 / fps) * self.SR))
        # continue seamlessly from the last frame unless the timeline jumped (dropped frames,
        # timestamp reset): then resync to this frame's time
        start = self._acur if (self._acur is not None and abs(self._acur - want) < self.SR // 25) else want
        if end <= start:
            end = start + 1
        self._acur = end
        return self._take_audio(start, end)

    def _ts(self):
        return int((time.monotonic() - self._t0) * 10_000_000)   # 100 ns units

    def _send(self, frame, audio, vfmt):
        w, h, inter, fps = vfmt
        n, d = fps_ratio(fps)
        ts = self._ts()
        self.sink.send_video(frame, w, h, n, d, inter, ts)
        if self.mapped_audio and self.achan:
            if audio is not None and len(audio):
                self.sink.send_audio(np.ascontiguousarray(audio.T), self.SR, ts)
        else:                                     # no audio in the source: matching silence
            self._afrac += self.SR / fps
            ns = int(self._afrac)
            self._afrac -= ns
            if ns:
                self.sink.send_audio(self._zeros(2, ns), self.SR, ts)
        self.sent += 1

    def _zeros(self, ch, ns):
        z = self._silence.get((ch, ns))
        if z is None:
            z = self._silence[(ch, ns)] = np.zeros((ch, ns), np.float32)
        return z

    def _send_slate(self):
        if self.preset:
            w, h, inter, fps = self.preset
        elif self.vfmt:
            w, h, inter, fps = self.vfmt
        else:
            w, h, inter, fps = 1920, 1080, False, 25.0
        img = self._slate_frame(w, h)
        n, d = fps_ratio(fps)
        ts = self._ts()
        self.sink.send_video(img, w, h, n, d, inter, ts)
        self.sink.send_audio(self._zeros(self.achan or 2, self.SR // self.SLATE_FPS), self.SR, ts)

    def _slate_frame(self, w, h):
        st = self.inp.state
        if st not in (STATE_OFFLINE, STATE_STANDBY, STATE_UNSET):
            st = STATE_CONNECTING
        label, color = STATE_STYLE[st]
        if st == STATE_UNSET:
            label = "NO URL SET"
        elif st == STATE_STANDBY:
            color = (110, 150, 200)
        detail = (self.inp.last_error or "No signal") if st == STATE_OFFLINE else (
            "No stream - comes back by itself when one starts" if st == STATE_STANDBY else "")
        key = (w, h, label, self.inp.name, detail)
        if key != self._slate_key:
            R = self.app.renderer
            im = Image.new("RGB", (w, h), (20, 20, 24))
            dr = ImageDraw.Draw(im)
            dr.text((w // 2, int(h * 0.36)), self.inp.name, font=R.font(max(10, int(h * 0.06))),
                    fill=(235, 235, 235), anchor="mm")
            dr.text((w // 2, h // 2), label, font=R.font(max(12, int(h * 0.12))), fill=color,
                    anchor="mm")
            if detail:
                f = R.font(max(9, int(h * 0.035)))
                det = detail
                while det and dr.textlength(det, font=f) > w * 0.86:
                    det = det[:-2] + "…"
                dr.text((w // 2, int(h * 0.64)), det, font=f, fill=(170, 170, 170), anchor="mm")
            self._slate, self._slate_key = rgb_to_uyvy(np.asarray(im)), key
        return self._slate

    def status(self):
        if not self.enabled:
            return {"type": "off"}
        v = self.vfmt if self.live else None
        video = None
        if v:
            rate = v[3] * 2 if v[2] else v[3]
            video = f"{v[0]}x{v[1]}{'i' if v[2] else 'p'}{round(rate, 2):g}"
        return {"type": self.type, "name": self.source_name(), "address": self.address, "port": self.port,
                "quality": self.quality if self.type == "omt" else None,
                "format": self.format, "running": self.sink is not None, "error": self.error,
                "receivers": self.conns, "live": self.live, "video": video,
                "audio_channels": (self.achan if self.mapped_audio else 0) if self.live else 0,
                "sent": self.sent, "dropped": self.dropped, "underruns": self.underruns,
                "discovery": (None if self.type != "omt" or _LIBS.get("omt_mdns") is None else
                              bool(_LIBS.get("omt_mdns")) or self.address in MDNS.services),
                "mdns_error": MDNS.error if self.type == "omt" else "",
                "network_warning": ("This container is not on the host network, so vMix can't see "
                                    "this source. Start it with docker-compose.ingest.yml."
                                    if self.enabled and docker_bridge_network() else "")}


# ----------------------------------------------------------------------------
# Clock: NTP-corrected time in a chosen time zone
# ----------------------------------------------------------------------------

def load_timezone(name):
    """IANA time zone name -> tzinfo; None for "" (the machine's own time zone)."""
    name = (name or "").strip()
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        raise ValueError(f"Unknown time zone {name!r} (use a name like Europe/London)")


class Clock:
    def __init__(self, cfg):
        self.offset, self.synced_at, self.server, self.error = 0.0, 0.0, "", ""
        self.tz, self.tz_name = None, ""
        try:
            self.set_timezone(cfg.get("clock_timezone") or "")
        except ValueError as e:
            log.error("clock: %s - using the machine's time zone", e)
        self.servers = [str(x).strip() for x in (cfg.get("ntp_servers") or []) if str(x).strip()]
        self.interval = max(60.0, float(cfg.get("ntp_interval") or 900))
        if self.servers:
            threading.Thread(target=self._run, name="ntp", daemon=True).start()

    def set_timezone(self, name):
        self.tz = load_timezone(name)
        self.tz_name = (name or "").strip()

    def synced(self):
        return bool(self.synced_at) and time.monotonic() - self.synced_at < 6 * 3600

    def now(self):
        return time.time() + (self.offset if self.synced() else 0.0)

    def strftime(self, fmt="%H:%M:%S"):
        t = self.now()
        dt = (datetime.datetime.fromtimestamp(t, self.tz) if self.tz is not None
              else datetime.datetime.fromtimestamp(t).astimezone())
        return dt.strftime(fmt)

    def status(self):
        ok = self.synced()
        return {"time": self.strftime(), "timezone": self.tz_name or "server's own",
                "utc_offset": self.strftime("%z"),
                "source": f"NTP {self.server}" if ok else "machine clock",
                "offset_ms": round(self.offset * 1000) if ok else None,
                "error": "" if ok else self.error}

    @staticmethod
    def query(server, timeout=3.0):
        """One SNTP request -> (offset of the machine clock in seconds, round trip)."""
        info = socket.getaddrinfo(server, 123, type=socket.SOCK_DGRAM)[0]
        with socket.socket(info[0], socket.SOCK_DGRAM) as sk:
            sk.settimeout(timeout)
            pkt = bytearray(48)
            pkt[0] = 0x23                          # version 4, client
            t0 = time.time()
            sk.sendto(pkt, info[4])
            data = sk.recv(512)
            t3 = time.time()
        if len(data) < 48 or (data[0] & 7) not in (4, 5):
            raise ValueError("bad reply")
        if data[1] == 0 or data[0] >> 6 == 3:
            raise ValueError("server not synchronised")

        def ts(b):
            sec, frac = struct.unpack("!II", b)
            return sec - 2208988800 + frac / 4294967296.0
        t1, t2 = ts(data[32:40]), ts(data[40:48])
        return ((t1 - t0) + (t2 - t3)) / 2, (t3 - t0) - (t2 - t1)

    def _run(self):
        was_ok = None
        while True:
            err = ""
            for srv in self.servers:
                try:
                    off, _rtt = self.query(srv)
                except Exception as e:
                    err = f"{srv}: {e}"
                    continue
                if was_ok is not True or abs(off - self.offset) > 0.5:
                    log.info("clock: NTP %s - machine clock is %+.3f s off", srv, off)
                self.offset, self.synced_at, self.server, self.error = off, time.monotonic(), srv, ""
                was_ok = True
                break
            else:
                self.error = err or "no NTP server answered"
                if was_ok is not False:
                    log.warning("clock: NTP not reachable (%s) - showing the machine clock", self.error)
                was_ok = False
            time.sleep(self.interval if was_ok else 60)


# ----------------------------------------------------------------------------
# Compositor
# ----------------------------------------------------------------------------
# Monitoring: log files, event history, webhook alerts, health
# ----------------------------------------------------------------------------

def setup_file_logging(log_dir, max_mb=5, keep=5):
    """Also write the log to <log_dir>/multiview.log, rotated at max_mb (keeps `keep` old files)."""
    import logging.handlers
    try:
        os.makedirs(log_dir, exist_ok=True)
        h = logging.handlers.RotatingFileHandler(os.path.join(log_dir, "multiview.log"),
                                                 maxBytes=int(max_mb * 1024 * 1024),
                                                 backupCount=int(keep), encoding="utf-8")
    except (OSError, ValueError) as e:
        log.warning("no log file in %s: %s", log_dir, e)
        return False
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(h)
    return True


class EventLog:
    """What happened when: channels lost / back, outputs failing, restarts. Kept in memory for
    the web UI and appended to <log_dir>/events.jsonl so it survives a restart."""
    KEEP = 300

    def __init__(self, log_dir):
        self.lock = threading.Lock()
        self.items = deque(maxlen=self.KEEP)
        self.path = os.path.join(log_dir, "events.jsonl") if log_dir else ""
        self.seq = 0
        self.last_previous = None             # last event of the previous run
        if self.path:
            self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return
        for line in lines[-self.KEEP:]:
            try:
                e = json.loads(line)
                if isinstance(e, dict) and "t" in e and "text" in e:
                    self.items.append(e)
            except ValueError:
                pass
        if self.items:
            self.last_previous = self.items[-1]
            self.seq = max(int(e.get("id", 0)) for e in self.items)
        if len(lines) > 3 * self.KEEP:            # keep the file small
            try:
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(lines[-self.KEEP:])
                os.replace(tmp, self.path)
            except OSError:
                pass

    def add(self, level, text, ch=None, kind=""):
        with self.lock:
            self.seq += 1
            e = {"id": self.seq, "t": round(time.time(), 1), "level": level, "text": text}
            if ch:
                e["ch"] = ch
            if kind:
                e["kind"] = kind
            self.items.append(e)
            if self.path:
                try:
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(json.dumps(e) + "\n")
                except OSError:
                    pass
        log.log(logging.ERROR if level == "error" else logging.WARNING if level == "warn"
                else logging.INFO, "event: %s", text)
        return e

    def recent(self, n=100, after=0):
        with self.lock:
            return [e for e in list(self.items)[-n:] if e["id"] > after]


class Alerter:
    """Sends alerts to a chat webhook (Slack, Discord, Microsoft Teams workflow, or anything
    that takes JSON) from its own thread, so a slow or dead webhook never blocks anything."""
    MAX_PER_MIN = 20

    def __init__(self, app):
        self.app = app
        self.q = deque(maxlen=50)
        self.cv = threading.Condition()
        self.sent_times = deque()
        self.last_error = ""
        self.last_ok = 0.0
        threading.Thread(target=self._run, name="alerts", daemon=True).start()

    @property
    def url(self):
        return str((self.app.cfg.get("alerts") or {}).get("webhook_url") or "").strip()

    def send(self, text):
        if not self.url:
            return
        with self.cv:
            self.q.append(text)
            self.cv.notify()

    @staticmethod
    def payload(url, text):
        host = (url.split("/")[2] if url.count("/") >= 2 else "").lower()
        if "discord" in host:
            return {"content": text[:1900]}
        if host.endswith(("webhook.office.com", "logic.azure.com", "powerplatform.com",
                          "powerautomate.com")):
            # Teams "Post to a channel when a webhook request is received" workflow
            return {"type": "message", "text": text, "attachments": [{
                "contentType": "application/vnd.microsoft.card.adaptive", "content": {
                    "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
                    "type": "AdaptiveCard", "version": "1.4",
                    "body": [{"type": "TextBlock", "text": text, "wrap": True}]}}]}
        # Slack, Mattermost, Rocket.Chat, Google Chat, ntfy-style relays, own scripts
        return {"text": text, "content": text}

    def post(self, text, url=None):
        """Send one message now. -> "" or the error."""
        import urllib.request
        import urllib.error
        url = url or self.url
        if not url.lower().startswith(("https://", "http://")):
            return "the webhook URL must start with https://"
        data = json.dumps(self.payload(url, text)).encode()
        req = urllib.request.Request(url, data=data, method="POST", headers={
            "Content-Type": "application/json", "User-Agent": "rtmp-multiview"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                r.read(1000)
            self.last_ok, self.last_error = time.time(), ""
            return ""
        except urllib.error.HTTPError as e:
            err = f"HTTP {e.code} {e.reason}"
        except (urllib.error.URLError, OSError, ValueError) as e:
            err = str(getattr(e, "reason", "") or e)
        self.last_error = err
        return err

    def _run(self):
        while True:
            with self.cv:
                while not self.q:
                    self.cv.wait()
                text = self.q.popleft()
            now = time.monotonic()
            while self.sent_times and now - self.sent_times[0] > 60:
                self.sent_times.popleft()
            if len(self.sent_times) >= self.MAX_PER_MIN:
                log.warning("alert not sent (more than %d per minute): %s", self.MAX_PER_MIN, text)
                continue
            self.sent_times.append(now)
            name = self.app.cfg["output"].get("name") or "RTMP Multiview"
            msg = f"[{name}] {text}"
            for attempt in range(3):
                err = self.post(msg)
                if not err:
                    break
                log.warning("alert webhook failed (%s)%s", err, ", retrying" if attempt < 2 else "")
                time.sleep(5 * (attempt + 1))


ALERT_FLAGS = ("on_start", "on_recovery", "on_output", "on_stall")


def chan_alerts(acfg, i):
    """Alert switches of channel i: {"down": bool, "live": bool}."""
    chs = acfg.get("channels") if isinstance(acfg.get("channels"), list) else []
    c = chs[i] if i < len(chs) and isinstance(chs[i], dict) else {}
    return {"down": bool(c.get("down", True)), "live": bool(c.get("live", False))}


class Watchdog:
    """Watches the channels, outputs and the compositor once a second and turns changes into
    events (web UI history + events.jsonl) and, when a webhook is set, alerts:
    a channel without signal for `alerts.after_s` seconds, its recovery, a stalled
    compositor, a failing output, and a program (re)start, incl. after a crash."""

    def __init__(self, app):
        self.app = app
        self.events = app.events
        self.alerter = Alerter(app)
        self.ch = [{"up": None, "since": time.monotonic(), "alerted": False, "err": ""}
                   for _ in app.inputs]
        self.stall = {"since": 0.0, "alerted": False}
        self.outs = {}

    def cfg(self):
        a = self.app.cfg.get("alerts") or {}
        try:
            after = max(5.0, float(a.get("after_s", 30)))
        except (TypeError, ValueError):
            after = 30.0
        return after, a

    def start(self):
        prev = self.events.last_previous
        if prev is not None and prev.get("kind") != "stop":
            e = self.events.add("error", "The previous run ended unexpectedly (crash, power loss or "
                                "killed) - see multiview.log", kind="crash")
            if (self.app.cfg.get("alerts") or {}).get("on_start", True):
                self.alert(e["text"])
        self.events.add("info", f"Started (version {VERSION})", kind="start")
        if (self.app.cfg.get("alerts") or {}).get("on_start", True):
            self.alert(f"Started (version {VERSION}) on {socket.gethostname()}")
        self._t_start = time.monotonic()
        threading.Thread(target=self._run, name="watchdog", daemon=True).start()

    def stopped(self):
        self.events.add("info", "Stopped", kind="stop")

    def alert(self, text):
        self.alerter.send(text)

    def _run(self):
        while not self.app.stopping.wait(1.0):
            try:
                self.check()
            except Exception:
                log.exception("watchdog check failed")

    @staticmethod
    def _label(inp):
        return f'CH{inp.idx + 1} "{inp.name}"'

    def check(self):
        now = time.monotonic()
        after, acfg = self.cfg()
        recovery = acfg.get("on_recovery", True)
        on_output, on_stall = acfg.get("on_output", True), acfg.get("on_stall", True)
        for inp, st in zip(self.app.inputs, self.ch):
            ca = chan_alerts(acfg, inp.idx)
            if not inp.url:
                st.update(up=None, since=now, alerted=False)
                continue
            up = inp.state == STATE_LIVE
            if st["up"] is None:                     # just started or URL just set
                st.update(up=up, since=now, alerted=False)
                if up:
                    self.events.add("info", f"{self._label(inp)} live", inp.idx + 1, "live")
                continue
            if up != st["up"]:
                dur = fmt_dur(now - st["since"])
                if up:
                    self.events.add("info", f"{self._label(inp)} live again (no signal for {dur})",
                                    inp.idx + 1, "live")
                    # "stream started": live after being down at least after_s (a short
                    # reconnect or the program's own start doesn't count)
                    if ca["live"] and now - st["since"] >= after:
                        info = f" ({inp.info})" if inp.info else ""
                        self.alert(f"▶️ {self._label(inp)} stream started{info}, was down {dur}")
                    elif st.get("sent") and recovery:
                        self.alert(f"✅ {self._label(inp)} is live again (was down {dur})")
                else:
                    why = inp.last_error or "no signal"
                    self.events.add("warn", f"{self._label(inp)} lost signal: {why}", inp.idx + 1, "down")
                st.update(up=up, since=now, alerted=False, sent=False)
            elif not up and not st["alerted"] and now - st["since"] >= after:
                st["alerted"] = True
                st["sent"] = ca["down"]
                if ca["down"]:
                    why = inp.last_error or "no signal"
                    self.alert(f"⚠️ {self._label(inp)} has no signal for {fmt_dur(now - st['since'])}: {why}")
            # ingest output errors
            err = inp.chan.error if inp.chan.enabled else ""
            if err != st["err"]:
                if err:
                    self.events.add("error", f"{self._label(inp)} {inp.chan.type.upper()} output: {err}",
                                    inp.idx + 1, "output")
                    if on_output:
                        self.alert(f"⚠️ {self._label(inp)} {inp.chan.type.upper()} output failed: {err}")
                elif st["err"]:
                    self.events.add("info", f"{self._label(inp)} output working again", inp.idx + 1, "output")
                st["err"] = err
        # compositor: a stalled render loop means a frozen picture everywhere
        age = now - self.app.last_tick
        if age > 10:
            if not self.stall["alerted"]:
                self.stall["alerted"] = True
                self.events.add("error", f"Multiview picture stalled ({age:.0f} s without a new frame)",
                                kind="stall")
                if on_stall:
                    self.alert(f"❌ Multiview picture stalled ({age:.0f} s without a new frame)")
        elif self.stall["alerted"]:
            self.stall["alerted"] = False
            self.events.add("info", "Multiview picture running again", kind="stall")
            if recovery and on_stall:
                self.alert("✅ Multiview picture running again")
        # program output
        o = self.app.output
        perr = o.error if (o.sink is not None and not o.ok) else ""
        if perr != self.outs.get("program", ""):
            if perr:
                self.events.add("error", f"Multiview {o.type.upper()} output: {perr}", kind="output")
                if on_output:
                    self.alert(f"⚠️ Multiview {o.type.upper()} output failed: {perr}")
            else:
                self.events.add("info", "Multiview output working again", kind="output")
            self.outs["program"] = perr

    def health(self, ch=None, feeds=False):
        """-> (http status, body) for /health (Uptime Kuma etc.)."""
        now = time.monotonic()
        stalled = now - self.app.last_tick > 10
        chans = []
        for inp, st in zip(self.app.inputs, self.ch):
            chans.append({"ch": inp.idx + 1, "configured": bool(inp.url), "state": inp.state,
                          "for_s": int(now - st["since"]) if inp.url else 0})
        problems = ["compositor stalled"] if stalled else []
        o = self.app.output
        if o.sink is not None and not o.ok:
            problems.append("multiview output failing")
        if ch is not None:
            if not 1 <= ch <= len(chans):
                return 404, {"status": "error", "problems": ["no such channel"]}
            c = chans[ch - 1]
            if c["configured"] and c["state"] != STATE_LIVE:
                problems.append(f"CH{ch} {c['state']}")
        elif feeds:
            problems += [f"CH{c['ch']} {c['state']}" for c in chans
                         if c["configured"] and c["state"] != STATE_LIVE]
        body = {"status": "ok" if not problems else "problem", "problems": problems,
                "version": VERSION, "uptime_s": int(now - self.app.started), "channels": chans}
        return (200 if not problems else 503), body


# ----------------------------------------------------------------------------

STATE_STYLE = {
    STATE_LIVE: ("LIVE", (31, 157, 85)),
    STATE_OFFLINE: ("NO SIGNAL", (192, 41, 43)),
    STATE_CONNECTING: ("CONNECTING", (214, 137, 16)),
    STATE_UNSET: ("NOT SET", (90, 90, 90)),
    STATE_STANDBY: ("STANDBY", (52, 86, 128)),
}

METER_FLOOR = -60.0
METER_ZONES = [(-18.0, (40, 200, 90), (18, 60, 30)),     # up to -18 dBFS: green
               (-6.0, (240, 190, 40), (70, 58, 16)),     # -18 .. -6: amber
               (0.0, (235, 50, 45), (72, 22, 20))]       # -6 .. 0: red
METER_TICKS = (0, -6, -12, -18, -24, -36, -48)


class Meter:
    """Vertical peak meter (2 channels, or n with all-channel meters) in UYVY, rendered from
    two precomputed images."""

    def __init__(self, layout, font, n=2):
        base = layout.meter_w
        self.n, self.h = n, layout.meter_h
        if n == 2:
            self.w = w = base
            bw = even(w * 0.3)
            gap = even((w - 2 * bw) / 3)
            self.bars = [(gap, bw), (w - gap - bw, bw)]
        else:                                   # narrower bars, strip grows with the count
            bw = max(2, int(base * 0.18) // 2 * 2)
            gap = max(2, int(base * 0.08) // 2 * 2)
            self.w = w = n * bw + (n + 1) * gap
            self.bars = [(gap + k * (bw + gap), bw) for k in range(n)]
        h = self.h
        self.label_h = max(12, even(base * 0.4))
        self.top = even(h * 0.02) + 2
        self.bar_h = h - self.label_h - self.top
        self.unlit = rgb_to_uyvy(self._draw(font, lit=False))
        self.lit = rgb_to_uyvy(self._draw(font, lit=True))
        self.absent = rgb_to_uyvy(self._draw_absent(font))
        self.white = rgb_to_uyvy(np.full((2, w, 3), 235, np.uint8))

    def _y(self, db):
        """dB -> row (inside full meter image) of the top of a bar at that level."""
        frac = (min(0.0, max(METER_FLOOR, db)) - METER_FLOOR) / -METER_FLOOR
        return self.top + self.bar_h - int(round(frac * self.bar_h))

    def _draw(self, font, lit):
        im = Image.new("RGB", (self.w, self.h), (10, 10, 12))
        d = ImageDraw.Draw(im)
        lo = METER_FLOOR
        for hi, on, off in METER_ZONES:
            for x, bw in self.bars:
                d.rectangle([x, self._y(hi), x + bw - 1, self._y(lo) - 1], fill=on if lit else off)
            lo = hi
        for (xa, wa), (xb, _) in zip(self.bars, self.bars[1:]):     # ticks between bars
            if xb - (xa + wa) < 3:
                continue
            for t in METER_TICKS:
                y = self._y(t)
                d.line([xa + wa + 1, y, xb - 2, y], fill=(150, 150, 150))
        step = self.bars[1][0] - self.bars[0][0] if self.n > 1 else self.w
        f = font(max(8, min(self.label_h - 2, step + 2)))
        for (x, bw), txt in zip(self.bars, [str(k + 1) for k in range(self.n)]):
            d.text((x + bw // 2, self.h - self.label_h // 2), txt, font=f, fill=(200, 200, 200), anchor="mm")
        return np.asarray(im)

    def _draw_absent(self, font):
        im = Image.new("RGB", (self.w, self.h), (10, 10, 12))
        d = ImageDraw.Draw(im)
        f = font(max(10, int(self.w * 0.28)))
        cx = self.w // 2
        for k, ch in enumerate("NO AUDIO"):
            d.text((cx, self.h // 2 + int((k - 3.5) * getattr(f, "size", 10) * 1.15)), ch, font=f,
                   fill=(220, 70, 60), anchor="mm")
        return np.asarray(im)

    def render(self, levels, holds):
        out = self.unlit.copy()
        for (x, bw), db, hold in zip(self.bars, levels, holds):
            c0, c1 = 2 * x, 2 * (x + bw)
            y = self._y(db)
            bottom = self.top + self.bar_h
            if y < bottom:
                out[y:bottom, c0:c1] = self.lit[y:bottom, c0:c1]
            if hold > METER_FLOOR:
                yh = max(self.top, self._y(hold) - 1)
                out[yh:yh + 2, c0:c1] = self.white[:, c0:c1]
        return out


class Renderer:
    def __init__(self, layout, font_path):
        self.L = layout
        self.font_path = font_path
        self.cache = {}
        self.meter = Meter(layout, self.font)
        self.meters = {2: self.meter}

    def meter_for(self, n):
        """Meter for n channels (built on first use)."""
        if n not in self.meters:
            self.meters[n] = Meter(self.L, self.font, n)
        return self.meters[n]

    def font(self, size):
        key = ("font", size)
        if key not in self.cache:
            for path in [self.font_path] + FONT_FALLBACKS:
                try:
                    self.cache[key] = ImageFont.truetype(path, size)
                    break
                except Exception:
                    continue
            else:
                try:
                    self.cache[key] = ImageFont.load_default(size)
                except TypeError:                 # Pillow < 10.1
                    self.cache[key] = ImageFont.load_default()
        return self.cache[key]

    def _cached(self, key, fn):
        img = self.cache.get(key)
        if img is None:
            if len(self.cache) > 400:
                self.cache = {k: v for k, v in self.cache.items() if k[0] == "font"}
            img = fn()
            self.cache[key] = img
        return img

    def label(self, name, state, right, reserve_left=0, reserve_right=0, video_above=True):
        def make():
            L = self.L
            w, h = L.tile_w - reserve_left - reserve_right, L.label_h
            im = Image.new("RGB", (w, h), (18, 18, 20))
            d = ImageDraw.Draw(im)
            text, color = STATE_STYLE[state]
            # tally-coloured stripe on the edge that faces this label's own picture
            sy = 0 if video_above else h - 3
            d.rectangle([0, sy, w, sy + 2], fill=color)
            fs = int(h * 0.5)
            f = self.font(fs)
            pad = int(h * 0.25)
            tw = d.textlength(text, font=f)
            d.rectangle([pad, pad // 2, pad + tw + 2 * pad, h - pad // 2], fill=color)
            d.text((2 * pad, h // 2), text, font=f, fill=(255, 255, 255), anchor="lm")
            x = int(pad + tw + 3 * pad)
            rf = self.font(int(h * 0.4))
            # info text may use at most ~70% of the bar; the name gets the rest.
            # Shorten from the middle so the received fps (last part) always stays visible.
            head, sep, tail = right.rpartition("  ·  ")
            rt = right
            while head and d.textlength(rt, font=rf) > (w - x) * 0.7:
                head = head[:-2]
                rt = head + "…" + sep + tail
            rw = d.textlength(rt, font=rf) if rt else 0
            d.text((w - pad - rw, h // 2), rt, font=rf, fill=(170, 170, 170), anchor="lm")
            nm = name
            maxw = w - x - rw - 3 * pad
            while nm and d.textlength(nm, font=f) > maxw:
                nm = nm[:-2] + "…" if len(nm) > 2 else ""
            d.text((x, h // 2), nm, font=f, fill=(255, 255, 255), anchor="lm")
            return rgb_to_uyvy(np.asarray(im))
        img = self._cached(("label", name, state, right, reserve_left, reserve_right, video_above), make)
        if reserve_left or reserve_right:
            full = np.empty((self.L.label_h, self.L.tile_w * 2), np.uint8)
            full[:, 0::2], full[:, 1::2] = 128, 16
            full[:, 2 * reserve_left:2 * reserve_left + img.shape[1]] = img
            return full
        return img

    def slate(self, state, detail):
        def make():
            L = self.L
            im = Image.new("RGB", (L.vid_w, L.vid_h), (28, 28, 32))
            d = ImageDraw.Draw(im)
            text, color = STATE_STYLE[state]
            if state == STATE_UNSET:
                text = "NO URL SET"
            elif state == STATE_STANDBY:
                color = (110, 150, 200)          # brighter than the tally so it reads on the slate
            f = self.font(int(L.vid_h * 0.11))
            d.text((L.vid_w // 2, L.vid_h // 2 - int(L.vid_h * 0.07)), text, font=f,
                   fill=color, anchor="mm")
            if detail:
                sf = self.font(max(12, int(L.vid_h * 0.04)))
                det = detail
                while det and d.textlength(det, font=sf) > L.vid_w * 0.86:
                    det = det[:-2] + "…"
                d.text((L.vid_w // 2, L.vid_h // 2 + int(L.vid_h * 0.06)), det, font=sf,
                       fill=(200, 200, 200), anchor="mm")
            return rgb_to_uyvy(np.asarray(im))
        return self._cached(("slate", state, detail), make)

    def slate_line(self, text):
        """Small strip under the slate text (changes every second, so kept tiny)."""
        def make():
            L = self.L
            h = even(L.vid_h * 0.07)
            w = even(L.vid_w * 0.7)
            im = Image.new("RGB", (w, h), (28, 28, 32))
            ImageDraw.Draw(im).text((w // 2, h // 2), text, font=self.font(max(11, int(h * 0.5))),
                                    fill=(130, 130, 135), anchor="mm")
            return rgb_to_uyvy(np.asarray(im))
        return self._cached(("sline", text), make)

    def _clock_fonts(self, caption):
        h = self.L.band_h
        if caption:
            return self.font(int(h * 0.5)), self.font(int(h * 0.24))
        return self.font(int(h * 0.7)), None

    def center_width(self, caption):
        """Width of the centre box; depends only on the caption so it doesn't jitter."""
        def make():
            cf, capf = self._clock_fonts(caption)
            d = ImageDraw.Draw(Image.new("RGB", (1, 1)))
            w = d.textlength("88:88:88", font=cf)
            if caption:
                w = max(w, d.textlength(caption, font=capf))
            w += self.L.band_h * 0.5
            step = 32
            return min(even(self.L.W * 0.44), int(math.ceil(w / step) * step))
        return self._cached(("cwidth", caption), make)

    def center(self, clock_text, caption):
        """Clock (and optional caption line) box for the centre band."""
        def make():
            L = self.L
            w, h = self.center_width(caption), L.band_h
            cf, capf = self._clock_fonts(caption)
            im = Image.new("RGB", (w, h), (0, 0, 0))
            d = ImageDraw.Draw(im)
            if caption:
                d.text((w // 2, int(h * 0.36)), clock_text, font=cf, fill=(245, 245, 245), anchor="mm")
                cap = caption
                while cap and d.textlength(cap, font=capf) > w - 8:
                    cap = cap[:-2] + "…"
                d.text((w // 2, int(h * 0.8)), cap, font=capf, fill=(255, 196, 70), anchor="mm")
            else:
                d.text((w // 2, h // 2), clock_text, font=cf, fill=(245, 245, 245), anchor="mm")
            return rgb_to_uyvy(np.asarray(im))
        return self._cached(("center", clock_text, caption), make)


class App:
    def __init__(self, config_path, overrides=None):
        self.config_path = config_path
        self.cfg = self._load()
        for (section, key), v in (overrides or {}).items():     # command line wins over the file
            self.cfg[section][key] = v
        o = self.cfg["output"]
        self.layout = Layout(o["width"], o["height"])
        self.fps = float(o["fps"])
        self.renderer = Renderer(self.layout, self.cfg["font"])
        self.inputs = [Input(i, c, self) for i, c in enumerate((self.cfg["inputs"] + [{}] * 4)[:4])]
        self.clock = Clock(self.cfg)
        self.stopping = threading.Event()
        self.started = self.last_tick = time.monotonic()
        ld = str(self.cfg.get("log_dir") or "").strip()
        if ld != "-":
            ld = ld or os.path.join(os.path.dirname(os.path.abspath(config_path)), "logs")
            if not setup_file_logging(ld, float(self.cfg.get("log_max_mb") or 5),
                                      int(self.cfg.get("log_keep") or 5)):
                ld = ""
        self.log_dir = "" if ld == "-" else ld
        if self.log_dir:
            log.info("log files in %s", self.log_dir)
        self.events = EventLog(self.log_dir)
        self.watchdog = Watchdog(self)
        kind = (o.get("type") or "ndi").lower() if o.get("enabled", True) else "off"
        self.output = Output(make_sink(o), kind)
        self.mode = ""
        self.boot = secrets.token_hex(4)          # lets browsers notice a restart
        self.previews = {}
        for name, v in (self.cfg["web"].get("stream_profiles") or {}).items():
            try:
                w, h, fps, q = v
                self.previews[name] = PreviewStream(self, name, int(w), int(h), float(fps), int(q))
            except (TypeError, ValueError):
                log.error("bad web.stream_profiles entry %r: %r", name, v)
        self.frame = np.zeros((self.layout.H, self.layout.W * 2), np.uint8)
        self.frame[:, 0::2] = 128   # U/V neutral
        self.frame[:, 1::2] = 16    # Y black
        self.stats = {"render_ms": 0.0, "late_frames": 0, "frames": 0}
        self.cfg_lock = threading.Lock()
        self._snap = (0.0, b"")
        self._snap_lock = threading.Lock()
        # meter ballistics per input: displayed level, peak hold value, hold time
        self._disp = [[METER_FLOOR] * MAX_METERS for _ in range(4)]
        self._hold = [[METER_FLOOR] * MAX_METERS + [0.0] * MAX_METERS for _ in range(4)]
        self._last_t = time.monotonic()

    # -- config ------------------------------------------------------------
    def _load(self):
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if os.path.exists(self.config_path):
            with open(self.config_path, encoding="utf-8-sig") as f:
                user = json.load(f)
            for k, v in user.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        else:
            log.warning("config %s not found, creating it with defaults", self.config_path)
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.config_path)), exist_ok=True)
                fd = os.open(self.config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({k: v for k, v in cfg.items() if k != "font"}, f, indent=2)
            except OSError as e:
                log.warning("could not write %s: %s", self.config_path, e)
        # an ffmpeg.exe next to the program wins over one on PATH (Windows build)
        if cfg.get("ffmpeg") == "ffmpeg":
            local = os.path.join(APP_DIR, "ffmpeg.exe" if IS_WIN else "ffmpeg")
            if os.path.isfile(local):
                cfg["ffmpeg"] = local
        while len(cfg["inputs"]) < 4:
            cfg["inputs"].append({"name": f"Channel {len(cfg['inputs']) + 1}", "url": ""})
        if os.environ.get("MV_PORT"):
            try:
                cfg["web"]["port"] = int(os.environ["MV_PORT"])
            except ValueError:
                log.error("MV_PORT=%r is not a port number - using %s", os.environ["MV_PORT"],
                          cfg["web"].get("port"))
        if os.environ.get("MV_ALERT_WEBHOOK"):
            cfg["alerts"]["webhook_url"] = os.environ["MV_ALERT_WEBHOOK"].strip()
        return cfg

    def save_inputs(self, items, caption=None):
        self.save_settings({"inputs": items, "caption": caption})

    def set_program_output(self, enabled, kind, name):
        """Switch the whole-multiview NDI/OMT output at runtime."""
        o = self.cfg["output"]
        if (bool(o.get("enabled")) == enabled and str(o.get("type") or "").lower() == kind
                and o.get("name") == name):
            return
        o.update(enabled=enabled, type=kind, name=name)
        old = self.output
        self.output = Output(make_sink(o), kind if enabled else "off")
        old.stop()
        log.info("multiview network output: %s", f"{kind.upper()} {name!r}" if enabled else "off")

    def save_settings(self, body):
        """Settings from the web UI: channels (+ their outputs), clock text / time zone and
        the multiview output. Everything is validated before anything is applied."""
        items = body.get("inputs", [])
        if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
            raise ValueError("expected a list of {name, url}")
        caption, tz, prog = body.get("caption"), body.get("timezone"), body.get("output")
        alerts = body.get("alerts")
        if alerts is not None:
            if not isinstance(alerts, dict):
                raise ValueError("bad alert settings")
            hook = str(alerts.get("webhook_url") or "").strip()[:500]
            if hook and not hook.lower().startswith(("https://", "http://")):
                raise ValueError("Alert webhook URL must start with https://")
            try:
                after_s = max(5, min(3600, int(alerts.get("after_s", 30))))
            except (TypeError, ValueError):
                raise ValueError("Alert delay must be a number of seconds")
            cur = self.cfg.get("alerts") or {}
            new = {**cur, "webhook_url": hook, "after_s": after_s}
            for k in ALERT_FLAGS:                 # missing = keep the current setting
                new[k] = bool(alerts.get(k, cur.get(k, True)))
            chs = alerts.get("channels")
            if isinstance(chs, list):
                new["channels"] = [{"down": bool(c.get("down", True)), "live": bool(c.get("live", False))}
                                   if isinstance(c, dict) else chan_alerts(cur, i)
                                   for i, c in enumerate(chs[:4])]
            alerts = new
        clean = []
        for i, item in enumerate(items[:4]):
            name = str(item.get("name", "")).strip()[:60]
            url = str(item.get("url", "")).strip()[:1000]
            changed = i >= len(self.inputs) or url != self.inputs[i].url
            if changed and url and not url.lower().startswith(ALLOWED_SCHEMES):
                raise ValueError(f"Input {i + 1}: URL must start with rtmp://, srt://, https:// …")
            if changed and any(c in url for c in "\r\n\t "):
                raise ValueError(f"Input {i + 1}: URL contains spaces")
            out = normalize_out(item["out"], i) if isinstance(item.get("out"), dict) else None
            buf = None
            if item.get("buffer_ms") is not None:
                try:
                    buf = max(0, min(MAX_BUFFER_MS, int(item["buffer_ms"])))
                except (TypeError, ValueError):
                    raise ValueError(f"Input {i + 1}: buffer must be a number of milliseconds")
            mch = None
            if item.get("meter_channels") is not None:
                try:
                    mch = MAX_METERS if int(item["meter_channels"]) > 2 else 2
                except (TypeError, ValueError):
                    raise ValueError(f"Input {i + 1}: audio meters must be 2 or 8")
            clean.append((name, url, out, buf, mch))
        if tz is not None:
            tz = str(tz).strip()[:64]
            load_timezone(tz)
        if prog is not None:
            if not isinstance(prog, dict):
                raise ValueError("bad output settings")
            pkind = str(prog.get("type") or "omt").strip().lower()
            if pkind not in ("ndi", "omt"):
                raise ValueError("Multiview output must be NDI or OMT")
            penabled = bool(prog.get("enabled"))
            pname = " ".join(str(prog.get("name") or "").split())[:60] or "RTMP Multiview"
        with self.cfg_lock:
            for i, (name, url, out, buf, mch) in enumerate(clean):
                inp = self.inputs[i]
                inp.update(name, url)
                entry = {**self.cfg["inputs"][i], "name": name, "url": url}
                if buf is not None:
                    entry["buffer_ms"] = buf
                restart = False
                if mch is not None:
                    restart = mch != inp.meter_channels()       # different meter filter
                    entry["meter_channels"] = mch
                if out is not None:
                    if inp.chan.configure(out):
                        restart = True
                    entry["out"] = out
                self.cfg["inputs"][i] = entry
                inp.cfg_in = entry
                if restart:
                    inp.restart_attempt()
            if tz is not None:
                self.clock.set_timezone(tz)
                self.cfg["clock_timezone"] = tz
            if prog is not None:
                self.set_program_output(penabled, pkind, pname)
            if alerts is not None:
                self.cfg["alerts"] = alerts
            # write back only what was in the file plus the inputs, keep the file mode 600
            on_disk = {}
            if os.path.exists(self.config_path):
                with open(self.config_path, encoding="utf-8-sig") as f:
                    on_disk = json.load(f)
            on_disk["inputs"] = self.cfg["inputs"]
            if caption is not None:
                caption = " ".join(str(caption).split())[:80]
                self.cfg["clock_caption"] = caption
                on_disk["clock_caption"] = caption
            if tz is not None:
                on_disk["clock_timezone"] = tz
            if prog is not None:
                od = on_disk.get("output") if isinstance(on_disk.get("output"), dict) else {}
                od.update(enabled=penabled, type=pkind, name=pname)
                on_disk["output"] = od
            if alerts is not None:
                on_disk["alerts"] = alerts
            tmp = self.config_path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(on_disk, f, indent=2)
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.config_path)

    # -- main loop ---------------------------------------------------------
    def _meter_levels(self, i, inp, now, dt):
        lv = inp.levels()
        disp, hold = self._disp[i], self._hold[i]
        n = len(lv)
        for ch in range(n):
            v = max(METER_FLOOR, lv[ch])
            disp[ch] = v if v >= disp[ch] else max(v, disp[ch] - 24.0 * dt)   # 24 dB/s fall
            if v >= hold[ch] or now - hold[MAX_METERS + ch] > 1.5:
                hold[ch], hold[MAX_METERS + ch] = v, now
        return disp[:n], hold[:n]

    def compose(self):
        L, R, fr = self.layout, self.renderer, self.frame
        now = time.monotonic()
        dt, self._last_t = now - self._last_t, now
        meters = self.cfg.get("audio_meters", True)
        show_clock = self.cfg.get("clock", True)
        caption = str(self.cfg.get("clock_caption") or "").strip()
        box_w = R.center_width(caption) if (show_clock or caption) else 0
        res = box_w // 2
        for i, inp in enumerate(self.inputs):
            vx, vy = L.video_pos[i]
            state = inp.state
            tile = inp.playout(dt) if state == STATE_LIVE else None
            if state == STATE_LIVE and tile is None:
                state = STATE_CONNECTING            # stream is in, buffer still filling
            if tile is not None:
                blit(fr, tile, vx, vy)
                if meters:
                    mx, my = L.meter_pos[i]
                    if inp.has_audio is False:
                        blit(fr, R.meter.absent, mx, my)
                    else:
                        disp, hold = self._meter_levels(i, inp, now, dt)
                        mt = R.meter_for(len(disp))
                        blit(fr, mt.render(disp, hold), mx + L.meter_w - mt.w, my)
            else:
                if state == STATE_OFFLINE:
                    detail = inp.last_error or "No signal"
                    sub = (f"down {fmt_dur(now - inp.down_since)}  ·  retrying every "
                           f"{self.cfg['reconnect_delay']:g}s") if inp.down_since else "retrying…"
                elif state == STATE_STANDBY:
                    detail = "No stream - lights up automatically when one starts"
                    sub = (f"idle {fmt_dur(now - inp.down_since)}  ·  checking every "
                           f"{max(5.0, float(self.cfg.get('standby_retry') or 60)):g}s")
                elif state == STATE_CONNECTING:
                    detail = "Buffering…" if inp.state == STATE_LIVE else "Waiting for stream…"
                    sub = ""
                else:
                    detail, sub = "Enter a stream URL in the web UI", ""
                blit(fr, R.slate(state, detail), vx, vy)
                if sub:
                    s = R.slate_line(sub)
                    blit(fr, s, even(vx + (L.vid_w - s.shape[1] // 2) // 2),
                         vy + L.vid_h // 2 + even(L.vid_h * 0.13))
            right = ""
            if state == STATE_LIVE:
                parts = [p for p in (inp.info, inp.audio_info if inp.has_audio else
                                     ("no audio" if inp.has_audio is False else "")) if p]
                parts.append(f"{inp.measured_fps:.1f} fps")
                right = "  ·  ".join(parts)
            lx, ly = L.label_pos[i]
            # keep room on the inner side of every label bar for the centre clock box
            blit(fr, R.label(inp.name, state, right,
                             reserve_left=res if i % 2 == 1 else 0,
                             reserve_right=res if i % 2 == 0 else 0, video_above=i < 2), lx, ly)
        if box_w:
            c = R.center(self.clock.strftime("%H:%M:%S") if show_clock else "", caption)
            blit(fr, c, even((L.W - box_w) // 2), L.band_y)

    def _rate(self, sinks, previews=()):
        """Frame rate for this frame: full while anything is live, idle_fps when every feed is
        empty, standby_fps when all are in standby. With nobody watching or receiving it only
        composes a few frames a second for snapshots. Web viewers alone need at most the
        fastest stream profile's rate."""
        if not sinks and not previews:
            return min(self.fps, 2.0), "nobody watching"
        cap = self.fps if sinks else min(self.fps, max(p.fps for p in previews))
        idle = float(self.cfg.get("idle_fps") or 0)
        if idle <= 0 or any(i.state == STATE_LIVE for i in self.inputs):
            return cap, "live"
        sb = float(self.cfg.get("standby_fps") or 0)
        if sb > 0 and all(i.state in (STATE_STANDBY, STATE_UNSET) for i in self.inputs):
            return min(cap, idle, sb), "standby (power saving)"
        return min(cap, idle), "idle (no live feeds)"

    def run(self):
        for inp in self.inputs:
            inp.start()
        self.watchdog.start()
        t_next = time.monotonic()
        log.info("running %dx%d @ %g fps (idle %s fps), output=%s",
                 self.layout.W, self.layout.H, self.fps, self.cfg.get("idle_fps"), self.output.type)
        started = beat = time.monotonic()
        while not self.stopping.is_set():
            t0 = time.monotonic()
            if t0 - beat >= 3600:                # hourly heartbeat: helps diagnose crashes
                beat = t0
                log.info("alive %s · memory %s · %d threads · mode %s · %s",
                         fmt_dur(t0 - started), rss_text(), threading.active_count(), self.mode,
                         ", ".join(f"{i.idx + 1}:{i.state}" for i in self.inputs))
            sinks = [self.output] if self.output.active else []
            previews = [p for p in self.previews.values() if p.active]
            rate, self.mode = self._rate(sinks, previews)
            period = 1.0 / rate
            try:
                self.compose()
            except Exception:
                log.exception("compose failed")
            if sinks or previews:
                f = self.frame.copy()            # one copy, shared read-only by all outputs
                for s in sinks:
                    s.write(f)
                for p in previews:
                    p.submit(f, t0)
            for p in self.previews.values():
                p.maintain(t0)
            self.last_tick = time.monotonic()
            dt = (self.last_tick - t0) * 1000
            self.stats["render_ms"] = self.stats["render_ms"] * 0.98 + dt * 0.02
            self.stats["frames"] += 1
            t_next += period
            delay = t_next - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                if delay < -period:
                    self.stats["late_frames"] += 1
                if delay < -0.25:            # fell far behind: resync
                    t_next = time.monotonic()
        for inp in self.inputs:
            inp.stop()
        self.output.stop()
        for p in self.previews.values():
            p.stop()
        self.watchdog.stopped()

    def snapshot_jpeg(self, quality=75, max_age=0.2):
        """Preview JPEG, shared between all viewers and regenerated at most 5x per second."""
        with self._snap_lock:
            t, data = self._snap
            now = time.monotonic()
            if now - t < max_age and data:
                return data
            rgb = uyvy_to_rgb_half(self.frame)
            buf = io.BytesIO()
            Image.fromarray(rgb).save(buf, "JPEG", quality=quality)
            self._snap = (now, buf.getvalue())
            return self._snap[1]

    def config_view(self, auth):
        """Settings for the admin panel - the only place stream URLs (keys) are sent out."""
        o = self.cfg["output"]
        return {
            "inputs": [{"index": i.idx + 1, "name": i.name, "url": i.url, "state": i.state,
                        "buffer_ms": int(round(i.buffer_s() * 1000)),
                        "meter_channels": i.meter_channels(),
                        "out": i.chan.config()} for i in self.inputs],
            "max_buffer_ms": MAX_BUFFER_MS,
            "caption": self.cfg.get("clock_caption") or "",
            "timezone": self.clock.tz_name,
            "open": auth.open, "separate_admin": bool(auth.admin_pw),
            "output": {"enabled": bool(o.get("enabled")), "type": (o.get("type") or "omt").lower(),
                       "name": o.get("name")},
            "formats": FORMAT_PRESETS,
            "alerts": {"webhook_url": (self.cfg.get("alerts") or {}).get("webhook_url"),
                       "after_s": (self.cfg.get("alerts") or {}).get("after_s"),
                       **{k: (self.cfg.get("alerts") or {}).get(k, True) for k in ALERT_FLAGS},
                       "channels": [chan_alerts(self.cfg.get("alerts") or {}, i.idx) for i in self.inputs]},
            "alert_status": {"last_error": self.watchdog.alerter.last_error,
                             "last_ok": self.watchdog.alerter.last_ok},
            "log_dir": self.log_dir,
        }

    def status(self):
        o = self.output
        rate, _ = self._rate([o] if o.active else [],
                             [p for p in self.previews.values() if p.active])
        return {
            "mode": self.mode, "rate": rate,
            "viewers": sum(p.viewers for p in self.previews.values()),
            "boot": self.boot,
            "output": {"type": o.type, "name": self.cfg["output"]["name"],
                       "size": f"{self.layout.W}x{self.layout.H}", "fps": self.fps,
                       "enabled": o.sink is not None,
                       "running": o.ok, "error": o.error, "connections": o.conns,
                       "sent": o.sent, "dropped": o.dropped,
                       "render_ms": round(self.stats["render_ms"], 2),
                       "late_frames": self.stats["late_frames"]},
            "inputs": [i.status() for i in self.inputs],
            "tiles": [[round(x / self.layout.W, 4), round(y / self.layout.H, 4),
                       round(self.layout.vid_w / self.layout.W, 4),
                       round(self.layout.vid_h / self.layout.H, 4)]
                      for x, y in self.layout.video_pos],
            "audio_monitor": bool(self.cfg.get("audio_monitor", True)),
            "listeners": sum(i.monitor.listeners() for i in self.inputs),
            "caption": self.cfg.get("clock_caption") or "",
            "standby_retry": max(5.0, float(self.cfg.get("standby_retry") or 60)),
            "time": self.clock.strftime("%H:%M:%S"),
            "clock": self.clock.status(),
        }


# ----------------------------------------------------------------------------
# Live stream for the web UI (MJPEG, encoded only while somebody watches)
# ----------------------------------------------------------------------------

class PreviewStream:
    """Turns the composited frames into an MJPEG stream for browsers.

    One ffmpeg process per quality profile. It starts when the first viewer connects and
    stops a few seconds after the last one leaves, so it costs nothing while nobody watches.
    Every viewer always gets the newest JPEG; a slow connection simply skips frames."""

    IDLE_STOP_S = 10.0

    def __init__(self, app, name, w, h, fps, q):
        self.app, self.name = app, name
        self.w, self.h = even(w), even(h)
        self.fps = max(1.0, min(float(fps), 60.0))
        self.q = max(2, min(int(q), 31))
        self.viewers = 0
        self.jpeg, self.seq = None, 0
        self.cv = threading.Condition()       # a new JPEG is available
        self.wcv = threading.Condition()      # a new raw frame for the encoder
        self._pending = None
        self.proc = None
        self._last_submit = 0.0
        self._idle_since = None

    @property
    def active(self):
        return self.viewers > 0 and self.proc is not None

    def acquire(self):
        with self.cv:
            self.viewers += 1
            self._idle_since = None
            if self.proc is None or self.proc.poll() is not None:
                self._start()

    def release(self):
        with self.cv:
            self.viewers = max(0, self.viewers - 1)
            if self.viewers == 0:
                self._idle_since = time.monotonic()

    def _start(self):
        L = self.app.layout
        vf = ("format=yuvj420p" if (self.w, self.h) == (L.W, L.H)
              else f"scale={self.w}:{self.h}:flags=area,format=yuvj420p")
        cmd = [self.app.cfg["ffmpeg"], "-hide_banner", "-loglevel", "error",
               "-filter_threads", "1",
               "-f", "rawvideo", "-pix_fmt", "uyvy422", "-s", f"{L.W}x{L.H}",
               "-framerate", f"{self.fps:g}", "-i", "pipe:0",
               "-vf", vf, "-c:v", "mjpeg", "-q:v", str(self.q), "-threads", "2",
               "-f", "mjpeg", "pipe:1"]
        try:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0)
        except OSError as e:
            log.error("web stream '%s': cannot start ffmpeg: %s", self.name, e)
            self.proc = None
            return
        log.info("web stream '%s' started (%dx%d @ %g fps)", self.name, self.w, self.h, self.fps)
        self._last_submit = 0.0
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True,
                         name=f"mjpeg-out-{self.name}").start()
        threading.Thread(target=self._writer, args=(self.proc,), daemon=True,
                         name=f"mjpeg-in-{self.name}").start()

    def submit(self, frame, now):
        """Called by the compositor with each new frame; keeps only what the profile's fps needs
        (on average exactly fps, also when the compositor runs at a rate that isn't a multiple)."""
        period = 1.0 / self.fps
        if now + 0.002 < self._last_submit:
            return
        # next due time; resync if we fell more than a frame behind
        self._last_submit = max(self._last_submit + period, now - period + 0.002)
        with self.wcv:
            self._pending = frame
            self.wcv.notify()

    def _writer(self, proc):
        while proc.poll() is None:
            with self.wcv:
                if self._pending is None:
                    self.wcv.wait(0.5)
                f, self._pending = self._pending, None
            if f is None:
                continue
            try:
                proc.stdin.write(f.data)
            except (BrokenPipeError, OSError, ValueError):
                break

    def _reader(self, proc):
        # ffmpeg's mjpeg output is a plain concatenation of JPEG files: cut at SOI/EOI markers
        # (0xFFD9 cannot occur inside the entropy-coded data, it is byte-stuffed there)
        buf = bytearray()
        while True:
            try:
                chunk = proc.stdout.read(262144)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            buf += chunk
            while True:
                s = buf.find(b"\xff\xd8")
                if s < 0:
                    del buf[:-1]
                    break
                e = buf.find(b"\xff\xd9", s + 2)
                if e < 0:
                    if s:
                        del buf[:s]
                    break
                jpg = bytes(buf[s:e + 2])
                del buf[:e + 2]
                with self.cv:
                    self.jpeg = jpg
                    self.seq += 1
                    self.cv.notify_all()
        with self.cv:
            self.cv.notify_all()

    def wait_next(self, last_seq, timeout=5.0):
        with self.cv:
            if self.seq == last_seq:
                self.cv.wait(timeout)
            return self.seq, self.jpeg

    def maintain(self, now):
        p = self.proc
        if p is None:
            return
        if p.poll() is not None:                 # encoder died: restart if still watched
            self.proc = None
            if self.viewers:
                log.warning("web stream '%s' encoder exited, restarting", self.name)
                with self.cv:
                    self._start()
            return
        if self.viewers == 0 and self._idle_since and now - self._idle_since > self.IDLE_STOP_S:
            self.stop()

    def stop(self):
        p, self.proc = self.proc, None
        if p:
            for f in (p.stdin.close, p.kill):
                try:
                    f()
                except Exception:
                    pass
            log.info("web stream '%s' stopped (no viewers)", self.name)


# ----------------------------------------------------------------------------
# Web authentication
# ----------------------------------------------------------------------------

PBKDF2_ITERATIONS = 300_000


def rss_text():
    """Resident memory of this process (Linux), for the heartbeat log line."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return f"{int(line.split()[1]) // 1024} MB"
    except OSError:
        pass
    return "n/a"


def hash_password(password):
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(PBKDF2_ITERATIONS, base64.b64encode(salt).decode(),
                                           base64.b64encode(dk).decode())


def verify_password(password, stored):
    if not stored or not isinstance(password, str):
        return False
    if stored.startswith("pbkdf2_sha256$"):
        try:
            _, it, salt, dk = stored.split("$")
            calc = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(it))
            return hmac.compare_digest(calc, base64.b64decode(dk))
        except (ValueError, TypeError):
            return False
    return hmac.compare_digest(password.encode(), stored.encode())


class Auth:
    """Password login with server-side sessions (cookie holds a random token only).

    Roles: with only `password` set, everyone who logs in may also change settings. With
    `admin_password` set, the settings need that password, and admin rights expire after
    admin_minutes of not using them. No password at all = open access (trusted LAN only)."""

    COOKIE = "mv_session"

    def __init__(self, wcfg):
        self.view_pw = os.environ.get("MV_PASSWORD") or str(wcfg.get("password") or "")
        self.admin_pw = os.environ.get("MV_ADMIN_PASSWORD") or str(wcfg.get("admin_password") or "")
        self.open = not self.view_pw and not self.admin_pw
        env = os.environ.get("MV_PUBLIC_VIEW")
        pv = env if env is not None else wcfg.get("public_view", False)
        self.public = (not self.open) and str(pv).strip().lower() in ("1", "true", "yes", "on")
        self.session_s = max(0.1, float(wcfg.get("session_hours") or 168)) * 3600
        self.admin_s = max(1.0, float(wcfg.get("admin_minutes") or 30)) * 60
        self.sessions = {}            # sha256(token) -> {"exp": t, "admin_until": t}
        self.failures = {}            # ip -> (count, locked_until, first_failure)
        self.lock = threading.Lock()

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def locked_for(self, ip):
        with self.lock:
            f = self.failures.get(ip)
            return max(0.0, f[1] - time.monotonic()) if f else 0.0

    def login(self, password, ip, old_token=None):
        """-> (token, None) on success, (None, message) on failure."""
        wait = self.locked_for(ip)
        if wait > 0:
            return None, f"Too many failed attempts. Try again in {int(wait) + 1} s."
        is_admin = bool(self.admin_pw) and verify_password(password, self.admin_pw)
        ok = is_admin or (bool(self.view_pw) and verify_password(password, self.view_pw))
        now = time.monotonic()
        if not ok:
            with self.lock:
                cnt, until, first = self.failures.get(ip, (0, 0.0, now))
                if now - first > 900:
                    cnt, first = 0, now
                cnt += 1
                if cnt >= 5:                       # 30 s, 60 s, 120 s ... up to 15 min
                    until = now + min(900.0, 30.0 * 2 ** (cnt - 5))
                if len(self.failures) > 10000:
                    self.failures.clear()
                self.failures[ip] = (cnt, until, first)
            log.warning("web: failed login from %s", ip)
            time.sleep(0.4)
            return None, "Wrong password."
        token = secrets.token_urlsafe(32)
        with self.lock:
            self.failures.pop(ip, None)
            if old_token:
                self.sessions.pop(self._key(old_token), None)
            if len(self.sessions) > 2000:
                self.sessions = {k: v for k, v in self.sessions.items() if v["exp"] > now}
            self.sessions[self._key(token)] = {"exp": now + self.session_s,
                                               "admin_until": now + self.admin_s if is_admin else 0.0}
        log.info("web: login from %s (%s)", ip, "admin" if is_admin or not self.admin_pw else "viewer")
        return token, None

    def session(self, token, touch=True):
        if not token:
            return None
        now = time.monotonic()
        with self.lock:
            s = self.sessions.get(self._key(token))
            if not s:
                return None
            if s["exp"] < now:
                self.sessions.pop(self._key(token), None)
                return None
            if touch:
                s["exp"] = now + self.session_s
            return s

    def is_admin(self, s, touch=False):
        if self.open or not self.admin_pw:
            return True
        now = time.monotonic()
        if s and s["admin_until"] > now:
            if touch:
                s["admin_until"] = now + self.admin_s
            return True
        return False

    def logout(self, token):
        if token:
            with self.lock:
                self.sessions.pop(self._key(token), None)


class TrustedProxies:
    """IPs / networks / hostnames of reverse proxies whose X-Forwarded-* headers we believe."""

    def __init__(self, entries):
        self.entries = [str(e).strip() for e in entries if str(e).strip()]
        self.nets, self.t = [], 0.0

    def trusted(self, ip):
        if not self.entries:
            return False
        if time.monotonic() - self.t > 60:          # re-resolve hostnames once a minute
            nets = []
            for e in self.entries:
                try:
                    nets.append(ipaddress.ip_network(e, strict=False))
                except ValueError:
                    try:
                        for info in socket.getaddrinfo(e, None):
                            nets.append(ipaddress.ip_network(info[4][0]))
                    except OSError:
                        pass
            self.nets, self.t = nets, time.monotonic()
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            return False
        return any(a in n for n in self.nets)


# ----------------------------------------------------------------------------
# Web pages
# ----------------------------------------------------------------------------

LOGIN_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000"><meta name="robots" content="noindex">
<title>RTMP Multiview - sign in</title>
<style nonce="{{N}}">
:root{color-scheme:dark}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b0c0e;color:#e8e8ea;font:15px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
form{width:min(340px,90vw);background:#16171b;border:1px solid #2a2c32;border-radius:12px;padding:24px}
h1{font-size:18px;margin:0 0 16px}
input{width:100%;box-sizing:border-box;padding:12px;border-radius:8px;border:1px solid #33363d;background:#0e0f12;color:inherit;font-size:16px}
button{width:100%;margin-top:12px;padding:12px;border:0;border-radius:8px;background:#3b6ef5;color:#fff;font-weight:600;font-size:16px;cursor:pointer}
#e{color:#ff6b6b;min-height:20px;margin-top:10px;font-size:14px}
</style></head><body>
<form id="f"><h1>RTMP Multiview</h1>
<input id="p" type="password" autocomplete="current-password" placeholder="Password" autofocus required>
<button>Sign in</button><div id="e"></div></form>
<script nonce="{{N}}">
document.getElementById('f').onsubmit=async e=>{e.preventDefault();const er=document.getElementById('e');er.textContent='';
 try{const r=await fetch('api/login',{method:'POST',headers:{'Content-Type':'application/json','X-MV':'1'},
   body:JSON.stringify({password:document.getElementById('p').value})});
  if(r.ok){location.replace('./');return}
  const j=await r.json().catch(()=>({}));er.textContent=j.error||('Error '+r.status)}
 catch(x){er.textContent='Cannot reach the server'}};
</script></body></html>"""

VIEWER_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000"><meta name="robots" content="noindex">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="Multiview">
<link rel="manifest" href="manifest.webmanifest">
<title>RTMP Multiview</title>
<style nonce="{{N}}">
:root{color-scheme:dark;--fg:#e8e8ea;--mut:#9a9ca3;--card:#16171b;--line:#2a2c32}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#000;color:var(--fg);font:14px/1.4 system-ui,-apple-system,"Segoe UI",sans-serif}
body{overflow:hidden}
#stage{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:#000}
#mv{max-width:100%;max-height:100%;display:block;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
#list{display:none}
#tiles{position:absolute;left:0;top:0;width:0;height:0;pointer-events:none}
.ring{position:absolute;border:3px solid #28c85a;border-radius:2px;display:none;pointer-events:none}
.ring.on{display:block}
.spk{position:absolute;pointer-events:auto;padding:0;border-radius:50%;border:1px solid rgba(255,255,255,.3);background:rgba(10,10,12,.6);
 color:#fff;display:flex;align-items:center;justify-content:center;cursor:pointer;transition:opacity .4s,background .15s;-webkit-tap-highlight-color:transparent}
.spk svg,.spk2 svg{width:58%;height:58%;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.spk:hover{background:rgba(40,40,46,.85)}
.spk.on,.spk2.on{background:#1f9d55;border-color:#1f9d55;opacity:1!important}
.spk.na:not(.on){opacity:.5}
body.idle .spk:not(.on){opacity:0;pointer-events:none}
.spk2{width:40px;height:40px;border-radius:50%;border:1px solid var(--line);background:rgba(255,255,255,.06);color:var(--fg);padding:0;cursor:pointer;
 display:flex;align-items:center;justify-content:center;-webkit-tap-highlight-color:transparent}
.spk2.na:not(.on){opacity:.5}
#hud{position:fixed;right:max(12px,env(safe-area-inset-right));bottom:max(12px,env(safe-area-inset-bottom));display:flex;gap:4px;align-items:center;
 padding:5px;border-radius:12px;background:rgba(20,21,25,.8);backdrop-filter:blur(8px);-webkit-backdrop-filter:blur(8px);transition:opacity .4s;z-index:5}
body.idle #hud{opacity:0;pointer-events:none}
body.idle{cursor:none}
.btn{height:38px;min-width:38px;padding:0 10px;border:0;border-radius:8px;background:transparent;color:var(--fg);font:inherit;font-size:13px;cursor:pointer;
 display:inline-flex;align-items:center;justify-content:center;gap:6px}
.btn:hover{background:rgba(255,255,255,.1)}
.btn svg{width:19px;height:19px;fill:none;stroke:currentColor;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
select.btn{background:rgba(255,255,255,.07);appearance:none;-webkit-appearance:none;padding:0 12px}
#dot{width:9px;height:9px;border-radius:50%;background:#28c85a;margin:0 8px 0 6px;flex:none}
#dot.bad{background:#eb322d}
#banner{position:fixed;top:max(12px,env(safe-area-inset-top));left:50%;transform:translateX(-50%);background:#c0292b;color:#fff;padding:8px 14px;
 border-radius:8px;font-weight:600;display:none;z-index:6;white-space:nowrap}
#banner.show{display:block}
.pill{font-size:11px;font-weight:700;padding:3px 7px;border-radius:5px;color:#fff;white-space:nowrap}
.live{background:#1f9d55}.offline{background:#c0292b}.connecting{background:#d68910}.unset{background:#5a5a5a}.standby{background:#345680}
@media (orientation:portrait) and (max-width:900px){
 body{overflow:auto}
 #stage{position:relative;inset:auto;width:100%;aspect-ratio:16/9;padding-top:env(safe-area-inset-top)}
 #mv{width:100%;max-height:none}
 #list{display:block;padding:10px 12px calc(84px + env(safe-area-inset-bottom))}
 #hud{left:50%;right:auto;transform:translateX(-50%)}
}
.row{display:grid;grid-template-columns:auto 1fr auto;gap:6px 10px;align-items:center;padding:12px;margin-bottom:8px;background:var(--card);border:1px solid var(--line);border-radius:10px}
.nm{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{grid-column:1/-1;color:var(--mut);font-size:12.5px;word-break:break-word}
.mt{grid-column:1/-1;display:flex;gap:8px;align-items:center;font-size:11px;color:var(--mut)}
.bar{flex:1;height:6px;position:relative;border-radius:3px;overflow:hidden;background:linear-gradient(90deg,#28c85a 0 70%,#f0be28 70% 90%,#eb322d 90%)}
.bar i{position:absolute;top:0;right:0;bottom:0;width:100%;background:#26282d;transition:width .3s}
.db{width:58px;text-align:right;font-variant-numeric:tabular-nums}
#scrim{position:fixed;inset:0;background:rgba(0,0,0,.5);display:none;z-index:9}
body.open #scrim{display:block}
#drawer{position:fixed;top:0;right:0;bottom:0;width:min(470px,100vw);background:#101115;border-left:1px solid var(--line);transform:translateX(102%);
 transition:transform .25s ease;z-index:10;overflow-y:auto;padding:max(16px,env(safe-area-inset-top)) 16px calc(24px + env(safe-area-inset-bottom))}
body.open #drawer{transform:none}
.dh{display:flex;align-items:center;justify-content:space-between;margin-bottom:12px}
h2{font-size:17px;margin:0}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px;margin-bottom:10px}
.ch{display:flex;align-items:center;gap:8px;font-weight:600}
label{display:block;font-size:12px;color:var(--mut);margin:10px 0 4px}
.in{width:100%;padding:10px;border-radius:7px;border:1px solid #33363d;background:#0b0c0f;color:var(--fg);font:16px ui-monospace,Menlo,Consolas,monospace}
.urlrow{display:flex;gap:6px}
.urlrow .in{flex:1;min-width:0}
.urlrow .btn{flex:none;background:rgba(255,255,255,.07)}
.urlrow .retry:disabled{opacity:.35;cursor:default}
.outrow{display:flex;gap:6px;margin-bottom:6px}
.events{max-height:260px;overflow:auto;font:12px/1.5 ui-monospace,Consolas,monospace}
.events div{white-space:pre-wrap;border-bottom:1px solid var(--line);padding:2px 0}
.events .warn{color:#f5b041}.events .error{color:#ff6b6b}
#logdir{overflow-wrap:anywhere}
.bufl b{color:var(--fg,#fff);font-weight:600}
input[type=range].buf,input[type=range].obuf{width:100%;margin:2px 0 4px;accent-color:#3b82f6}
.outrow .in{flex:1;min-width:0}
select.in{font-family:inherit}
.ostat{margin-top:2px;word-break:break-word}
.ostat.err{color:#ff6b6b}
.ch .rmsg{margin-left:auto;font-weight:400}
/* Phones: the settings page scrolls as a normal page instead of a fixed panel with its own
   scrolling. iOS WebKit (Safari and Chrome on iPhone) misplaces the text cursor and jumps
   the scroll position in fixed scrolling panels when the keyboard opens. */
@media (max-width:700px),(max-height:500px){
 body.open{overflow:auto}
 body.open #stage,body.open #list,body.open #hud,body.open #scrim,body.open #banner{display:none}
 body.open #drawer{position:relative;inset:auto;width:100%;min-height:100%;transform:none;transition:none;overflow:visible;border-left:0;
  padding-left:max(16px,env(safe-area-inset-left));padding-right:max(16px,env(safe-area-inset-right))}
 #drawer{visibility:hidden}
 body.open #drawer{visibility:visible}
}
.primary{background:#3b6ef5;color:#fff;font-weight:600;height:44px;padding:0 20px}
.primary:hover{background:#4d7bf6}
.note{color:var(--mut);font-size:12.5px}
.chk{display:flex;align-items:center;gap:8px;margin:6px 0;color:var(--fg);font-size:14px}
.chk input,.achgrid input{width:18px;height:18px;margin:0;accent-color:#3b82f6}
.achgrid{display:grid;grid-template-columns:1fr auto auto;gap:8px 16px;align-items:center;margin:10px 0 6px;font-size:14px}
.achgrid input{justify-self:center}
.err{color:#ff6b6b}
.actions{display:flex;align-items:center;gap:12px;margin:4px 0 14px}
[hidden]{display:none!important}
</style></head><body>
<div id="stage"><img id="mv" alt="Multiview"><div id="tiles"></div></div>
<div id="list"></div>
<div id="banner">Connection lost - reconnecting...</div>
<div id="hud">
 <span id="dot" title="Connection"></span>
 <select id="q" class="btn" aria-label="Quality"><option value="auto">Auto</option><option value="hd">HD</option><option value="sd">SD</option><option value="mobile">Mobile</option></select>
 <button class="btn" id="fs" aria-label="Fullscreen" title="Fullscreen (F)"><svg viewBox="0 0 24 24"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg></button>
 <button class="btn" id="gear" aria-label="Settings" title="Settings"><svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg></button>
</div>
<div id="scrim"></div>
<aside id="drawer" aria-label="Settings">
 <div class="dh"><h2>Settings</h2><button class="btn" id="close" aria-label="Close"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
 <div id="adminbox" class="card" hidden>
  <div id="admintext">Enter the admin password to change channels.</div>
  <label for="apw">Admin password</label><input id="apw" class="in" type="password" autocomplete="current-password">
  <div class="actions"><button class="btn primary" id="alogin" type="button">Unlock</button><span id="aerr" class="note err"></span></div>
 </div>
 <form id="cfg" hidden autocomplete="off">
  <div class="card"><label for="caption">Text under the clock</label><input id="caption" class="in" maxlength="80" placeholder="LOCAL TIME">
   <label for="tz">Clock time zone</label><input id="tz" class="in" list="tzs" maxlength="64" spellcheck="false" autocapitalize="off" placeholder="e.g. Europe/London (empty = the server's own)">
   <datalist id="tzs"><option value="UTC"></datalist>
   <div class="note ostat" id="clockinfo"></div></div>
  <div id="chans"></div>
  <div class="card"><label for="pout">Whole multiview as a network source</label>
   <div class="outrow"><select id="pout" class="in"><option value="off">Off</option><option value="omt">OMT</option><option value="ndi">NDI</option></select>
   <input id="pname" class="in" maxlength="60" placeholder="RTMP Multiview"></div><div class="note ostat" id="pstat"></div></div>
  <div class="card"><label>Uptime monitoring (Uptime Kuma etc.): HTTP check of</label>
   <input id="healthurl" class="in" readonly spellcheck="false">
   <div class="note">OK (200) while the program runs; add <b>?feeds=1</b> to also fail when a channel has no signal, or <b>?ch=1</b> for one channel.</div>
   <label for="hook">Alerts to a chat webhook (Slack, Discord, Teams workflow)</label>
   <div class="urlrow"><input id="hook" class="in" type="password" spellcheck="false" autocapitalize="off" placeholder="https://hooks.slack.com/services/... (empty = off)">
   <button class="btn" id="hookshow" type="button">Show</button><button class="btn" id="hooktest" type="button">Test</button></div>
   <label for="after">Alert when a channel has no signal for (seconds)</label>
   <input id="after" class="in" type="number" min="5" max="3600" step="5">
   <label>Send alerts for</label><div id="achk"></div>
   <div class="note">Stream started = live again after being down at least the time above (a short reconnect does not count).</div>
   <div class="note" id="hookmsg"></div></div>
  <div class="actions"><button class="btn primary" type="submit">Save &amp; apply</button><span id="msg" class="note"></span></div>
 </form>
 <div class="card"><label>Events</label><div id="events" class="events note">-</div><div class="note" id="logdir"></div></div>
 <div class="card note" id="sysinfo"></div>
 <div id="openwarn" class="card note err" hidden>No password is set: anyone who can reach this page can watch and change the stream keys. Set web.password (or MV_PASSWORD) before exposing it.</div>
 <button class="btn" id="logout" type="button">Sign out</button>
</aside>
<script nonce="{{N}}">
(()=>{
const $=id=>document.getElementById(id), body=document.body;
const LABEL={live:'LIVE',offline:'NO SIGNAL',connecting:'CONNECTING',unset:'NOT SET',standby:'STANDBY'};
const store={get(k,d){try{return localStorage.getItem(k)||d}catch(e){return d}},set(k,v){try{localStorage.setItem(k,v)}catch(e){}}};
const portrait=()=>matchMedia('(orientation:portrait) and (max-width:900px)').matches;
let q=store.get('mv.q','auto'); $('q').value=q;
function autoProfile(){
 const coarse=matchMedia('(pointer:coarse)').matches, dpr=window.devicePixelRatio||1;
 if(coarse&&Math.min(screen.width,screen.height)<700) return 'mobile';
 const w=Math.max(innerWidth,innerHeight)*dpr; return w>=1700?'hd':w>=1000?'sd':'mobile';
}
const profile=()=>q==='auto'?autoProfile():q;
let src='';
function startStream(force){
 if(document.hidden) return;
 const s='stream.mjpg?p='+profile();
 if(!force&&s===src) return;
 src=s; $('mv').src=s+'&t='+Date.now();
}
function stopStream(){src='';$('mv').src='data:,';}
$('q').onchange=()=>{q=$('q').value;store.set('mv.q',q);startStream(true)};
addEventListener('resize',()=>{if(q==='auto')startStream(false)});

// toolbar auto-hide (not on phones in portrait, not while settings are open)
let idleT;
function wake(){body.classList.remove('idle');clearTimeout(idleT);
 idleT=setTimeout(()=>{if(!body.classList.contains('open')&&!portrait())body.classList.add('idle')},3000)}
['mousemove','mousedown','touchstart','keydown'].forEach(e=>addEventListener(e,wake,{passive:true})); wake();

// fullscreen
const de=document.documentElement, fsReq=de.requestFullscreen||de.webkitRequestFullscreen;
const fsEl=()=>document.fullscreenElement||document.webkitFullscreenElement;
function toggleFs(){ if(fsEl()){(document.exitFullscreen||document.webkitExitFullscreen).call(document)} else if(fsReq){fsReq.call(de).catch(()=>{})} }
if(!fsReq) $('fs').hidden=true;
$('fs').onclick=toggleFs; $('stage').ondblclick=toggleFs;
addEventListener('keydown',e=>{ if(e.target.tagName==='INPUT')return;
 if(e.key==='f'||e.key==='F')toggleFs(); if(e.key==='Escape')closeDrawer(); });

// keep the screen on while watching
let lock=null;
async function wakeLock(){try{if('wakeLock' in navigator&&!document.hidden)lock=await navigator.wakeLock.request('screen')}catch(e){}}
document.addEventListener('visibilitychange',()=>{ if(document.hidden){stopStream()} else {startStream(true);wakeLock()} });

// status list (phone portrait) + connection watchdog
const rows={};
function row(i){
 let r=rows[i.index]; if(r) return r;
 const el=document.createElement('div'); el.className='row';
 el.innerHTML='<span class="pill"></span><span class="nm"></span><button class="spk2" type="button"></button><div class="meta"></div>'+
  '<div class="mt">1<div class="bar"><i></i></div><span class="db"></span></div><div class="mt">2<div class="bar"><i></i></div><span class="db"></span></div>';
 $('list').appendChild(el);
 r=rows[i.index]={pill:el.querySelector('.pill'),nm:el.querySelector('.nm'),meta:el.querySelector('.meta'),
  bars:el.querySelectorAll('.bar i'),dbs:el.querySelectorAll('.db'),spk:el.querySelector('.spk2')};
 r.spk.onclick=()=>monitor(i.index);
 spkButtons(i.index).push(r.spk);
 return r;
}
const dur=s=>{const h=Math.floor(s/3600),m=Math.floor(s%3600/60),x=s%60;return (h?h+'h ':'')+(h||m?m+'m ':'')+x+'s'};
function render(s){
 monAllowed=s.audio_monitor!==false; tiles=s.tiles||tiles;
 s.inputs.forEach(i=>{
  monInfo[i.index]={ok:!!i.monitor,name:i.name,live:i.state==='live',audio:i.has_audio};
  const r=row(i); r.pill.className='pill '+i.state; r.pill.textContent=LABEL[i.state]||i.state; r.nm.textContent=i.name;
  let m='';
  if(i.state==='live') m=[i.info,i.audio,i.fps+' fps','live '+dur(i.live_for)].filter(Boolean).join(' · ');
  else if(i.state==='offline') m=(i.error||'No signal')+(i.down_for?' · down '+dur(i.down_for):'')+' · retrying';
  else if(i.state==='standby') m='No stream for '+dur(i.down_for)+' · lights up by itself';
  else if(i.state==='connecting') m='Connecting...';
  else m='No URL set';
  r.meta.textContent=m;
  if(i.out&&i.out.type!=='off')r.meta.textContent+=' · '+i.out.type.toUpperCase()+' out'+(i.out.receivers?' ('+i.out.receivers+')':'');
  const cc=cards[i.index];
  if(cc){cc.state=i.state;cardState(i.index,i.state);const t=outText(i.out);cc.ostat.textContent=t;cc.ostat.classList.toggle('err',!!(i.out&&(i.out.error||i.out.network_warning)));
   if(cc.bufnow)cc.bufnow.textContent=i.state==='live'?' · now '+i.buffered_ms+' ms':''}
  [0,1].forEach(c=>{const v=i.state==='live'&&i.has_audio&&i.levels[c]!=null?i.levels[c]:null;
   r.bars[c].style.width=(100-(v===null?0:Math.max(0,Math.min(100,(v+60)/60*100))))+'%';
   r.dbs[c].textContent=i.state!=='live'?'':(i.has_audio===false?'no audio':(v===null?'silent':v.toFixed(1)+' dB'))});
 });
 placeTiles(); spkUpdate();
 const o=s.output;
 if(s.session){sess=s.session;$('logout').hidden=!sess.logged_in}
 const k=s.clock;
 if(k)$('clockinfo').textContent='Now '+k.time+' · '+k.timezone+' (UTC'+k.utc_offset.slice(0,3)+':'+k.utc_offset.slice(3)+') · '+k.source+
   (k.offset_ms!=null?' (server clock '+(k.offset_ms>=0?'+':'')+k.offset_ms+' ms off)':'')+(k.error?' · '+k.error:'');
 $('pstat').textContent=o.enabled?(o.type.toUpperCase()+' "'+o.name+'" · '+(o.running?'running':'NOT running: '+(o.error||'starting'))+(o.connections!=null?' · '+o.connections+' connections':'')):'';
 $('sysinfo').textContent='Mode: '+s.mode+' · '+s.rate+' fps · viewers: '+s.viewers+
  ' · network output: '+(o.enabled?(o.type.toUpperCase()+' '+(o.running?'running':'NOT running')+(o.connections!=null?' ('+o.connections+' receivers)':'')):'off');
}
// ---- audio monitoring: listen to one channel at a time -------------------------------
const SPK_OFF='<svg viewBox="0 0 24 24"><path d="M11 5L6 9H3v6h3l5 4z"/><path d="M22 9l-6 6M16 9l6 6"/></svg>';
const SPK_ON='<svg viewBox="0 0 24 24"><path d="M11 5L6 9H3v6h3l5 4z"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13"/></svg>';
let tiles=null, monAllowed=true;
const monInfo={}, spkBy={}, tileEls={};
const mon={ch:0,ctl:null,ctx:null,gain:null,next:0,srcs:new Set(),dec:null,el:null};
function spkButtons(ch){return spkBy[ch]||(spkBy[ch]=[])}
function placeTiles(){
 const box=$('tiles'), img=$('mv');
 if(!tiles||!monAllowed||!img.naturalWidth){box.hidden=true;return}
 const sr=$('stage').getBoundingClientRect(), ir=img.getBoundingClientRect();
 box.hidden=false;
 Object.assign(box.style,{left:(ir.left-sr.left)+'px',top:(ir.top-sr.top)+'px',width:ir.width+'px',height:ir.height+'px'});
 tiles.forEach((t,k)=>{
  const ch=k+1; let e=tileEls[ch];
  if(!e){
   const ring=document.createElement('div'); ring.className='ring';
   const b=document.createElement('button'); b.type='button'; b.className='spk';
   b.onclick=ev=>{ev.stopPropagation();monitor(ch)}; b.ondblclick=ev=>ev.stopPropagation();
   box.appendChild(ring); box.appendChild(b); spkButtons(ch).push(b);
   e=tileEls[ch]={ring,b}; spkUpdate();
  }
  const x=t[0]*ir.width, y=t[1]*ir.height, w=t[2]*ir.width, h=t[3]*ir.height;
  const sz=Math.round(Math.max(26,Math.min(46,w*.075))), m=Math.round(Math.max(4,w*.02));
  Object.assign(e.ring.style,{left:x+'px',top:y+'px',width:w+'px',height:h+'px'});
  Object.assign(e.b.style,{left:(x+m)+'px',top:(y+m)+'px',width:sz+'px',height:sz+'px'});
 });
}
$('mv').addEventListener('load',placeTiles); addEventListener('resize',placeTiles);
function spkUpdate(){
 for(const ch in spkBy){
  const n=+ch, on=mon.ch===n, inf=monInfo[n]||{};
  const why=!inf.live?' (no signal right now)':(inf.audio===false?' (this feed has no audio)':'');
  spkBy[ch].forEach(b=>{
   b.hidden=!monAllowed;
   if(b.classList.contains('on')!==on||!b.innerHTML)b.innerHTML=on?SPK_ON:SPK_OFF;
   b.classList.toggle('on',on); b.classList.toggle('na',!inf.ok);
   b.setAttribute('aria-pressed',on?'true':'false');
   const t=(on?'Listening to ':'Listen to ')+(inf.name||'channel '+n)+(on?' - click to mute':why)+' ['+n+']';
   b.title=t; b.setAttribute('aria-label',t);
  });
  if(tileEls[n])tileEls[n].ring.classList.toggle('on',on);
 }
}
function stopMon(){
 mon.ch=0; if(mon.ctl){mon.ctl.abort();mon.ctl=null}
 if(mon.dec){try{if(mon.dec.state!=='closed')mon.dec.close()}catch(e){} mon.dec=null}
 if(mon.el){const el=mon.el;mon.el=null;el.onerror=null;el.pause();el.removeAttribute('src');el.load()}
 mon.srcs.forEach(x=>{try{x.stop()}catch(e){}}); mon.srcs.clear(); mon.next=0;
 if(mon.ctx&&mon.ctx.state==='running')mon.ctx.suspend().catch(()=>{});
 spkUpdate();
}
function monitor(ch){
 if(!monAllowed)return;
 if(mon.ch===ch){stopMon();return}      // same channel again = mute
 stopMon();                              // only one channel at a time
 try{if(navigator.audioSession)navigator.audioSession.type='playback'}catch(e){}   // iPhone: sound even with the silent switch on
 const AC=window.AudioContext||window.webkitAudioContext;
 if(!decOK||!AC){mon.ch=ch;spkUpdate();playEl(ch);return}
 if(!mon.ctx){mon.ctx=new AC();mon.gain=mon.ctx.createGain();mon.gain.connect(mon.ctx.destination)}
 mon.ctx.resume().catch(()=>{});         // has to happen inside the click
 mon.ch=ch; mon.ctl=new AbortController(); spkUpdate();
 pump(ch,mon.ctl.signal);
}
// AAC from the server: decoded with WebCodecs (exact buffering and sync), or played by an
// <audio> element where the browser has no AudioDecoder (works everywhere, a bit more delay).
let decOK=false;
if('AudioDecoder' in window)AudioDecoder.isConfigSupported({codec:'mp4a.40.2',sampleRate:48000,numberOfChannels:2})
 .then(r=>{decOK=!!r.supported}).catch(()=>{});
// Sync: the server sends each piece of sound a fixed time ahead of its picture, so the
// player must hold a fixed buffer. The lowest level over the last 2 s (the part that is not
// just network jitter) is steered to AQ: too much = drop a piece, too little = a tiny gap.
const AQ=0.15;
function play(chs,rate){
 const ctx=mon.ctx, n=chs[0].length; if(!n)return;
 const now=ctx.currentTime, d=n/rate;
 if(mon.next<now+0.02){mon.next=now+AQ;mon.lv=[];mon.drop=0;mon.chk=now} // start, or ran dry
 const lv=mon.lv; lv.push([now,mon.next-now]); while(lv.length&&now-lv[0][0]>2)lv.shift();
 if(now-mon.chk>1){mon.chk=now; let mn=9; for(const x of lv)if(x[1]<mn)mn=x[1];
  if(mn>AQ+0.03)mon.drop=mn-AQ; else if(mn<AQ-0.05)mon.next+=AQ-mn}
 if(mon.drop>0){mon.drop-=d;return}
 const buf=ctx.createBuffer(chs.length,n,rate);
 chs.forEach((x,c)=>buf.copyToChannel(x,c));
 const src=ctx.createBufferSource(); src.buffer=buf; src.connect(mon.gain);
 src.onended=()=>mon.srcs.delete(src); mon.srcs.add(src);
 src.start(mon.next); mon.next+=d;
}
function playEl(ch){                     // fallback: the browser's own player
 const el=mon.el=new Audio(); el.src='audio?ch='+ch+'&t='+Date.now();
 el.onerror=()=>{ if(mon.ch===ch&&mon.el===el)setTimeout(()=>{if(mon.ch===ch&&mon.el===el)el.src='audio?ch='+ch+'&t='+Date.now()},1000) };
 el.play().catch(()=>{});
}
async function pump(ch,sig){
 while(mon.ch===ch&&!sig.aborted){
  let dec=null;
  try{
   const r=await fetch('audio?ch='+ch,{cache:'no-store',signal:sig});
   if(r.status===401){stopMon();location.replace('login');return}
   if(!r.ok||!r.body)throw new Error(r.status);
   dec=mon.dec=new AudioDecoder({
    output:ad=>{ try{ const chs=[];
      for(let c=0;c<ad.numberOfChannels;c++){const d=new Float32Array(ad.numberOfFrames);ad.copyTo(d,{planeIndex:c,format:'f32-planar'});chs.push(d)}
      if(mon.ch===ch)play(chs,ad.sampleRate); } finally{ad.close()} },
    error:()=>{}});
   dec.configure({codec:'mp4a.40.2',sampleRate:48000,numberOfChannels:2});
   const rd=r.body.getReader(); let pend=new Uint8Array(0), ts=0;
   for(;;){
    const {value,done}=await rd.read(); if(done||sig.aborted)break;
    const a=new Uint8Array(pend.length+value.length); a.set(pend); a.set(value,pend.length);
    let o=0;
    while(a.length-o>=7){                 // split the stream into ADTS frames
     if(a[o]!==0xFF||(a[o+1]&0xF6)!==0xF0){o++;continue}
     const n=((a[o+3]&3)<<11)|(a[o+4]<<3)|(a[o+5]>>5);
     if(n<7){o++;continue}
     if(a.length-o<n)break;
     if(dec.state==='configured')dec.decode(new EncodedAudioChunk({type:'key',timestamp:ts,data:a.subarray(o,o+n)}));
     ts+=1024/48000*1e6; o+=n;
    }
    pend=a.slice(o);
   }
  }catch(e){ if(sig.aborted)return; }
  finally{ if(dec&&dec.state!=='closed')try{dec.close()}catch(e){} }
  await new Promise(res=>setTimeout(res,1000));   // connection dropped: reconnect while still selected
 }
}
document.addEventListener('visibilitychange',()=>{ if(!document.hidden&&mon.ch&&mon.ctx)mon.ctx.resume().catch(()=>{}) });
addEventListener('keydown',e=>{
 if(e.target.tagName==='INPUT'||e.target.tagName==='SELECT'||e.ctrlKey||e.metaKey||e.altKey)return;
 if(e.key>='1'&&e.key<='4')monitor(+e.key);
 else if((e.key==='m'||e.key==='M'||e.key==='0')&&mon.ch)stopMon();
});

let failed=false, boot=null;
async function poll(){
 try{
  const r=await fetch('api/status',{cache:'no-store'});
  if(r.status===401){location.replace('login');return}
  const s=await r.json();
  if((boot&&s.boot!==boot)||failed) startStream(true);
  boot=s.boot; failed=false; $('banner').classList.remove('show'); $('dot').classList.remove('bad');
  render(s);
 }catch(e){ failed=true; $('banner').classList.add('show'); $('dot').classList.add('bad'); }
}
setInterval(poll,1000); poll();

// settings drawer
const phoneDrawer=()=>matchMedia('(max-width:700px),(max-height:500px)').matches;
let pageY=0;
function openDrawer(){pageY=scrollY;body.classList.add('open');if(phoneDrawer())scrollTo(0,0);loadConfig()}
function closeDrawer(){if(!body.classList.contains('open'))return;
 if(document.activeElement&&document.activeElement.blur)document.activeElement.blur();
 body.classList.remove('open');if(phoneDrawer())scrollTo(0,pageY);wake()}
// keep the page where it is when a button is tapped (iOS scrolls to the top otherwise)
function keepScroll(fn){const y=scrollY,dt=$('drawer').scrollTop;fn();
 const back=()=>{scrollTo(0,y);$('drawer').scrollTop=dt};back();requestAnimationFrame(back);setTimeout(back,350)}
const cards={};
let sess={logged_in:true,public:false}, lastCfg=null;
function showLogin(msg){$('admintext').textContent=msg;$('adminbox').hidden=false;$('cfg').hidden=true;$('apw').focus()}
const fmtName=f=>f==='source'?'As received':f;
function outText(o){
 if(!o||o.type==='off')return '';
 const t=o.type.toUpperCase()+' "'+o.name+'"';
 if(o.error)return t+': '+o.error;
 const parts=[t, o.live?(o.video+(o.audio_channels?' + '+o.audio_channels+' ch audio':' (no audio, silence)')):'sending slate (no live feed)'];
 if(o.receivers!=null)parts.push(o.receivers+' connection'+(o.receivers===1?'':'s'));
 if(o.network_warning)return t+': '+o.network_warning;
 if(o.discovery===false&&o.port)parts.push('NOT visible on the network, vMix will not list it ('+(o.mdns_error||'mDNS not available')+')');
 return parts.join(' · ');
}
function cardState(k,st){const c=cards[k];if(!c)return;
 c.pill.className='pill '+st; c.pill.textContent=LABEL[st]||st;
 c.retry.disabled=(st==='live'||st==='unset'||!c.saved);
 c.retry.title=st==='live'?'Already live':st==='unset'?'No URL set':!c.saved?'Save first':'Reconnect now (also wakes it from standby)'}
$('gear').onclick=openDrawer; $('close').onclick=closeDrawer; $('scrim').onclick=closeDrawer;
const H={'Content-Type':'application/json','X-MV':'1'};
async function loadConfig(){
 $('msg').textContent='';
 const r=await fetch('api/config',{cache:'no-store'});
 if(r.status===401){ if(sess.public){showLogin('Sign in to change the settings.');return} location.replace('login');return}
 if(r.status===403){showLogin('Enter the admin password to change channels.');return}
 const c=await r.json(); lastCfg=c; const c_max=c.max_buffer_ms||3000; $('adminbox').hidden=true; $('cfg').hidden=false; $('openwarn').hidden=!c.open;
 $('caption').value=c.caption||''; $('tz').value=c.timezone||'';
 $('pout').value=c.output.enabled?c.output.type:'off'; $('pname').value=c.output.name||'';
 $('healthurl').value=location.origin+location.pathname.replace(/[^/]*$/,'')+'health';
 $('hook').value=c.alerts.webhook_url||''; $('after').value=c.alerts.after_s||30; alertBoxes(c);
 $('hookmsg').textContent=c.alert_status.last_error?'Last alert failed: '+c.alert_status.last_error:'';
 $('logdir').textContent=c.log_dir?'Log files: '+c.log_dir:''; loadEvents(true);
 const box=$('chans'); box.textContent=''; for(const k in cards)delete cards[k];
 c.inputs.forEach((i,k)=>{
  const d=document.createElement('div'); d.className='card';
  d.innerHTML='<div class="ch"><span></span><span class="pill"></span></div>'+
   '<label>Title shown on the multiview</label><input class="in nm" maxlength="60">'+
   '<label>Stream URL (rtmp://, srt://, https://...m3u8)</label>'+
   '<div class="urlrow"><input class="in url" type="password" spellcheck="false" autocapitalize="off" placeholder="rtmp://server/app/streamkey">'+
   '<button class="btn show" type="button">Show</button><button class="btn retry" type="button">Retry</button></div>'+
   '<label class="bufl">Buffer <b class="bufv"></b><span class="note bufnow"></span></label>'+
   '<input class="buf" type="range" min="0" step="50">'+
   '<div class="note">More buffer rides out network hiccups but adds delay (also to the sound). 0 = no buffer.</div>'+
   '<label>Audio meters on the multiview</label><select class="in mch"><option value="2">Channels 1-2</option><option value="8">All channels (up to 8)</option></select>'+
   '<label>Send this channel on to the network (ingest)</label>'+
   '<div class="outrow"><select class="in otype"><option value="off">Off</option><option value="omt">OMT</option><option value="ndi">NDI</option></select>'+
   '<select class="in ofmt" title="Picture format"></select>'+
   '<select class="in oq" title="OMT quality (Auto = the receiver decides). Lower = less bandwidth"><option value="default">Auto</option><option value="low">Low</option><option value="medium">Medium</option><option value="high">High</option></select></div>'+
   '<input class="in oname" maxlength="60" spellcheck="false">'+
   '<div class="obufw"><label class="bufl">Ingest output buffer <b class="obufv"></b></label>'+
   '<input class="obuf" type="range" min="0" step="50"></div><div class="note ostat"></div>';
  d.querySelector('.ch span').textContent='Channel '+(k+1);
  const rmsg=document.createElement('span'); rmsg.className='rmsg note'; d.querySelector('.ch').appendChild(rmsg);
  const u=d.querySelector('.url'), show=d.querySelector('.show'), retry=d.querySelector('.retry');
  d.querySelector('.nm').value=i.name; u.value=i.url;
  const c=cards[k+1]={pill:d.querySelector('.pill'),retry,saved:true,ostat:d.querySelector('.ostat')};
  const ot=d.querySelector('.otype'), of=d.querySelector('.ofmt'), on=d.querySelector('.oname');
  (c_formats(i.out.format)).forEach(f=>{const o=document.createElement('option');o.value=f;o.textContent=fmtName(f);of.appendChild(o)});
  ot.value=i.out.type; of.value=i.out.format; on.value=i.out.name; on.placeholder='Source name: Multiview CH'+(k+1);
  const bs=d.querySelector('.buf'), bv=d.querySelector('.bufv'), os=d.querySelector('.obuf'), ov=d.querySelector('.obufv'), ow=d.querySelector('.obufw');
  bs.max=os.max=String(c_max); bs.value=String(i.buffer_ms); os.value=String(i.out.buffer_ms);
  const bshow=()=>{bv.textContent=bs.value+' ms';ov.textContent=os.value+' ms'};
  bs.oninput=os.oninput=bshow; bshow();
  c.bufnow=d.querySelector('.bufnow');
  d.querySelector('.mch').value=String(i.meter_channels||2);
  const oq=d.querySelector('.oq'); oq.value=i.out.quality||'default';
  const sync=()=>{const off=ot.value==='off';of.hidden=off;on.hidden=off;ow.hidden=off;c.ostat.hidden=off;oq.hidden=ot.value!=='omt'};
  ot.onchange=sync; sync();
  u.oninput=()=>{c.saved=u.value.trim()===i.url;cardState(k+1,c.state)};
  // don't let the buttons steal focus from the field (closes the keyboard and scrolls on iOS)
  [show,retry].forEach(b=>b.addEventListener('mousedown',e=>e.preventDefault()));
  show.onclick=()=>keepScroll(()=>{u.type=u.type==='password'?'text':'password';show.textContent=u.type==='password'?'Show':'Hide'});
  retry.onclick=async()=>{
   retry.disabled=true; rmsg.textContent='Retrying...';
   const r=await fetch('api/retry',{method:'POST',headers:H,body:JSON.stringify({index:k+1})}).catch(()=>null);
   const j=r?await r.json().catch(()=>({})):{};
   rmsg.textContent=!r||!r.ok?'Error: '+(j.error||(r?r.status:'offline')):j.ok?'Reconnecting now':'Nothing to retry';
   if(r&&r.ok&&j.ok){c.state='connecting';cardState(k+1,'connecting')}
   setTimeout(()=>{rmsg.textContent=''},4000);
  };
  c.state=i.state; cardState(k+1,i.state);
  box.appendChild(d);
 });
 function c_formats(cur){return cur&&c.formats.indexOf(cur)<0?c.formats.concat([cur]):c.formats}
}
let evLast=0, evTimer=0;
async function loadEvents(reset){
 clearTimeout(evTimer);
 if(reset){evLast=0;$('events').textContent=''}
 const r=await fetch('api/events?after='+evLast,{cache:'no-store'}).catch(()=>null);
 if(r&&r.ok){const j=await r.json(); const box=$('events');
  j.events.forEach(e=>{evLast=Math.max(evLast,e.id); const d=document.createElement('div'); d.className=e.level;
   const t=new Date(e.t*1000); d.textContent=t.toLocaleDateString([], {day:'2-digit',month:'2-digit'})+' '+t.toLocaleTimeString([], {hour12:false})+'  '+e.text;
   box.insertBefore(d,box.firstChild)});
  if(!box.firstChild)box.textContent='No events yet'}
 if(body.classList.contains('open')||document.querySelector('#drawer.open'))evTimer=setTimeout(()=>loadEvents(false),5000);
}
$('hookshow').addEventListener('mousedown',e=>e.preventDefault());
$('hookshow').onclick=()=>{const h=$('hook');h.type=h.type==='password'?'text':'password';$('hookshow').textContent=h.type==='password'?'Show':'Hide'};
$('hooktest').onclick=async()=>{
 $('hookmsg').textContent='Sending...';
 const r=await fetch('api/alert-test',{method:'POST',headers:H,body:JSON.stringify({webhook_url:$('hook').value})}).catch(()=>null);
 const j=r?await r.json().catch(()=>({})):{};
 $('hookmsg').textContent=r&&r.ok?'Test message sent - check the chat':'Failed: '+(j.error||(r?r.status:'offline'));
};
try{const dl=$('tzs');(Intl.supportedValuesOf?Intl.supportedValuesOf('timeZone'):[]).forEach(z=>{const o=document.createElement('option');o.value=z;dl.appendChild(o)})}catch(e){}
$('alogin').onclick=async()=>{
 $('aerr').textContent='';
 const r=await fetch('api/login',{method:'POST',headers:H,body:JSON.stringify({password:$('apw').value})});
 $('apw').value='';
 if(r.ok){loadConfig()} else {const j=await r.json().catch(()=>({}));$('aerr').textContent=j.error||'Error'}
};
const AG=[['on_start','Program started (or crashed)'],['on_recovery','Back to normal after an alert'],['on_output','OMT / NDI output failures'],['on_stall','Multiview picture stalled']];
function alertBoxes(c){
 const b=$('achk'); b.textContent='';
 AG.forEach(([k,t])=>{const l=document.createElement('label');l.className='chk';const x=document.createElement('input');
  x.type='checkbox';x.dataset.k=k;x.checked=c.alerts[k]!==false;l.append(x,document.createTextNode(t));b.appendChild(l)});
 const g=document.createElement('div'); g.className='achgrid';
 g.innerHTML='<span></span><span class="note">Signal lost</span><span class="note">Stream started</span>';
 c.inputs.forEach((i,k)=>{const ca=(c.alerts.channels||[])[k]||{};const n=document.createElement('span');
  n.textContent='CH'+(k+1)+(i.name?' - '+i.name:''); g.appendChild(n);
  [['down',ca.down!==false],['live',!!ca.live]].forEach(([f,v])=>{const x=document.createElement('input');
   x.type='checkbox';x.dataset.ch=String(k);x.dataset.f=f;x.checked=v;x.title=f==='down'?'Signal lost':'Stream started';g.appendChild(x)})});
 b.appendChild(g);
}
function alertValues(){
 const b=$('achk'), a={};
 b.querySelectorAll('input[data-k]').forEach(x=>{a[x.dataset.k]=x.checked});
 const chs=[]; b.querySelectorAll('input[data-ch]').forEach(x=>{const k=+x.dataset.ch;chs[k]=chs[k]||{down:true,live:false};chs[k][x.dataset.f]=x.checked});
 a.channels=chs; return a;
}
$('apw').onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();$('alogin').click()}};
$('cfg').onsubmit=async e=>{
 e.preventDefault();
 const inputs=[...$('chans').children].map(d=>({name:d.querySelector('.nm').value,url:d.querySelector('.url').value,
  buffer_ms:+d.querySelector('.buf').value,meter_channels:+d.querySelector('.mch').value,
  out:{type:d.querySelector('.otype').value,format:d.querySelector('.ofmt').value,name:d.querySelector('.oname').value,buffer_ms:+d.querySelector('.obuf').value,quality:d.querySelector('.oq').value}}));
 const pv=$('pout').value;
 const output={enabled:pv!=='off',type:pv!=='off'?pv:((lastCfg&&lastCfg.output.type)||'omt'),name:$('pname').value};
 const alerts={webhook_url:$('hook').value,after_s:+$('after').value||30,...alertValues()};
 const r=await fetch('api/config',{method:'POST',headers:H,body:JSON.stringify({inputs,caption:$('caption').value,timezone:$('tz').value,output,alerts})});
 const j=await r.json().catch(()=>({}));
 if(r.status===403){loadConfig();return}
 $('msg').textContent=r.ok?'Saved':('Error: '+(j.error||r.status));
 if(r.ok)$('cfg').querySelectorAll('.url').forEach((u,k)=>{const c=cards[k+1];if(c){c.saved=true;cardState(k+1,c.state)}});
 setTimeout(()=>{$('msg').textContent=''},4000);
};
$('logout').onclick=async()=>{await fetch('api/logout',{method:'POST',headers:H}).catch(()=>{});
 if(sess.public){closeDrawer();sess.logged_in=false;$('logout').hidden=true}else location.replace('login')};

startStream(true); wakeLock();
})();
</script></body></html>"""

MANIFEST = json.dumps({"name": "RTMP Multiview", "short_name": "Multiview", "start_url": "./",
                       "display": "fullscreen", "background_color": "#000000",
                       "theme_color": "#000000"}).encode()


# ----------------------------------------------------------------------------
# Web server
# ----------------------------------------------------------------------------

def make_handler(app, auth, proxies, tls):
    wcfg = app.cfg["web"]
    max_viewers = int(wcfg.get("max_viewers") or 20)
    health_public = bool(wcfg.get("health_public", True))
    max_listeners = int(app.cfg.get("max_listeners") or 20)

    class H(BaseHTTPRequestHandler):
        server_version = "multiview"
        sys_version = ""
        timeout = 30                      # socket timeout while reading requests (slowloris)

        def log_message(self, *a):
            pass

        # -- helpers --------------------------------------------------------
        def client_ip(self):
            ip = self.client_address[0]
            if proxies.trusted(ip):
                xff = self.headers.get("X-Forwarded-For", "")
                if xff:
                    return xff.split(",")[-1].strip() or ip
            return ip

        def https(self):
            return tls or (proxies.trusted(self.client_address[0])
                           and self.headers.get("X-Forwarded-Proto", "").lower() == "https")

        def _common_headers(self, nonce=None):
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            n = nonce or "none"
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{n}'; style-src 'nonce-{n}'; "
                             "img-src 'self' data:; connect-src 'self'; media-src 'self'; manifest-src 'self'; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            if self.https():
                self.send_header("Strict-Transport-Security", "max-age=31536000")

        def _send(self, code, body, ctype, extra=None, nonce=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self._common_headers(nonce)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, code, obj, extra=None):
            self._send(code, json.dumps(obj).encode(), "application/json", extra)

        def _page(self, html):
            nonce = secrets.token_urlsafe(16)
            self._send(200, html.replace("{{N}}", nonce).encode(), "text/html; charset=utf-8",
                       nonce=nonce)

        def _redirect(self, where):
            self._send(303, b"", "text/plain", {"Location": where})

        def _token(self):
            from http.cookies import SimpleCookie
            try:
                c = SimpleCookie(self.headers.get("Cookie", ""))
                m = c.get(Auth.COOKIE)
                return m.value if m else None
            except Exception:
                return None

        def _cookie(self, token, max_age):
            attrs = f"{Auth.COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}"
            if self.https():
                attrs += "; Secure"
            return attrs

        def _session(self):
            """-> session dict, or None. Open mode: a pseudo session."""
            if auth.open:
                return {"admin_until": float("inf")}
            return auth.session(self._token())

        def _same_origin(self):
            # custom header (forces a CORS preflight that we never answer) + Origin check
            if self.headers.get("X-MV") != "1":
                return False
            origin = self.headers.get("Origin")
            if origin:
                host = self.headers.get("X-Forwarded-Host") if proxies.trusted(self.client_address[0]) else None
                host = host or self.headers.get("Host", "")
                if origin.split("://", 1)[-1].rstrip("/") != host:
                    return False
            return True

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            if n > 65536:
                raise ValueError("request too large")
            data = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(data, (dict, list)):
                raise ValueError("bad request")
            return data

        # -- routes ---------------------------------------------------------
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/healthz":                 # liveness for Docker: the render loop runs
                stalled = time.monotonic() - app.last_tick > 10
                return self._send(503 if stalled else 200, b"stalled" if stalled else b"ok", "text/plain")
            if path == "/health" and (health_public or self._session()):
                q = self._query()
                try:
                    ch = int(q["ch"]) if q.get("ch") else None
                except ValueError:
                    ch = 0
                code, body = app.watchdog.health(ch, q.get("feeds") in ("1", "true", "yes"))
                return self._json(code, body)
            if path == "/manifest.webmanifest":
                return self._send(200, MANIFEST, "application/manifest+json")
            if path in ("/favicon.ico", "/robots.txt"):
                return self._send(200 if path == "/robots.txt" else 204,
                                  b"User-agent: *\nDisallow: /\n" if path == "/robots.txt" else b"",
                                  "text/plain")
            s = self._session()
            if path == "/login":
                return self._redirect("./") if s else self._page(LOGIN_PAGE)
            if path in ("/", "/index.html"):
                return self._page(VIEWER_PAGE) if (s or auth.public) else self._redirect("login")
            if not s and not (auth.public and path in ("/stream.mjpg", "/snapshot.jpg", "/api/status",
                                                       "/audio")):
                return self._json(401, {"error": "login required"})
            if path == "/stream.mjpg":
                return self._stream()
            if path == "/audio":
                return self._audio()
            if path == "/snapshot.jpg":
                return self._send(200, app.snapshot_jpeg(), "image/jpeg")
            if path == "/api/status":
                st = app.status()
                st["session"] = {"logged_in": bool(s), "public": auth.public}
                return self._json(200, st)
            if path == "/api/config":
                if not auth.is_admin(s, touch=True):
                    return self._json(403, {"error": "admin password required"})
                return self._json(200, app.config_view(auth))
            if path == "/api/events" and s:
                try:
                    after = int(self._query().get("after") or 0)
                except ValueError:
                    after = 0
                return self._json(200, {"events": app.events.recent(100, after)})
            self._send(404, b"not found", "text/plain")

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._same_origin():
                return self._json(403, {"error": "cross-site request refused"})
            try:
                if path == "/api/login":
                    body = self._body()
                    pw = body.get("password") if isinstance(body, dict) else None
                    if auth.open:
                        return self._json(200, {"ok": True})
                    token, err = auth.login(pw if isinstance(pw, str) else "", self.client_ip(),
                                            old_token=self._token())
                    if not token:
                        return self._json(429 if "Too many" in err else 401, {"error": err})
                    return self._json(200, {"ok": True},
                                      {"Set-Cookie": self._cookie(token, int(auth.session_s))})
                if path == "/api/logout":
                    auth.logout(self._token())
                    return self._json(200, {"ok": True}, {"Set-Cookie": self._cookie("", 0)})
                s = self._session()
                if not s:
                    return self._json(401, {"error": "login required"})
                if path == "/api/retry":
                    body = self._body()
                    idx = body.get("index") if isinstance(body, dict) else None
                    if not isinstance(idx, int) or not 1 <= idx <= len(app.inputs):
                        raise ValueError("index must be 1..4")
                    ok = app.inputs[idx - 1].retry()
                    if ok:
                        log.info("web: retry channel %d from %s", idx, self.client_ip())
                    return self._json(200, {"ok": ok})
                if path == "/api/alert-test":
                    if not auth.is_admin(s, touch=True):
                        return self._json(403, {"error": "admin password required"})
                    body = self._body()
                    url = str((body or {}).get("webhook_url") or "").strip() or app.watchdog.alerter.url
                    if not url:
                        raise ValueError("enter a webhook URL first")
                    name = app.cfg["output"].get("name") or "RTMP Multiview"
                    err = app.watchdog.alerter.post(f"[{name}] Test alert from {socket.gethostname()} "
                                                    "- alerts work.", url)
                    return self._json(200 if not err else 502, {"ok": not err, "error": err})
                if path in ("/api/config", "/api/inputs"):
                    if not auth.is_admin(s, touch=True):
                        return self._json(403, {"error": "admin password required"})
                    body = self._body()
                    app.save_settings(body if isinstance(body, dict) else {"inputs": body})
                    log.info("web: settings changed from %s", self.client_ip())
                    return self._json(200, {"ok": True})
                self._send(404, b"not found", "text/plain")
            except (ValueError, json.JSONDecodeError) as e:
                self._json(400, {"error": str(e)})

        def _query(self):
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            return dict(p.split("=", 1) for p in qs.split("&") if "=" in p)

        def _stream(self):
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            want = dict(p.split("=", 1) for p in qs.split("&") if "=" in p).get("p", "")
            ps = app.previews.get(want) or app.previews.get("sd") or next(iter(app.previews.values()), None)
            if ps is None:
                return self._send(404, b"no stream profiles configured", "text/plain")
            if sum(p.viewers for p in app.previews.values()) >= max_viewers:
                return self._send(503, b"too many viewers", "text/plain")
            token = self._token()
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=mvframe")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Accel-Buffering", "no")       # nginx: don't buffer
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            ps.acquire()
            try:
                self.connection.settimeout(20)
                last, checked = -1, time.monotonic()
                while not app.stopping.is_set():
                    seq, jpg = ps.wait_next(last, 5.0)
                    now = time.monotonic()
                    if now - checked > 10:                  # stop when logged out / expired
                        checked = now
                        if not auth.open and not auth.public and not auth.session(token, touch=False):
                            break
                    if jpg is None or seq == last:
                        continue
                    last = seq
                    self.wfile.write(b"--mvframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n")
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                ps.release()

        def _audio(self):
            """One channel's sound as an AAC (ADTS) stream, for the speaker buttons."""
            qs = self.path.split("?", 1)[1] if "?" in self.path else ""
            ch = dict(p.split("=", 1) for p in qs.split("&") if "=" in p).get("ch", "")
            if not app.cfg.get("audio_monitor", True):
                return self._send(404, b"audio monitoring is off", "text/plain")
            if not ch.isdigit() or not 1 <= int(ch) <= len(app.inputs):
                return self._send(400, b"ch must be 1..4", "text/plain")
            if sum(i.monitor.listeners() for i in app.inputs) >= max_listeners:
                return self._send(503, b"too many listeners", "text/plain")
            mon = app.inputs[int(ch) - 1].monitor
            token = self._token()
            self.send_response(200)
            self.send_header("Content-Type", "audio/aac")
            self.send_header("X-Audio-Format", f"aac;rate={mon.SR};channels={mon.CH}")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self._common_headers()
            self.end_headers()
            if self.command == "HEAD":
                return
            q = mon.subscribe_aac()
            try:
                self.connection.settimeout(20)
                checked = last = time.monotonic()
                while not app.stopping.is_set():
                    data = mon.next_frames(q, 1.0)
                    now = time.monotonic()
                    if now - checked > 10:                      # stop when logged out / expired
                        checked = now
                        if not auth.open and not auth.public and not auth.session(token, touch=False):
                            break
                    if not data:
                        if now - last > 2:                      # encoder went away: start it again
                            mon.ensure_encoder()
                            last = now
                        continue
                    last = now
                    self.wfile.write(data)
                    self.wfile.flush()
            except (OSError, ValueError):
                pass
            finally:
                mon.unsubscribe_aac(q)

    return H


_JOB = None


def win_kill_children_with_us():
    """Windows: put this process in a job object that ends every process in it when its last
    handle (ours) closes, i.e. whenever this process ends, also when it is killed (Task
    Manager, a closed console). The ffmpeg processes started afterwards are in the job too,
    so none of them can be left running on their own."""
    global _JOB
    if not IS_WIN or _JOB:
        return
    try:
        import ctypes.wintypes as wt

        class Basic(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
                        ("SchedulingClass", wt.DWORD)]

        class Extended(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", Basic), ("IoInfo", ctypes.c_uint64 * 6),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wt.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wt.LPCWSTR]
        k32.SetInformationJobObject.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        k32.GetCurrentProcess.restype = wt.HANDLE
        k32.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
        job = k32.CreateJobObjectW(None, None)
        info = Extended()
        info.BasicLimitInformation.LimitFlags = 0x2000            # KILL_ON_JOB_CLOSE
        if (job and k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
                and k32.AssignProcessToJobObject(job, k32.GetCurrentProcess())):
            _JOB = job                                             # never closed: ends with us
        else:
            log.warning("could not tie ffmpeg to this process (error %d); if the program is "
                        "killed, its ffmpeg processes may keep running", ctypes.get_last_error())
    except Exception as e:
        log.warning("could not tie ffmpeg to this process: %s", e)


def watch_launcher(app):
    """Windows one-file exe: the program runs as the child of a small launcher process (the one
    you see first in Task Manager). If the launcher is ended, shut down too, instead of
    running on unseen."""
    if not (IS_WIN and getattr(sys, "frozen", False)
            and os.path.basename(getattr(sys, "_MEIPASS", "")).startswith("_MEI")):
        return
    try:
        import ctypes.wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
        k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR,
                                                   ctypes.POINTER(wt.DWORD)]
        ppid = os.getppid()
        h = k32.OpenProcess(0x00100000 | 0x1000, False, ppid)  # SYNCHRONIZE | QUERY_LIMITED_INFO
        if not h:
            return
        buf, n = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
        if (not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
                or os.path.normcase(buf.value) != os.path.normcase(sys.executable)):
            return                                                 # not our launcher

        def wait():
            k32.WaitForSingleObject(h, 0xFFFFFFFF)
            if app.stopping.is_set():
                return
            log.info("the program's launcher process was ended - shutting down")
            app.stopping.set()
            time.sleep(8)
            os._exit(0)                                            # in case shutdown hangs
        threading.Thread(target=wait, name="launcher-watch", daemon=True).start()
    except Exception as e:
        log.debug("launcher watch not available: %s", e)


def primary_ip():
    """This machine's address on the network (the one used for outgoing traffic)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))        # no packet is sent; just picks the outgoing interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def main():
    import argparse
    ap = argparse.ArgumentParser(description="RTMP Multiview: 4 stream pulls -> 2x2 grid -> NDI/OMT")
    default_cfg = os.environ.get("MV_CONFIG") or DEFAULT_CONFIG_PATH
    ap.add_argument("config", nargs="?", default=default_cfg,
                    help=f"config file (default {default_cfg}, created if missing)")
    ap.add_argument("--hash-password", action="store_true",
                    help="ask for a password, print its hash for web.password / MV_PASSWORD, and exit")
    # older versions had a local window; these flags are accepted and ignored
    ap.add_argument("--headless", "--no-display", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--no-output", action="store_true", help="don't send NDI/OMT, ignore output.enabled")
    args = ap.parse_args()
    if args.hash_password:
        import getpass
        pw = getpass.getpass("New web password: ")
        if len(pw) < 8:
            sys.exit("Use at least 8 characters (better: a long passphrase).")
        if getpass.getpass("Repeat: ") != pw:
            sys.exit("The passwords don't match.")
        print(hash_password(pw))
        return

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    faulthandler.enable()          # a crash inside a native library still prints a traceback
    win_kill_children_with_us()    # Windows: no ffmpeg left running if we are killed
    threading.excepthook = lambda a: log.error("thread %s crashed", a.thread.name if a.thread else "?",
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    overrides = {}
    if args.no_output:
        overrides[("output", "enabled")] = False
    path = args.config
    log.info("config: %s", os.path.abspath(path))
    app = App(path, overrides)
    watch_launcher(app)

    def stop(signum, _frame):
        try:
            name = signal.Signals(signum).name
        except ValueError:
            name = str(signum)
        log.info("received %s - shutting down (sent by docker stop/systemd/Ctrl+C or the host)", name)
        app.stopping.set()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, stop)

    w = app.cfg["web"]
    auth = Auth(w)
    if auth.open:
        if os.environ.get("MV_REQUIRE_PASSWORD") == "1":
            log.error("No web password set. Set MV_PASSWORD (plain or a hash from --hash-password) "
                      "or web.password in the config, or MV_REQUIRE_PASSWORD=0 for an open LAN-only setup.")
            sys.exit(2)
        if w.get("bind", "0.0.0.0") not in ("127.0.0.1", "::1", "localhost"):
            log.warning("web UI has NO PASSWORD - anyone who can reach port %s can watch and change "
                        "stream keys. Set web.password before exposing it.", w.get("port"))
    for name, val in (("password", auth.view_pw), ("admin_password", auth.admin_pw)):
        if val and not val.startswith("pbkdf2_sha256$"):
            log.warning("web %s is stored in plain text; consider a hash from --hash-password", name)
    tp = os.environ.get("MV_TRUSTED_PROXIES")
    proxies = TrustedProxies(tp.split(",") if tp else (w.get("trusted_proxies") or []))
    if w.get("port"):
        try:
            srv = ThreadingHTTPServer((w.get("bind", "0.0.0.0"), int(w["port"])),
                                      make_handler(app, auth, proxies, bool(w.get("tls_cert"))))
            srv.daemon_threads = True
            scheme = "http"
            if w.get("tls_cert") and w.get("tls_key"):
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.load_cert_chain(w["tls_cert"], w["tls_key"])
                srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
                scheme = "https"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            log.info("web UI on %s://%s:%s/ (%s)", scheme, w.get("bind", "0.0.0.0"), w["port"],
                     "no login" if auth.open else
                     "public view, login for settings" if auth.public else "login required")
            log.info("open %s://localhost:%s/ in a browser on this computer%s", scheme, w["port"],
                     "" if w.get("bind", "0.0.0.0") in ("127.0.0.1", "::1", "localhost")
                     else f" (other computers: {scheme}://{primary_ip()}:{w['port']}/)")
        except (OSError, ssl.SSLError) as e:
            log.error("web UI disabled - cannot listen on port %s: %s", w["port"], e)
    try:
        app.run()
    except BaseException:
        log.exception("fatal error - exiting")
        raise
    log.info("stopped")


if __name__ == "__main__":
    main()
