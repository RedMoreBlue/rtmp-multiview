"""CI: receive an OMT source for a few seconds and print what arrived as JSON.
Usage (inside the container): python3 - omt://host:port [seconds] [mode] < ci/omt_recv.py
mode "bw":   connect through a byte-counting proxy and report the bandwidth (Mbit/s)
mode "sync": the source flashes white in the centre together with a tone burst; report the
             audio/video offset of the received frames by their OMT timestamps (ms, + = audio late)"""
import ctypes
import json
import socket
import sys
import threading
import time


class Frame(ctypes.Structure):
    _fields_ = [("Type", ctypes.c_int), ("Timestamp", ctypes.c_int64), ("Codec", ctypes.c_int),
                ("Width", ctypes.c_int), ("Height", ctypes.c_int), ("Stride", ctypes.c_int),
                ("Flags", ctypes.c_int), ("FrameRateN", ctypes.c_int), ("FrameRateD", ctypes.c_int),
                ("AspectRatio", ctypes.c_float), ("ColorSpace", ctypes.c_int),
                ("SampleRate", ctypes.c_int), ("Channels", ctypes.c_int),
                ("SamplesPerChannel", ctypes.c_int), ("Data", ctypes.c_void_p),
                ("DataLength", ctypes.c_int), ("CompressedData", ctypes.c_void_p),
                ("CompressedLength", ctypes.c_int), ("FrameMetadata", ctypes.c_void_p),
                ("FrameMetadataLength", ctypes.c_int)]


addr = sys.argv[1]
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 6
mode = sys.argv[3] if len(sys.argv) > 3 else ""
counted = [0]

if mode == "bw":
    host, port = addr.split("://", 1)[1].rsplit(":", 1)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)

    def pipe(a, b):
        try:
            while True:
                d = a.recv(1 << 16)
                if not d:
                    break
                counted[0] += len(d)
                b.sendall(d)
        except OSError:
            pass

    def accept():
        while True:
            c, _ = srv.accept()
            u = socket.create_connection((host, int(port)))
            threading.Thread(target=pipe, args=(c, u), daemon=True).start()
            threading.Thread(target=pipe, args=(u, c), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    addr = f"omt://127.0.0.1:{srv.getsockname()[1]}"

lib = ctypes.CDLL("libomt.so")
lib.omt_receive_create.restype = ctypes.c_void_p
lib.omt_receive_create.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
lib.omt_receive.restype = ctypes.POINTER(Frame)
lib.omt_receive.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
lib.omt_receive_destroy.argtypes = [ctypes.c_void_p]
r = lib.omt_receive_create(addr.encode(), 2 | 4, 0, 0)       # video + audio, UYVY
res = {"video": 0, "audio": 0, "size": None, "rate": None, "interlaced": None,
       "channels": None, "sample_rate": None, "samples": 0}
flashes, onsets = [], []
prev_lum = 0.0
warm = time.time() + 3
end = warm + secs
bytes0 = None
while time.time() < end:
    p = lib.omt_receive(r, 2 | 4, 200)
    if time.time() >= warm and bytes0 is None:
        bytes0 = counted[0]
    if not p or time.time() < warm:
        continue
    f = p.contents
    if f.Type == 2:
        res["video"] += 1
        res["size"] = f"{f.Width}x{f.Height}"
        res["rate"] = f"{f.FrameRateN}/{f.FrameRateD}"
        res["interlaced"] = bool(f.Flags & 1)
        if mode == "sync" and f.Data:
            x0 = (f.Width // 2 - 40) * 2                           # 80 px around the centre
            row = ctypes.string_at(f.Data + (f.Height // 2) * f.Stride + x0, 160)
            lum = sum(row[1::2]) / 80.0                             # Y bytes of UYVY
            if lum > 180 >= prev_lum:
                flashes.append(f.Timestamp)
            prev_lum = lum
    elif f.Type == 4:
        res["audio"] += 1
        res["channels"], res["sample_rate"] = f.Channels, f.SampleRate
        res["samples"] += f.SamplesPerChannel
        if mode == "sync" and f.Data and f.SamplesPerChannel:
            ch0 = (ctypes.c_float * f.SamplesPerChannel).from_address(f.Data)
            for i, v in enumerate(ch0):
                if abs(v) > 0.05:
                    t = f.Timestamp + i * 10_000_000 // f.SampleRate
                    if not onsets or t - onsets[-1] > 5_000_000:
                        onsets.append(t)
                    break
lib.omt_receive_destroy(r)
res["video_fps"] = round(res["video"] / secs, 1)
res["audio_rate"] = round(res["samples"] / secs)
if mode == "bw":
    res["mbps"] = round((counted[0] - (bytes0 or 0)) * 8 / secs / 1e6, 1)
if mode == "sync":
    offs = []
    for ft in flashes:
        if onsets:
            o = min(onsets, key=lambda t: abs(t - ft))
            offs.append(round((o - ft) / 10_000))                  # 100 ns -> ms
    res["flashes"] = len(flashes)
    res["offsets_ms"] = offs
print(json.dumps(res))
