"""CI: browse the LAN for OMT sources with plain DNS-SD over mDNS (what vMix does) and print
what was found as JSON: [{"name": "HOST (Source)", "host": "...", "ip": "...", "port": N}].
Usage: python3 mdns_browse.py [seconds]"""
import json
import socket
import struct
import sys
import time

GROUP, PORT = "224.0.0.251", 5353
SERVICE = ("_omt", "_tcp", "local")


def name(labels):
    return b"".join(bytes([len(x.encode())]) + x.encode() for x in labels) + b"\0"


def read_name(data, off):
    labels, end, jumps = [], None, 0
    while True:
        n = data[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            if end is None:
                end = off + 2
            off = ((n & 0x3F) << 8) | data[off + 1]
            jumps += 1
            if jumps > 20:
                raise ValueError("loop")
            continue
        labels.append(data[off + 1:off + 1 + n].decode("utf-8", "replace"))
        off += 1 + n
    return tuple(labels), (end if end is not None else off)


def parse(data, ptr, srv, a):
    _, flags, qd, an, ns, ar = struct.unpack("!HHHHHH", data[:12])
    if not flags & 0x8000:
        return
    off = 12
    for _ in range(qd):
        _, off = read_name(data, off)
        off += 4
    for _ in range(an + ns + ar):
        rname, off = read_name(data, off)
        rtype, _, ttl, rdlen = struct.unpack("!HHIH", data[off:off + 10])
        off += 10
        rd = off
        off += rdlen
        key = tuple(x.lower() for x in rname)
        if rtype == 12 and key == SERVICE and ttl > 0:
            target, _ = read_name(data, rd)
            ptr.add(target[0])
        elif rtype == 33:
            port = struct.unpack("!H", data[rd + 4:rd + 6])[0]
            target, _ = read_name(data, rd + 6)
            srv[rname[0]] = (".".join(target), port)
        elif rtype == 1:
            a[".".join(key)] = socket.inet_ntoa(data[rd:rd + 4])


def main():
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 3
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("", PORT))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                 socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0"))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    s.settimeout(0.3)
    query = struct.pack("!HHHHHH", 0, 0, 1, 0, 0, 0) + name(SERVICE) + struct.pack("!HH", 12, 1)
    ptr, srv, a = set(), {}, {}
    end, nxt = time.time() + secs, 0
    while time.time() < end:
        if time.time() >= nxt:
            s.sendto(query, (GROUP, PORT))
            nxt = time.time() + 1
        try:
            data, _ = s.recvfrom(9000)
            parse(data, ptr, srv, a)
        except socket.timeout:
            pass
        except (ValueError, IndexError, struct.error):
            pass
    out = []
    for inst in sorted(ptr):
        host, port = srv.get(inst, ("", 0))
        out.append({"name": inst, "host": host, "ip": a.get(host.lower(), ""), "port": port})
    print(json.dumps(out))


if __name__ == "__main__":
    main()
