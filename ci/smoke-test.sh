#!/usr/bin/env bash
# Smoke test of the Docker image: RTMP source -> multiview container -> login, live status,
# MJPEG stream, OMT channel outputs, clock, public view, security checks.
# Usage: ci/smoke-test.sh <image>
set -euo pipefail
IMG="${1:-rtmp-multiview:test}"
NET=mvtest-$$
CFG=$(mktemp -d)
KEY=SECRETKEY123
PW=ci-test-pass-123
BASE=http://127.0.0.1:18080
JAR=$(mktemp)
fails=0
pass() { echo "PASS $*"; }
fail() { echo "FAIL $*"; fails=$((fails + 1)); }
cleanup() {
  docker logs mvapp-$$ > "$CFG/app.log" 2>&1 || true
  docker rm -f mvsrc-$$ mvsync-$$ mvapp-$$ mvpub-$$ mvomt-$$ >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# 1. refuses to start without a password
if timeout 20 docker run --rm "$IMG" > "$CFG/nopw.log" 2>&1; then
  fail "container started without a password"
elif grep -q "No web password" "$CFG/nopw.log"; then
  pass "refuses to start without a password"
else
  fail "unexpected start-up failure without password: $(tail -3 "$CFG/nopw.log")"
fi

# 2. hash helper works non-interactively? (needs a tty: just check it is wired)
docker run --rm "$IMG" --help | grep -q -- "--hash-password" && pass "--hash-password option present" || fail "--hash-password missing"

# 3. RTMP test source + multiview
docker network create "$NET" >/dev/null
docker run -d --name mvsrc-$$ --network "$NET" --network-alias mvsrc --entrypoint ffmpeg "$IMG" \
  -hide_banner -loglevel error -re -f lavfi -i testsrc2=size=1280x720:rate=25 \
  -f lavfi -i sine=frequency=700:sample_rate=48000 -c:v libx264 -preset ultrafast -tune zerolatency \
  -g 50 -c:a aac -ac 2 -f flv -listen 1 "rtmp://0.0.0.0:1935/live/$KEY" >/dev/null
# A/V sync source: the centre flashes white together with a 1 kHz tone burst every 2 s;
# H.264 with B-frames + AAC like a real encoder
docker run -d --name mvsync-$$ --network "$NET" --network-alias mvsync --entrypoint ffmpeg "$IMG" \
  -hide_banner -loglevel error -re \
  -f lavfi -i "color=c=0x2060a0:s=1280x720:r=25,format=yuv420p,drawbox=x=540:y=260:w=200:h=200:c=white:t=fill:enable='lt(mod(t\,2)\,0.04)'" \
  -f lavfi -i "aevalsrc='if(lt(mod(t\,2)\,0.04)\,0.5*sin(2*PI*1000*t)\,0)':s=48000:c=quad" \
  -c:v libx264 -preset veryfast -bf 3 -g 50 -c:a aac -b:a 128k -f flv -listen 1 "rtmp://0.0.0.0:1935/live/sync" >/dev/null
cat > "$CFG/config.json" <<EOF
{"inputs": [{"name": "CI live", "url": "rtmp://mvsrc:1935/live/$KEY",
             "out": {"type": "omt", "name": "CI CH1", "format": "1080i50"}},
            {"name": "CI refused", "url": "rtmp://mvsrc:1936/live/$KEY",
             "out": {"type": "omt", "name": "CI CH2"}},
            {"name": "Sync", "url": "rtmp://mvsync:1935/live/sync",
             "meter_channels": 8,
             "out": {"type": "omt", "name": "CI SYNC", "format": "source"}},
            {"name": "Four", "url": ""}],
 "clock_timezone": "Europe/Berlin"}
EOF
chmod -R a+rwX "$CFG"
docker run -d --name mvapp-$$ --network "$NET" -p 18080:8585 -e MV_PASSWORD="$PW" \
  --health-interval=3s -v "$CFG:/config" "$IMG" >/dev/null

for i in $(seq 1 40); do curl -fs "$BASE/healthz" >/dev/null 2>&1 && break; sleep 1; done
curl -fs "$BASE/healthz" | grep -q ok && pass "healthz" || fail "healthz"
[ "$(docker exec mvapp-$$ id -u)" = "10001" ] && pass "runs as non-root (uid 10001)" || fail "not running as uid 10001"

code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/status")
[ "$code" = "401" ] && pass "status needs login" || fail "status without login gave $code"
code=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/stream.mjpg?p=mobile")
[ "$code" = "401" ] && pass "stream needs login" || fail "stream without login gave $code"
code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 "$BASE/audio?ch=1")
[ "$code" = "401" ] && pass "audio needs login" || fail "audio without login gave $code"
code=$(curl -s -o /dev/null -w '%{http_code}' -H 'Content-Type: application/json' -d "{\"password\":\"$PW\"}" "$BASE/api/login")
[ "$code" = "403" ] && pass "login without X-MV header refused" || fail "CSRF check gave $code"
code=$(curl -s -o /dev/null -w '%{http_code}' -H 'X-MV: 1' -H 'Content-Type: application/json' -d '{"password":"wrong"}' "$BASE/api/login")
[ "$code" = "401" ] && pass "wrong password refused" || fail "wrong password gave $code"
code=$(curl -s -c "$JAR" -o /dev/null -w '%{http_code}' -H 'X-MV: 1' -H 'Content-Type: application/json' -d "{\"password\":\"$PW\"}" "$BASE/api/login")
[ "$code" = "200" ] && pass "login" || fail "login gave $code"

state=""
for i in $(seq 1 40); do
  state=$(curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; print(json.load(sys.stdin)["inputs"][0]["state"])' 2>/dev/null || true)
  [ "$state" = "live" ] && break
  sleep 1
done
[ "$state" = "live" ] && pass "RTMP input goes LIVE" || fail "input state is '$state'"
st=$(curl -s -b "$JAR" "$BASE/api/status")
echo "$st" | python3 -c 'import sys,json; i=json.load(sys.stdin)["inputs"]; print("   ", i[0]["info"], "|", i[0]["audio"], "|", i[0]["fps"], "fps |", i[1]["state"], i[1]["error"])'
echo "$st" | grep -q "$KEY" && fail "stream key visible in status" || pass "stream key not in status"

curl -s -b "$JAR" --max-time 6 "$BASE/stream.mjpg?p=mobile" -o "$CFG/stream.bin" || true
n=$(python3 -c 'import sys; print(open(sys.argv[1],"rb").read().count(b"\xff\xd9"))' "$CFG/stream.bin")
[ "$n" -ge 10 ] && pass "MJPEG stream delivered $n frames in 6 s" || fail "MJPEG stream delivered only $n frames"

code=$(curl -s -b "$JAR" -o "$CFG/retry.json" -w '%{http_code}' -H 'X-MV: 1' -H 'Content-Type: application/json' -d '{"index":2}' "$BASE/api/retry")
[ "$code" = "200" ] && grep -q '"ok": true' "$CFG/retry.json" && pass "retry an offline channel" || fail "retry gave $code $(cat "$CFG/retry.json")"
code=$(curl -s -b "$JAR" -o "$CFG/retry.json" -w '%{http_code}' -H 'X-MV: 1' -H 'Content-Type: application/json' -d '{"index":1}' "$BASE/api/retry")
[ "$code" = "200" ] && grep -q '"ok": false' "$CFG/retry.json" && pass "retry on a live channel is a no-op" || fail "retry on live gave $code $(cat "$CFG/retry.json")"

# audio monitoring: channel 1's sound (the 700 Hz test tone) as 128k AAC for the speaker button
: > "$CFG/audio.aac"
curl -s -b "$JAR" --max-time 5 "$BASE/audio?ch=1" -o "$CFG/audio.aac" || true
abytes=$(wc -c < "$CFG/audio.aac")
mon=$(docker exec -i mvapp-$$ sh -c 'ffmpeg -v error -f aac -i pipe:0 -f s16le -ac 1 -ar 48000 pipe:1 | python3 -c "
import sys, numpy as np
a = np.frombuffer(sys.stdin.buffer.read(), np.int16).astype(float)[-48000:]
f = np.argmax(np.abs(np.fft.rfft(a))) * 48000 / len(a) if len(a) > 9600 else 0
print(round(f), int(np.abs(a).max()) if len(a) else 0)"' < "$CFG/audio.aac" 2>/dev/null || echo "0 0")
echo "    audio monitor: $abytes bytes in 5 s, tone/peak = $mon"
read -r afreq apeak <<< "$mon"
[ "$abytes" -ge 40000 ] && [ "$abytes" -le 110000 ] && [ "$afreq" -ge 680 ] && [ "$afreq" -le 720 ] && [ "$apeak" -ge 500 ]   && pass "audio monitor: channel 1's tone as ~128k AAC"   || { fail "audio monitor: $abytes bytes, $mon"; docker logs mvapp-$$ 2>&1 | grep -i "audio monitor" | tail -10; }

cfgcode=$(curl -s -b "$JAR" -o "$CFG/cfg.json" -w '%{http_code}' "$BASE/api/config")
[ "$cfgcode" = "200" ] && grep -q "$KEY" "$CFG/cfg.json" && pass "settings readable after login (single password)" || fail "api/config gave $cfgcode"

for i in $(seq 1 20); do
  h=$(docker inspect -f '{{.State.Health.Status}}' mvapp-$$)
  [ "$h" = "healthy" ] && break
  sleep 2
done
[ "$h" = "healthy" ] && pass "Docker healthcheck healthy" || fail "health status $h"

docker logs mvapp-$$ 2>&1 | grep -c "$KEY" >/dev/null && fail "stream key appears in the logs" || pass "stream key not in logs"

# clock: time zone database present, zone from the config
clk=$(curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; c=json.load(sys.stdin)["clock"]; print(c["timezone"], c["utc_offset"], c["source"])')
echo "    clock: $clk"
echo "$clk" | grep -qE '^Europe/Berlin \+0[12]00' && pass "clock in the configured zone (Europe/Berlin)" || fail "clock: $clk"

# OMT channel outputs, received inside the container with libomt
docker exec mvapp-$$ python3 -c 'import ctypes; ctypes.CDLL("libomt.so"); ctypes.CDLL("libvmx.so")'   && pass "libomt + libvmx load" || fail "OMT libraries don't load"
# no avahi-daemon in CI, so connect by address: omt://127.0.0.1:<port the sender listens on>
omt_addr() { curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; o=json.load(sys.stdin)["inputs"][int(sys.argv[1])]["out"]; print("omt://127.0.0.1:%d" % o["port"] if o.get("port") else "")' "$1" 2>/dev/null || true; }
a1=""; a2=""
for i in $(seq 1 20); do
  a1=$(omt_addr 0); a2=$(omt_addr 1)
  [ -n "$a1" ] && [ -n "$a2" ] && break
  sleep 1
done
echo "    OMT addresses: CH1=$a1 CH2=$a2"
docker logs mvapp-$$ > "$CFG/app.log" 2>&1 || true
grep -q "no avahi-daemon reachable" "$CFG/app.log" && pass "OMT without avahi-daemon: warns, keeps working by address" || fail "no avahi warning in the log"
if [ -z "$a1" ] || [ -z "$a2" ]; then
  curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; [print("    out", i["index"], i.get("out")) for i in json.load(sys.stdin)["inputs"]]' || true
  docker logs mvapp-$$ 2>&1 | grep -iE "omt|ndi|output|error|Traceback" | tail -30 || true
fi
if [ -n "$a1" ]; then
  r1=$(docker exec -i mvapp-$$ python3 - "$a1" 6 < "$(dirname "$0")/omt_recv.py" || true)
  echo "    CH1: $r1"
  echo "$r1" | python3 -c 'import sys,json; r=json.load(sys.stdin); sys.exit(0 if r["size"]=="1920x1080" and r["interlaced"] and 22<=r["video_fps"]<=27 and r["channels"]==2 and r["sample_rate"]==48000 and 44000<=r["audio_rate"]<=52000 else 1)'     && pass "OMT channel output: 1080i50 picture + stereo audio" || fail "OMT channel output: $r1"
else fail "no OMT address for CI CH1"; fi
if [ -n "$a2" ]; then
  r2=$(docker exec -i mvapp-$$ python3 - "$a2" 4 < "$(dirname "$0")/omt_recv.py" || true)
  echo "    CH2: $r2"
  echo "$r2" | python3 -c 'import sys,json; r=json.load(sys.stdin); sys.exit(0 if r["video_fps"]>=3 and r["audio"]>0 else 1)'     && pass "OMT output of a dead feed sends the slate + silence" || fail "OMT slate: $r2"
else fail "no OMT address for CI CH2"; fi

# A/V sync through a real OMT receiver: flash and tone must arrive with the same timestamp
a3=""
for i in $(seq 1 20); do a3=$(omt_addr 2); [ -n "$a3" ] && break; sleep 1; done
if [ -n "$a3" ]; then
  r3s=$(docker exec -i mvapp-$$ python3 - "$a3" 9 sync < "$(dirname "$0")/omt_recv.py" || true)
  echo "    sync: $r3s"
  echo "$r3s" | python3 -c 'import sys,json; o=json.load(sys.stdin)["offsets_ms"]; sys.exit(0 if len(o)>=3 and all(abs(x)<=20 for x in o) else 1)' \
    && pass "OMT A/V sync: flash and tone within 20 ms" || fail "OMT A/V sync: $r3s"
  # bandwidth per OMT quality (set through the settings API like the web UI does)
  bws=""
  for q in low medium high; do
    curl -s -b "$JAR" "$BASE/api/config" | python3 -c '
import sys, json
c = json.load(sys.stdin)
ins = [{"name": i["name"], "url": i["url"], "buffer_ms": i["buffer_ms"], "out": i["out"]} for i in c["inputs"]]
ins[0]["out"]["quality"] = sys.argv[1]
print(json.dumps({"inputs": ins}))' "$q" > "$CFG/q.json"
    curl -s -b "$JAR" -H 'X-MV: 1' -H 'Content-Type: application/json' -X POST --data @"$CFG/q.json" "$BASE/api/config" >/dev/null
    sleep 3
    qs=$(curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; print(json.load(sys.stdin)["inputs"][0]["out"].get("quality"))' 2>/dev/null || echo "?")
    a1=$(omt_addr 0)
    rb=$(docker exec -i mvapp-$$ python3 - "$a1" 4 bw < "$(dirname "$0")/omt_recv.py" || true)
    mb=$(echo "$rb" | python3 -c 'import sys,json; print(json.load(sys.stdin).get("mbps",0))' 2>/dev/null || echo 0)
    bws="$bws $q($qs)=${mb}"
  done
  echo "    OMT Mbit/s by quality, 1080i50 moving test pattern:$bws"
  echo "$bws" | grep -q "low(low)=.*medium(medium)=.*high(high)=" && pass "OMT quality setting applied (Mbit/s:$bws)" || fail "OMT quality setting:$bws"
else fail "no OMT address for the sync channel"; fi
nlv=$(curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; i=json.load(sys.stdin)["inputs"]; print(len(i[2]["levels"]), len(i[0]["levels"]))' 2>/dev/null || echo "? ?")
[ "$nlv" = "4 2" ] && pass "audio meters: all channels of a 4-channel feed, 1-2 by default" || fail "audio meter channels (4-ch feed, default feed): $nlv"

# monitoring: health URLs for Uptime Kuma, event history, log file
h1=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health")
h2=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health?ch=1")
h3=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health?ch=2")
h4=$(curl -s -o /dev/null -w '%{http_code}' "$BASE/health?feeds=1")
[ "$h1" = 200 ] && [ "$h2" = 200 ] && [ "$h3" = 503 ] && [ "$h4" = 503 ] \
  && pass "health: program ok, live CH1 ok, dead CH2 and feeds=1 report 503" \
  || fail "health codes: all=$h1 ch1=$h2 ch2=$h3 feeds=$h4"
curl -s "$BASE/health" | grep -q "$KEY" && fail "stream key in /health" || pass "no stream key in /health"
ev=$(curl -s -b "$JAR" "$BASE/api/events")
echo "$ev" | python3 -c 'import sys,json; t=[e["text"] for e in json.load(sys.stdin)["events"]]; sys.exit(0 if any(x.startswith("Started") for x in t) and any("CI live" in x and "live" in x for x in t) else 1)' \
  && pass "event history: start + channel live" || fail "events: $ev"
[ "$(curl -s -o /dev/null -w '%{http_code}' "$BASE/api/events")" = 401 ] && pass "events need login" || fail "events open without login"
# alert switches: saved per channel, kept when a later save leaves them out
curl -s -b "$JAR" -H 'X-MV: 1' -H 'Content-Type: application/json' -X POST \
  --data '{"alerts": {"webhook_url": "", "after_s": 30, "on_stall": false, "channels": [{"down": false, "live": true}, {}, {}, {"live": true}]}}' "$BASE/api/config" >/dev/null
curl -s -b "$JAR" -H 'X-MV: 1' -H 'Content-Type: application/json' -X POST \
  --data '{"alerts": {"webhook_url": "", "after_s": 45}}' "$BASE/api/config" >/dev/null
al=$(curl -s -b "$JAR" "$BASE/api/config" | python3 -c 'import sys,json; a=json.load(sys.stdin)["alerts"]; print(a["after_s"], a["on_stall"], a["on_start"], [(c["down"], c["live"]) for c in a["channels"]])' 2>/dev/null || echo "?")
[ "$al" = "45 False True [(False, True), (True, False), (True, False), (True, True)]" ] && pass "alert switches saved per channel and kept" || fail "alert switches: $al"
docker exec mvapp-$$ sh -c 'test -s /config/logs/multiview.log && test -s /config/logs/events.jsonl' \
  && pass "log file + event file in /config/logs" || fail "no log files in /config/logs"
docker exec mvapp-$$ grep -q "$KEY" /config/logs/multiview.log && fail "stream key in log file" || pass "stream key not in log file"

# public view (optional): picture and status without login, settings still locked
docker run -d --name mvpub-$$ -p 18081:8585 -e MV_PASSWORD="$PW" -e MV_PUBLIC_VIEW=1 "$IMG" >/dev/null
for i in $(seq 1 30); do curl -fs http://127.0.0.1:18081/healthz >/dev/null 2>&1 && break; sleep 1; done
c1=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18081/api/status)
c2=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18081/api/config)
c3=$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18081/)
[ "$c1" = "200" ] && [ "$c3" = "200" ] && [ "$c2" = "401" ] && pass "public view: page + status open, settings need login"   || fail "public view gave status=$c1 page=$c3 config=$c2"

# OMT discovery: on its own (bridge) Docker network the settings warn that vMix can't see it
warn=$(curl -s -b "$JAR" "$BASE/api/status" | python3 -c 'import sys,json; print(json.load(sys.stdin)["inputs"][0]["out"].get("network_warning",""))')
[ -n "$warn" ] && pass "bridge network: settings warn about OMT visibility" || fail "no bridge-network warning"

# OMT discovery on the host network without avahi: the program announces its sources with its
# own mDNS responder; browse for them like vMix does and receive from the address found
OCFG=$(mktemp -d)
cat > "$OCFG/config.json" <<CFGEOF
{"inputs": [{"name": "Disc", "url": "rtmp://127.0.0.1:1/none", "out": {"type": "omt", "name": "CI mDNS"}},
            {"name": "Two", "url": ""}, {"name": "Three", "url": ""}, {"name": "Four", "url": ""}]}
CFGEOF
chmod -R a+rwX "$OCFG"
docker run -d --name mvomt-$$ --network host -e MV_PORT=18090 -e MV_PASSWORD="$PW" -v "$OCFG:/config" "$IMG" >/dev/null
for i in $(seq 1 30); do curl -fs http://127.0.0.1:18090/healthz >/dev/null 2>&1 && break; sleep 1; done
found=""
for i in $(seq 1 10); do
  found=$(python3 "$(dirname "$0")/mdns_browse.py" 3 || true)
  echo "$found" | grep -q "(CI mDNS)" && break
  sleep 1
done
echo "    mDNS browse: $found"
addr=$(echo "$found" | python3 -c 'import sys,json
for s in json.load(sys.stdin):
    if s["name"].endswith("(CI mDNS)") and s["ip"] and s["port"]: print("omt://%s:%d" % (s["ip"], s["port"])); break' 2>/dev/null || true)
if [ -n "$addr" ]; then
  pass "OMT source announced on the network (mDNS, no avahi) at $addr"
  r3=$(docker exec -i mvomt-$$ python3 - "$addr" 3 < "$(dirname "$0")/omt_recv.py" || true)
  echo "    discovered source: $r3"
  echo "$r3" | python3 -c 'import sys,json; r=json.load(sys.stdin); sys.exit(0 if r["video_fps"]>=3 and r["audio"]>0 else 1)' \
    && pass "discovered OMT source delivers picture + sound" || fail "discovered OMT source: $r3"
else
  fail "OMT source not found by mDNS browse"; docker logs mvomt-$$ 2>&1 | grep -iE "mdns|omt" | tail -10
fi

echo
if [ "$fails" -eq 0 ]; then echo "All smoke tests passed"; else
  echo "$fails smoke test(s) failed"; echo "--- app log"; docker logs mvapp-$$ 2>&1 | tail -40; exit 1; fi
