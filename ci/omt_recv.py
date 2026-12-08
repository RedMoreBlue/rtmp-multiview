"""CI: receive an OMT source for a few seconds and print what arrived as JSON.
Usage (inside the container): python3 - omt://host:port [seconds] < ci/omt_recv.py"""
import ctypes
import json
import sys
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
lib = ctypes.CDLL("libomt.so")
lib.omt_receive_create.restype = ctypes.c_void_p
lib.omt_receive_create.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_int, ctypes.c_int]
lib.omt_receive.restype = ctypes.POINTER(Frame)
lib.omt_receive.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
lib.omt_receive_destroy.argtypes = [ctypes.c_void_p]
r = lib.omt_receive_create(addr.encode(), 2 | 4, 0, 0)       # video + audio, UYVY
res = {"video": 0, "audio": 0, "size": None, "rate": None, "interlaced": None,
       "channels": None, "sample_rate": None, "samples": 0}
warm = time.time() + 3
end = warm + secs
while time.time() < end:
    p = lib.omt_receive(r, 2 | 4, 200)
    if not p or time.time() < warm:
        continue
    f = p.contents
    if f.Type == 2:
        res["video"] += 1
        res["size"] = f"{f.Width}x{f.Height}"
        res["rate"] = f"{f.FrameRateN}/{f.FrameRateD}"
        res["interlaced"] = bool(f.Flags & 1)
    elif f.Type == 4:
        res["audio"] += 1
        res["channels"], res["sample_rate"] = f.Channels, f.SampleRate
        res["samples"] += f.SamplesPerChannel
lib.omt_receive_destroy(r)
res["video_fps"] = round(res["video"] / secs, 1)
res["audio_rate"] = round(res["samples"] / secs)
print(json.dumps(res))
