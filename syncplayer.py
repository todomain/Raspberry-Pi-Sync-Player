#!/usr/bin/env python3
"""
syncplayer — synchronized multi-screen video playback on Raspberry Pis.

One HOST (plays screen 1 and coordinates) and any number of SLAVES on one
LAN (a WiFi router is enough, no internet needed). Coordination is UDP:

  * the host announces itself every second; slaves estimate the clock offset
    to the host via ping/pong (minimum-RTT, NTP-style)
  * playback is scheduled at an absolute time T0 (default +2.5 s): every node
    unpauses its player at the same wall-clock instant
  * while media is loaded, the host sends a 1 s state beacon with its own
    playback position; slaves compare their position with it and correct:
        |delta| > 3 s    -> hard seek to the master position
        |delta| > 30 ms  -> playback-speed nudge (max +-5%)
  * beacons carry the full session state, so a slave that reboots, joins late
    or drops off the WiFi rejoins and re-syncs automatically

Player backend is mpv (JSON IPC). Use --sim to run without mpv for protocol
dry-runs on any OS.
"""

import argparse
import json
import math
import os
import shlex
import socket
import subprocess
import sys
import threading
import time
import traceback
import types

VERSION = "0.1.0"

# ---------------------------------------------------------------- tunables
PORT_DEFAULT     = 5005
ANNOUNCE_SEC     = 1.0    # host announces / slaves ping for clock offset
BEACON_SEC       = 1.0    # host state beacon while media is loaded
HELLO_SEC        = 2.0    # slave discovery broadcast interval
HOST_LOST_SEC    = 5.0    # slave holds frame if no host traffic for this long
PLAY_LEAD_SEC    = 2.5    # scheduled start: this far in the future
RESUME_LEAD_SEC  = 1.2
SEEK_LEAD_SEC    = 0.8
READY_TIMEOUT_SEC = 8.0   # 'play' waits this long for slaves to report loaded
STATUS_SEC       = 1.0    # slave -> host status report cadence
CMD_REPEAT       = 3      # critical commands are repeated this many times
CMD_REPEAT_GAP   = 0.12
DRIFT_SEEK_SEC   = 3.000  # beyond this: hard seek (below: speed nudge)
DRIFT_SMOOTH_SEC = 0.030  # beyond this: speed nudge
DRIFT_KP         = 0.5
DRIFT_MAX        = 0.05
POST_START_GRACE = 1.5    # no corrections right after a scheduled start
POST_SEEK_GRACE  = 1.0    # no corrections right after our own seek
AUTOSTART_QUIET_SEC = 15   # autostart: play this long after the last new slave
AUTOSTART_MAX_SEC   = 180  # autostart: longest wait when the slave count is auto
LOAD_RETRY_MAX_SEC  = 30   # slave: longest wait between tries to load the media
PLAYER_RETRY_SEC    = 5    # slave: wait between tries to restart a dead mpv

CLOCK_OFFSET_US = 0       # test hook: --sim-offset-ms
LAST_SHOW_PATH = os.path.expanduser("~/.syncplayer_last.json")


def now_us():
    return time.time_ns() // 1000 + CLOCK_OFFSET_US


def mono():
    """Monotonic clock in seconds, with the best resolution the system has
    (time.monotonic moves in 15 ms steps on Windows before Python 3.13).
    Use it for every time difference measured locally."""
    return time.perf_counter()


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def fmt(v):
    return f"{v:.2f}" if isinstance(v, (int, float)) else "?"


def num(v):
    """Return v if it is a finite number, else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v if math.isfinite(v) else None


def file_name(v):
    """Return v if it is a plain file name (no path, no URL), else None."""
    if not isinstance(v, str) or not v or len(v) > 255:
        return None
    if v in (".", "..") or any(c in v for c in "/\\:*?\0"):
        return None
    return v


def media_path(media_dir, name):
    """Full path of a media file, or None if it would lead outside media_dir."""
    name = file_name(name)
    if not name:
        return None
    root = os.path.realpath(media_dir)
    path = os.path.realpath(os.path.join(root, name))
    return path if os.path.dirname(path) == root else None


def guarded(name, loop):
    """Wrap a background loop so an error is logged and the loop restarts,
    instead of the whole function dying in silence."""
    def w():
        while True:
            try:
                loop()
                return
            except Exception as e:
                log(f"ERROR in {name}: {e!r} - restarting this loop")
                log(traceback.format_exc())
                time.sleep(1.0)
    return w


def lan_broadcast(default="255.255.255.255"):
    """Directed subnet broadcast of the first non-loopback IPv4 interface."""
    try:
        import fcntl
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        best = None
        for _idx, name in socket.if_nameindex():
            if name == "lo":
                continue
            try:
                packed = struct_pack_ifname(name)
                ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, packed)[20:24])
                nm = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x891b, packed)[20:24])
            except OSError:
                continue
            ip_i = int.from_bytes(socket.inet_aton(ip), "big")
            nm_i = int.from_bytes(socket.inet_aton(nm), "big")
            if ip_i == (ip_i & nm_i):
                continue
            bc = socket.inet_ntoa(((ip_i | (~nm_i & 0xFFFFFFFF))).to_bytes(4, "big"))
            best = bc
            if name.startswith(("wlan", "wlp", "eth", "enp")):
                break
        return best or default
    except Exception:
        return default


def struct_pack_ifname(name):
    import struct
    return struct.pack("256s", name.encode()[:15])


# ================================================================ players

class SimPlayer:
    """Virtual player for dry-runs: a clock that advances while 'playing'."""

    def __init__(self, drift=1.0):
        self.drift = drift
        self.lock = threading.Lock()
        self._path = None
        self._dur = 120.0
        self._playing = False
        self._base = 0.0
        self._anchor = None
        self._speed = 1.0

    def _pos_locked(self):
        if self._path is None:
            return None
        if not self._playing or self._anchor is None:
            return self._base
        p = self._base + (time.perf_counter() - self._anchor) * self._speed * self.drift
        if self._dur:
            p %= self._dur
        return p

    def load(self, path, timeout=None):
        with self.lock:
            self._path = path
            self._dur = 120.0
            self._playing = False
            self._base = 0.0
            self._anchor = None
        return True

    def stop(self):
        with self.lock:
            self._path = None
            self._playing = False
            self._base = 0.0
            self._anchor = None

    def pause(self):
        with self.lock:
            self._base = self._pos_locked() or 0.0
            self._playing = False
            self._anchor = None

    def unpause(self):
        with self.lock:
            if not self._playing:
                self._playing = True
                self._anchor = time.perf_counter()

    def seek_abs(self, t):
        with self.lock:
            self._base = t % self._dur if self._dur else t
            if self._playing:
                self._anchor = time.perf_counter()

    def set_speed(self, s):
        with self.lock:
            self._base = self._pos_locked() or 0.0
            self._speed = s
            if self._playing:
                self._anchor = time.perf_counter()

    def set_loop(self, on):
        pass

    def pos(self):
        with self.lock:
            return self._pos_locked()

    def dur(self):
        return self._dur

    def paused(self):
        with self.lock:
            return not self._playing

    def alive(self):
        return True

    def play_at(self, t0_local_us):
        def w():
            # count down on the monotonic clock, so a wall-clock step cannot
            # move the start time while we wait
            deadline = mono() + (t0_local_us - now_us()) / 1e6
            while True:
                rem = deadline - mono()
                if rem <= 0:
                    break
                time.sleep(rem - 0.005 if rem > 0.02 else 0.0004)
            log(f"play_at firing (late by {(now_us() - t0_local_us) / 1e6 * 1000:+.1f} ms)")
            self.unpause()
        threading.Thread(target=w, daemon=True).start()


class MpvPlayer:
    """mpv controlled over its JSON IPC socket."""

    # if mpv cannot open a video output (headless Pi, no HDMI), retry with
    # progressively more permissive output settings; last resort discards
    # video frames entirely but keeps the playback clock running
    FALLBACKS = [
        [],
        ["--vo=null", "--force-window=no"],
        ["--vo=null", "--ao=null", "--force-window=no"],
    ]

    def __init__(self, sock_path, mute=False, extra=(), env=None):
        self.sock_path = sock_path
        self.mute = mute
        self.extra = list(extra)
        self.env = env
        self.props = {}
        self.plock = threading.Lock()
        self.slock = threading.Lock()
        self.proc = None
        self.sock = None
        self.headless = False
        for attempt in range(len(self.FALLBACKS)):
            try:
                self._start(self.FALLBACKS[attempt])
            except RuntimeError as e:
                log(f"mpv startup attempt {attempt + 1} failed: {e}")
                continue
            if self.proc.poll() is None:
                if attempt:
                    self.headless = True
                    log("no display/output available — running mpv headless "
                        "with " + " ".join(self.FALLBACKS[attempt]))
                break
            log("mpv exited at startup — retrying with fallback output")
        else:
            raise RuntimeError("mpv cannot start with any output fallback")

    def _start(self, extra):
        if getattr(self, "mlog", None):
            self.mlog.close()
        try:
            os.unlink(self.sock_path)
        except OSError:
            pass
        args = [
            "mpv", "--no-terminal", "--idle=yes", "--force-window=immediate",
            "--fullscreen", "--keep-open=yes", "--osc=no",
            "--profile=fast", "--vd-lavc-dr=yes",
            "--hwdec=auto", "--cache=yes", "--demuxer-readahead-secs=8",
            "--demuxer-max-bytes=64M",
            "--mute=" + ("yes" if self.mute else "no"),
            "--input-ipc-server=" + self.sock_path,
        ] + combined_vo(self.extra, list(extra))
        tag = os.path.basename(self.sock_path).replace(".sock", "")
        self.mlog = open(f"/tmp/{tag}-mpv.log", "ab", buffering=0)
        self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                     stderr=self.mlog, env=self.env)
        sock = None
        for _ in range(50):
            if self.proc.poll() is not None:
                break
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.connect(self.sock_path)
                break
            except OSError:
                if sock is not None:
                    sock.close()
                    sock = None
                time.sleep(0.1)
        if sock is None:
            if self.proc.poll() is None:
                self.proc.terminate()
                raise RuntimeError("cannot connect to mpv IPC socket")
            return
        self.sock = sock
        threading.Thread(target=self._rx, daemon=True).start()
        for i, name in enumerate(("pause", "time-pos", "duration", "path"), 1):
            self.cmd("observe_property", i, name)

    def _rx(self):
        buf = b""
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line:
                        continue
                    try:
                        m = json.loads(line)
                    except ValueError:
                        continue
                    if m.get("event") == "property-change":
                        with self.plock:
                            # mpv puts the value in "data" ("value" on old builds)
                            self.props[m.get("name")] = m.get("data", m.get("value"))
        except OSError:
            pass

    def cmd(self, *a):
        data = json.dumps({"command": list(a)}) + "\n"
        try:
            with self.slock:
                self.sock.sendall(data.encode())
        except OSError:
            pass

    def get(self, k, d=None):
        with self.plock:
            return self.props.get(k, d)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def load(self, path, timeout=10.0):
        self._set_pause(True)
        self.cmd("loadfile", path, "replace")
        t0 = time.time()
        resent = False
        while time.time() - t0 < timeout:
            if self.get("path") == path and self.get("duration") is not None:
                return True
            if not resent and time.time() - t0 > 3.0:
                # rare startup race: mpv dropped the early IPC command
                self.cmd("loadfile", path, "replace")
                resent = True
            if self.proc.poll() is not None:
                return False
            time.sleep(0.1)
        return False

    def stop(self):
        self.cmd("stop")

    def _set_pause(self, want):
        # mpv can silently drop a pause change sent while a file is still
        # settling after load; use set_property and confirm, with retries
        for i in range(6):
            self.cmd("set_property", "pause", want)
            time.sleep(0.05 + 0.1 * i)
            if bool(self.get("pause", want)) == want:
                return True
        log(f"warning: mpv did not confirm pause->{want}")
        return False

    def pause(self):
        self._set_pause(True)

    def unpause(self):
        self._set_pause(False)

    def seek_abs(self, t):
        self.cmd("seek", round(t, 3), "absolute+exact")

    def set_speed(self, s):
        self.cmd("set_property", "speed", round(s, 5))

    def set_loop(self, on):
        self.cmd("set_property", "loop-file", "inf" if on else "no")

    def pos(self):
        p = self.get("time-pos")
        return None if p is None else float(p)

    def dur(self):
        d = self.get("duration")
        return None if d is None else float(d)

    def paused(self):
        return bool(self.get("pause", True))

    def play_at(self, t0_local_us):
        def w():
            # count down on the monotonic clock, so a wall-clock step cannot
            # move the start time while we wait
            deadline = mono() + (t0_local_us - now_us()) / 1e6
            while True:
                rem = deadline - mono()
                if rem <= 0:
                    break
                time.sleep(rem - 0.005 if rem > 0.02 else 0.0004)
            log(f"play_at firing (late by {(now_us() - t0_local_us) / 1e6 * 1000:+.1f} ms)")
            self.unpause()
        threading.Thread(target=w, daemon=True).start()


def drm_display_connected():
    """True if any DRM/HDMI connector reports a connected display (Pi/Linux)."""
    import glob
    try:
        for p in glob.glob("/sys/class/drm/card*-*/status"):
            with open(p) as f:
                if f.read().strip().startswith("connected"):
                    return True
        return len(glob.glob("/sys/class/drm/card*-*/status")) == 0
    except OSError:
        return True


def combined_vo(*groups):
    """Merge flag groups; when a fallback sets --vo=null it must REPLACE
    earlier vo selections, not stack behind them (last --vo wins in mpv)."""
    flat = [a for g in groups for a in g]
    if any(a == "--vo=null" for a in flat):
        vos = [a for a in flat if a.startswith("--vo=")]
        rest = [a for a in flat if not a.startswith("--vo=")]
        return rest + vos
    return flat


def session_env():
    # environment of the running labwc session: mpv must see the same
    # environment as a manually launched player or Mesa falls back to
    # software rendering. environ is null-separated, so convert via tr.
    env = dict(os.environ)
    try:
        for d in glob.glob('/proc/[0-9]*/comm'):
            pid = d.split('/')[2]
            try:
                with open(d) as f:
                    if 'labwc' not in f.read():
                        continue
            except OSError:
                continue
            out = os.popen("tr '\0' '\n' < /proc/" + pid + "/environ").read()
            for line in out.splitlines():
                if '=' in line:
                    k, _, v = line.partition('=')
                    env[k] = v
            break
    except Exception:
        pass
    return env


def wayland_session():
    """Runtime dir + display socket of the local graphical session (labwc)."""
    import glob as _glob
    for d in sorted(_glob.glob("/run/user/*/wayland-*")):
        if os.path.exists(d):
            return os.path.dirname(d), os.path.basename(d)
    return None, None


PLAYER_ENV = None  # env for mpv so it can open a window on the desktop session


def make_player(cfg):
    global PLAYER_ENV
    if cfg.sim:
        return SimPlayer(cfg.sim_drift)
    extra = list(cfg.mpv_extra)
    if drm_display_connected():
        deadline = time.time() + 90
        rd = disp = None
        while time.time() < deadline:
            rd, disp = wayland_session()
            if rd:
                break
            time.sleep(1.0)
        if rd:
            # desktop session present: mpv opens a fullscreen window on it.
            # force OpenGL: this build defaults gpu/vulkan and v3dv exhausts
            # GPU memory on the 1GB Pi desktop -> frozen frame 0.
            # NB: default audio-clock sync (not display-desync) so playback
            # speed corrections actually take effect
            PLAYER_ENV = session_env()
            PLAYER_ENV.update({"XDG_RUNTIME_DIR": rd, "WAYLAND_DISPLAY": disp})
            extra += ["--vo=gpu", "--gpu-api=opengl"]
            log(f"desktop session found ({disp}) — mpv fullscreen window (OpenGL)")
        else:
            extra += ["--vo=drm"]
            log("no desktop session — using direct DRM output")
    else:
        # no screen attached: null outputs so playback is clocked purely by
        # the system clock (the ping/pong sync keeps that aligned) — avoids
        # slow drift from missing vsync/audio timing sources
        extra += ["--vo=null", "--force-window=no", "--ao=null"]
        log("no display connected — running mpv with null audio+video")
    return MpvPlayer(f"/tmp/syncplayer-{cfg.channel}.sock", cfg.mute, extra, env=PLAYER_ENV)


# ================================================================ network

class Net:
    def __init__(self, port):
        self.default_port = port
        self.s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.s.bind(("", port))
        self.lock = threading.Lock()

    def send(self, msg, addr):
        data = json.dumps(msg, separators=(",", ":")).encode() + b"\n"
        try:
            with self.lock:
                self.s.sendto(data, addr)
        except OSError:
            pass

    def recv(self):
        # a send to a dead port can latch an ICMP reset into the socket
        # (WinError 10054); it must not kill the receive loop
        while True:
            try:
                data, addr = self.s.recvfrom(65536)
            except ConnectionResetError:
                continue
            except OSError:
                time.sleep(0.05)
                continue
            try:
                return json.loads(data.decode().strip()), addr
            except (ValueError, UnicodeDecodeError):
                return None, addr


HELP = """commands:
  load FILE     load media on all nodes (paused, same FILE name on every Pi)
  play [FILE]   load (optional) + synchronized start on all channels
  pause         freeze all channels
  resume        continue from the frozen position
  stop          stop playback (screens go black)
  seek SEC      jump all channels to SEC seconds
  loop on|off   loop at end of file
  status        all nodes: state, position, sync error (delta), rtt
  stats         JSON status (used by --mon)
  ls            list media files on the host
  quit          stop the host process"""


# ================================================================ host

class Host:
    def __init__(self, cfg):
        self.cfg = cfg
        self.player = make_player(cfg)
        self.net = Net(cfg.port)
        self.slaves = {}   # name -> {addr, st, pos, ts, dur, file, delta_ms, rtt_ms, off_ms, last}
        self.sess = {"file": None, "st": "idle", "base": 0.0, "t0": None, "loop": True}
        self.lock = threading.Lock()
        self.cmd_lock = threading.Lock()
        self.stop_flag = False
        self.mspeed = 1.0
        # identifies this host run; a slave uses it to notice a host restart
        self.epoch = os.urandom(4).hex()
        self.bcn_n = 0          # beacon sequence number, see _beacon_loop
        from collections import deque
        self.wire = deque(maxlen=200)

    def wire_log(self, d, typ, peer, detail=""):
        """Record one UDP exchange for the live monitor (--mon)."""
        self.wire.append({"t": now_us(), "d": d, "ty": typ, "p": peer, "x": detail})

    # ---- session math -------------------------------------------------
    def expected(self, at_us=None):
        with self.lock:
            s = dict(self.sess)
        if s["file"] is None:
            return None
        if s["st"] != "playing" or s["t0"] is None:
            return s["base"]
        at = now_us() if at_us is None else at_us
        # before the agreed start moment the show stands at "base"
        p = s["base"] + max(0.0, (at - s["t0"]) / 1e6)
        d = self.player.dur()
        if s["loop"] and d:
            p %= d
        elif d:
            p = min(p, d)
        return p

    def slave_addrs(self):
        cut = now_us() - 8_000_000
        with self.lock:
            out = []
            for sl in self.slaves.values():
                if sl.get("last", 0) > cut and sl.get("addr"):
                    out.append(tuple(sl["addr"]))
            return out

    # ---- background loops ---------------------------------------------
    def _announce_loop(self):
        while not self.stop_flag:
            self.net.send({"t": "ann", "ch": self.cfg.channel, "v": VERSION},
                          (self.cfg.bcast, self.cfg.port))
            time.sleep(ANNOUNCE_SEC)

    def _beacon_loop(self):
        while not self.stop_flag:
            # the counter lives on the object, so it keeps growing even if this
            # loop is restarted after an error (slaves drop lower numbers)
            self.bcn_n += 1
            n = self.bcn_n
            with self.lock:
                s = dict(self.sess)
            if not self.cfg.sim and not self.player.alive():
                log("mpv died — restarting")
                self._restart_player(s)
                time.sleep(2)
                continue
            if s["file"]:
                # master self-heal: never seek for small drift — each seek
                # restarts the audio pipeline and causes the next drift.
                # Speed-nudge like a slave; seek only for real runaway.
                if s["st"] == "playing":
                    started = s["t0"] is not None and now_us() >= s["t0"]
                    # never start before the agreed moment: every screen
                    # starts at t0, so an early master is seconds apart
                    if (started or s["t0"] is None) and self.player.paused():
                        self.player.unpause()
                    exp = self.expected()
                    pos = self.player.pos()
                    d = self.player.dur()
                    if started and exp is not None and pos is not None:
                        delta = pos - exp
                        if s["loop"] and d and abs(delta) > d - 1.0:
                            delta -= round(delta / d) * d
                        if abs(delta) > 3.0:
                            log(f"master runaway {delta * 1000:+.0f} ms -> seek {exp:.2f}s")
                            self.player.seek_abs(exp)
                        elif abs(delta) > 0.06:
                            spd = 1.0 - max(-0.05, min(0.05, delta * 0.3))
                            if abs(spd - self.mspeed) > 1e-4:
                                self.player.set_speed(spd)
                                self.mspeed = spd
                        elif self.mspeed != 1.0:
                            self.player.set_speed(1.0)
                            self.mspeed = 1.0
                msg = {"t": "bcn", "st": s["st"], "file": s["file"],
                       "base": round(s["base"], 3), "t0": s["t0"],
                       "dur": self.player.dur(), "loop": s["loop"],
                       "mp": self.player.pos(), "ep": now_us(), "seq": n,
                       "epoch": self.epoch}
                with self.lock:
                    name_by_addr = {tuple(sl.get("addr") or ()): nm
                                    for nm, sl in self.slaves.items()}
                for addr in self.slave_addrs():
                    self.net.send(msg, addr)
                    self.wire_log(">", "BCN", name_by_addr.get(addr, str(addr[0])),
                                  f"{s['st']} master-pos={fmt(self.expected())}s")
                if n % 5 == 0:
                    self.net.send(msg, (self.cfg.bcast, self.cfg.port))
            time.sleep(BEACON_SEC)

    def _restart_player(self, s):
        proc = getattr(self.player, "proc", None)
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(3)
            except Exception:
                pass
        try:
            self.player = make_player(self.cfg)
        except Exception as e:
            log(f"mpv restart failed: {e!r}")
            return False
        if s["file"]:
            self.player.load(os.path.join(self.cfg.media_dir, s["file"]))
            with self.lock:
                self.sess["loop"] = s["loop"]
            self.player.set_loop(s["loop"])
            if s["st"] == "paused":
                self.player.pause()
                self.player.seek_abs(s["base"])
            elif s["st"] == "playing":
                exp = self.expected()
                if exp is not None:
                    self.player.seek_abs(exp)
                self.player.unpause()
        return True

    def _rx_loop(self):
        while not self.stop_flag:
            m, addr = self.net.recv()
            if not m or not isinstance(m, dict):
                continue
            t = m.get("t")
            ch = m.get("ch")
            name = ch if isinstance(ch, str) and 0 < len(ch) <= 32 else None
            if t in ("hello", "ping", "rdy", "sts") and name is None:
                continue        # every message from a screen carries its name
            if t == "hello":
                self._reg(name, addr)
                self.net.send({"t": "ann", "ch": self.cfg.channel, "v": VERSION}, addr)
            elif t == "ping":
                self._reg(name, addr)
                self.wire_log("<", "PING", name, "clock sync")
                self.net.send({"t": "pong", "t0": m.get("t0"), "th": now_us()}, addr)
                self.wire_log(">", "PONG", name, f"rtt={self.slaves.get(name, {}).get('rtt_ms', '?')}ms")
            elif t == "rdy":
                dur, f = num(m.get("dur")), file_name(m.get("file"))
                self.wire_log("<", "RDY", name, f"dur={fmt(dur)}s file={f}")
                with self.lock:
                    sl = self.slaves.get(name)
                    if sl:
                        sl.update(dur=dur, file=f, last=now_us())
                log(f"ready: {name} dur={fmt(dur)}s")
            elif t == "sts":
                pos, ts = num(m.get("pos")), num(m.get("ts"))
                rtt, off = num(m.get("rtt_ms")), num(m.get("off_ms"))
                raw_st = m.get("st")
                st = raw_st if isinstance(raw_st, str) and len(raw_st) <= 16 else None
                self.wire_log("<", "STS", name,
                              f"st={st} pos={fmt(pos)}s rtt={fmt(rtt)}ms")
                with self.lock:
                    # only a screen that said hello (or pinged) may report status
                    sl = self.slaves.get(name)
                    if sl is not None:
                        sl.update(addr=addr, st=st, pos=pos,
                                  ts=ts, dur=num(m.get("dur")), file=file_name(m.get("file")),
                                  rtt_ms=rtt, off_ms=off,
                                  last=now_us())
                if sl is None:
                    continue
                exp = self.expected(ts)
                dur = num(self.player.dur())
                with self.lock:
                    sl = self.slaves.get(name)
                    loop = self.sess.get("loop")
                    if sl and exp is not None and pos is not None and dur and dur > 0:
                        # in seconds; a looping video wraps at its full length
                        delta = pos - exp
                        if loop:
                            delta -= round(delta / dur) * dur
                        sl["delta_ms"] = round(delta * 1000, 1)
                    elif sl:
                        sl["delta_ms"] = None
            elif t == "ctl":
                text = m.get("text")
                threading.Thread(target=self._ctl_job,
                                 args=(text if isinstance(text, str) else "", addr),
                                 daemon=True).start()

    def _reg(self, name, addr):
        with self.lock:
            sl = self.slaves.setdefault(name, {"name": name})
            sl["addr"] = list(addr)
            sl["last"] = now_us()

    def _ctl_job(self, text, addr):
        out = self.command(text)
        self.net.send({"t": "ctlout", "text": out}, addr)
        log(f"ctl<{addr[0]}> {text} -> {out.splitlines()[0] if out else ''}")

    def _run_async(self, job):
        def w():
            with self.cmd_lock:
                try:
                    job()
                except Exception as e:
                    log(f"async command failed: {e!r}")
        threading.Thread(target=w, daemon=True).start()

    # ---- commands ------------------------------------------------------
    def _send_cmd(self, payload):
        payload.update(t="cmd", cid=f"{now_us()}-{id(payload)}", epoch=self.epoch)
        targets = self.slave_addrs()
        self.wire_log(">", "CMD", f"*{len(targets)} slaves*",
                      f"op={payload.get('op')} base={payload.get('base', '')}")

        def w():
            for _ in range(CMD_REPEAT):
                for addr in targets:
                    self.net.send(payload, addr)
                self.net.send(payload, (self.cfg.bcast, self.cfg.port))
                time.sleep(CMD_REPEAT_GAP)
        threading.Thread(target=w, daemon=True).start()

    def command(self, line):
        try:
            tok = shlex.split(line)
        except ValueError:
            return "parse error (unbalanced quotes)"
        if not tok:
            return ""
        if tok[0].lower() == "play" and len(tok) > 1:
            name = tok[1]
            self._run_async(lambda: self._cmd_play(name))
            who = f"{self.cfg.slaves} slaves" if self.cfg.slaves > 0 else "all slaves"
            return (f"load+play {name} starting — waits up to "
                    f"{READY_TIMEOUT_SEC:.0f}s for {who} (see status)")
        with self.cmd_lock:
            return self._dispatch(tok)

    def _dispatch(self, tok):
        c = tok[0].lower()
        if c == "help":
            return HELP
        if c == "status":
            return self._status()
        if c == "stats":
            return self._stats()
        if c == "ls":
            try:
                names = sorted(os.listdir(self.cfg.media_dir))
            except OSError:
                return f"cannot list {self.cfg.media_dir}"
            return "\n".join(names[:50]) or "(empty)"
        if c == "load":
            return self._cmd_load(tok[1]) if len(tok) > 1 else "usage: load FILE"
        if c == "play":
            return self._cmd_play(None)
        if c == "pause":
            return self._cmd_pause()
        if c == "resume":
            return self._cmd_resume()
        if c == "stop":
            return self._cmd_stop()
        if c == "seek":
            return self._cmd_seek(tok[1]) if len(tok) > 1 else "usage: seek SECONDS"
        if c == "loop":
            return self._cmd_loop(tok[1] if len(tok) > 1 else "")
        if c == "quit":
            self.stop_flag = True
            return "bye"
        return f"unknown command {c!r} (try: help)"

    def _cmd_load(self, name):
        name = os.path.basename(name)
        path = os.path.join(self.cfg.media_dir, name)
        if not self.cfg.sim and not os.path.isfile(path):
            return f"host: file not found: {path}"
        if not self.player.load(path):
            return "host: mpv failed to load file (check codec/container)"
        d = self.player.dur()
        with self.lock:
            self.sess.update(file=name, st="paused", base=0.0, t0=None)
            lp = self.sess["loop"]
        self.player.set_loop(lp)
        self._send_cmd({"op": "load", "file": name})
        warn = "" if d else "  (duration unknown — prefer MP4)"
        return f"loaded {name} on host (dur={fmt(d)}s){warn}"

    def _wait_ready(self):
        want = self.cfg.slaves
        if want <= 0:
            # no fixed count: wait for every slave that has checked in so far
            with self.lock:
                want = sum(1 for sl in self.slaves.values() if sl.get("addr"))
            if want == 0:
                return "solo"
        got = 0
        deadline = time.time() + READY_TIMEOUT_SEC
        while time.time() < deadline and not self.stop_flag:
            with self.lock:
                s = dict(self.sess)
                got = sum(1 for sl in self.slaves.values()
                          if sl.get("file") == s["file"] and sl.get("dur"))
            if got >= want:
                return f"{got}/{want} slaves ready"
            time.sleep(0.2)
        return f"ready timeout — proceeding with {got}/{want}"

    def _cmd_play(self, name=None):
        extra = ""
        if name:
            r = self._cmd_load(name)
            if "not found" in r or "failed" in r:
                return r
            extra = " (" + self._wait_ready() + ")"
        with self.lock:
            s = dict(self.sess)
            if s["file"] is None:
                return "nothing loaded — use: play FILE"
            st_prev = s["st"]
        base = s["base"]
        # "play" while already playing (no new file): nothing to prepare, the
        # show simply goes on and the timeline follows the master's position.
        # A start in the future would put the master ahead of its own timeline.
        going_on = st_prev == "playing"
        if going_on:
            p = self.player.pos()
            if p is not None:
                base = p
        lead = 0.0 if going_on else PLAY_LEAD_SEC
        t0 = now_us() + int(lead * 1e6)
        with self.lock:
            self.sess.update(st="playing", base=base, t0=t0)
        try:
            with open(LAST_SHOW_PATH, "w") as f:
                json.dump({"file": s["file"], "loop": s["loop"]}, f)
        except OSError:
            pass
        if not going_on:
            self.player.seek_abs(base)
        self.player.play_at(t0)
        self._send_cmd({"op": "play", "t0": t0, "base": round(base, 3)})
        when = "now" if going_on else f"in {lead:.1f}s"
        return f"PLAY {s['file']} from {base:.2f}s {when}{extra}"

    def _cmd_pause(self):
        with self.lock:
            if self.sess["st"] != "playing":
                return "not playing"
        p = self.player.pos()
        base = p if p is not None else self.expected()
        with self.lock:
            self.sess.update(st="paused", base=base, t0=None)
        self.player.pause()
        self._send_cmd({"op": "pause", "base": round(base, 3)})
        return f"paused at {base:.2f}s"

    def _cmd_resume(self):
        with self.lock:
            s = dict(self.sess)
            if s["file"] is None:
                return "nothing loaded"
            if s["st"] == "playing":
                return "already playing"
        t0 = now_us() + int(RESUME_LEAD_SEC * 1e6)
        with self.lock:
            self.sess.update(st="playing", t0=t0)
        self.player.seek_abs(s["base"])
        self.player.play_at(t0)
        self._send_cmd({"op": "play", "t0": t0, "base": round(s["base"], 3)})
        return f"resume at {s['base']:.2f}s in {RESUME_LEAD_SEC:.1f}s"

    def _cmd_stop(self):
        with self.lock:
            self.sess.update(file=None, st="idle", base=0.0, t0=None)
        self.player.stop()
        try:
            os.remove(LAST_SHOW_PATH)
        except OSError:
            pass
        self._send_cmd({"op": "stop"})
        return "stopped (screens black)"

    def _cmd_seek(self, sec):
        try:
            sec = float(sec)
        except ValueError:
            return "usage: seek SECONDS"
        with self.lock:
            if self.sess["file"] is None:
                return "nothing loaded"
            st = self.sess["st"]
        d = self.player.dur()
        if d:
            sec %= d
        with self.lock:
            self.sess["base"] = sec
        if st == "playing":
            t0 = now_us() + int(SEEK_LEAD_SEC * 1e6)
            with self.lock:
                self.sess["t0"] = t0
            # the master waits at the new position until the agreed moment,
            # as on a first start. Playing on at once would keep it ahead
            # of the other screens for a long time.
            self.player.pause()
            self.player.seek_abs(sec)
            self.player.play_at(t0)
            self._send_cmd({"op": "play", "t0": t0, "base": sec})
        else:
            self.player.pause()
            self.player.seek_abs(sec)
            self._send_cmd({"op": "pause", "base": sec})
        return f"seek -> {sec:.2f}s"

    def _cmd_loop(self, arg):
        with self.lock:
            if arg in ("on", "off"):
                on = arg == "on"
            else:
                on = not self.sess["loop"]
            self.sess["loop"] = on
        self.player.set_loop(on)
        self._send_cmd({"op": "loop", "on": on})
        return f"loop {'on' if on else 'off'}"

    def _stats(self):
        with self.lock:
            s = dict(self.sess)
            s_loop = s["loop"]
            rows = [dict(x) for x in self.slaves.values()]
        return json.dumps({
            "master": {"ch": self.cfg.channel, "st": s["st"], "file": s["file"],
                       "pos": self.player.pos(), "dur": self.player.dur(),
                       "loop": s["loop"]},
            "slaves": [{"name": r.get("name"),
                        "ip": (r.get("addr") or ("?", 0))[0],
                        "st": r.get("st"), "pos": r.get("pos"),
                        "delta_ms": r.get("delta_ms"), "rtt_ms": r.get("rtt_ms"),
                        "age_s": round((now_us() - r.get("last", 0)) / 1e6, 1)}
                       for r in rows],
            "wire": list(self.wire)[-12:],
            "now": now_us(),
        })

    def _status(self):
        with self.lock:
            s = dict(self.sess)
            s_loop = s["loop"]
            rows = [dict(x) for x in self.slaves.values()]
        out = [f"master[{self.cfg.channel}] st={s['st']} file={s['file']} "
               f"pos={fmt(self.player.pos())} dur={fmt(self.player.dur())} "
               f"loop={'on' if s['loop'] else 'off'}"]
        for sl in sorted(rows, key=lambda r: str(r.get("name"))):
            age = (now_us() - sl.get("last", 0)) / 1e6
            dm = sl.get("delta_ms")
            dm_s = "?" if dm is None else f"{dm:+.0f}ms"
            rtt = sl.get("rtt_ms")
            rtt_s = "?" if rtt is None else f"{rtt:.1f}"
            state = "OFFLINE" if age > 8 else sl.get("st", "?")
            out.append(f"  {str(sl.get('name')):8} {str(sl.get('addr', ('?',))[0]):15} "
                       f"st={state:8} pos={fmt(sl.get('pos'))} delta={dm_s:>8} "
                       f"rtt={rtt_s}ms")
        return "\n".join(out)


def _auto_resume(h, file):
    """After boot: wait for the screens to check in, then restart the show.
    Boots can be slow and unequal. With a fixed slave count we wait up to
    15 min for all of them. With the count on auto (0) we start AUTOSTART_QUIET_SEC
    after the last new slave appears, AUTOSTART_MAX_SEC at the latest."""
    want = getattr(h.cfg, "slaves", 0) or 0
    log("auto-resume: waiting for screens to check in")
    waited = quiet = seen = 0
    limit = 900 if want > 0 else AUTOSTART_MAX_SEC
    while waited < limit:
        if h.stop_flag:
            return
        n = len(h.slave_addrs())
        if want > 0:
            if n >= want:
                break
        elif n > 0:
            if n == seen:
                quiet += 2
                if quiet >= AUTOSTART_QUIET_SEC:
                    break
            else:
                quiet = 0
            seen = n
        time.sleep(2)
        waited += 2
    time.sleep(5)
    with h.lock:
        idle = h.sess["file"] is None
    if idle and not h.stop_flag:
        log(f"auto-resuming last show: {file}")
        out = h.command(f"play {file}")
        log(f"auto-resume: {out}")


def start_host_threads(h):
    """Start the host's background loops (shared with the test suite)."""
    for name, loop in (("host rx", h._rx_loop), ("host announce", h._announce_loop),
                       ("host beacon", h._beacon_loop)):
        threading.Thread(target=guarded(name, loop), daemon=True).start()


def start_autostart(h):
    """After boot: restart the last show once the screens have checked in."""
    if not h.cfg.autostart:
        return
    try:
        with open(LAST_SHOW_PATH) as f:
            last = json.load(f)
    except (OSError, ValueError):
        return
    if isinstance(last, dict) and file_name(last.get("file")):
        threading.Thread(target=_auto_resume, args=(h, last["file"]),
                         daemon=True).start()


def run_host(cfg):
    h = Host(cfg)
    start_host_threads(h)
    start_autostart(h)
    log(f"HOST {cfg.channel} udp:{cfg.port} bcast={cfg.bcast} "
        f"media={cfg.media_dir} sim={cfg.sim}")
    log("type 'help' for commands (or control remotely with --send)")
    try:
        while not h.stop_flag:
            line = sys.stdin.readline()
            if not line:
                time.sleep(0.5)
                continue
            line = line.strip()
            if not line:
                continue
            out = h.command(line)
            print(out, flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        h.stop_flag = True
        proc = getattr(h.player, "proc", None)
        if not cfg.sim and proc is not None:
            proc.terminate()
        log("host down")


# ================================================================ slave

class Slave:
    def __init__(self, cfg):
        self.cfg = cfg
        self.player = make_player(cfg)
        self.net = Net(cfg.port)
        self.host_addr = (cfg.host_ip, cfg.host_port) if cfg.host_ip else None
        self.last_host = 0
        self.mirror = {"file": None, "st": "idle", "base": 0.0, "t0": None,
                       "loop": True, "seq": 0}
        self.loaded = None
        self.loading = False
        self.off_us = 0
        self.rtt_ms = None
        self.off_samples = []
        self.recent = set()
        self.grace_until = 0
        self.hold = False
        self.last_speed = 1.0
        self.mp_pos = None      # master's actual player position
        self.mp_ts = None       # when that position was measured (monotonic clock)
        self.last_clk_step = 0  # last time we stepped the system clock
        self.last_bcn_seq = 0
        self.host_epoch = None  # identifies the host run we follow
        self.ping_mono = None   # when the last clock-sync ping was sent
        self.next_load_try = 0.0    # monotonic: earliest next try to load the media
        self.load_failures = 0
        self.next_player_try = 0.0  # monotonic: earliest next try to restart mpv
        self._missing_log = ("", 0)
        self._drop_log = ("", 0.0)
        self.lock = threading.Lock()
        self.stop_flag = False

    def host_now(self):
        return now_us() + self.off_us

    # ---- session math ---------------------------------------------------
    def _expected(self):
        with self.lock:
            s = dict(self.mirror)
        if not s["file"]:
            return None
        if s["st"] != "playing" or s["t0"] is None:
            return s["base"]
        p = s["base"] + (self.host_now() - s["t0"]) / 1e6
        d = self.player.dur()
        if s["loop"] and d:
            p %= d
        elif d:
            p = min(p, d)
        return p

    def _dropped(self, why):
        """Log an ignored packet, at most one line per reason every 10 s."""
        now = mono()
        if self._drop_log[0] != why or now - self._drop_log[1] > 10:
            log(f"ignored: {why}")
            self._drop_log = (why, now)

    # ---- background loops -------------------------------------------------
    def _rx_loop(self):
        while not self.stop_flag:
            m, addr = self.net.recv()
            if not m or not isinstance(m, dict):
                continue
            t = m.get("t")
            if t not in ("ann", "bcn", "pong", "cmd"):
                continue
            addr = tuple(addr)
            # trust one host only: the configured one, or the first one we hear
            if self.host_addr is None:
                if t != "ann":
                    continue
                self.host_addr = addr
            elif addr != tuple(self.host_addr):
                self._dropped(f"packet from {addr[0]}:{addr[1]} (not our host)")
                continue
            if self.hold:
                self.hold = False
                log("host back in contact")
            self.last_host = now_us()
            if t == "ann":
                self.net.send({"t": "ping", "ch": self.cfg.channel,
                               "t0": now_us()}, addr)
                self.ping_mono = mono()
            elif t == "bcn":
                self._on_bcn(m, addr)
            elif t == "cmd":
                self._on_cmd(m, addr)
            elif t == "pong":
                self._on_pong(m)

    def _on_pong(self, m):
        t0, th = m.get("t0"), m.get("th")
        if not isinstance(t0, int) or not isinstance(th, int) or self.ping_mono is None:
            return
        rtt = max(int((mono() - self.ping_mono) * 1e6), 0)   # monotonic clock
        if rtt > 2_000_000:
            return
        self.off_samples.append((rtt, th + rtt // 2 - now_us()))
        if len(self.off_samples) > 10:
            self.off_samples = self.off_samples[-10:]
        best = min(self.off_samples)
        self.off_us = best[1]
        self.rtt_ms = round(best[0] / 1000, 1)

    def _new_host(self, epoch):
        """A host run we have not seen before (first contact, or the host
        restarted): its sequence numbers start over, so forget the old ones
        and the old master position."""
        self.host_epoch = epoch
        self.last_bcn_seq = 0
        self.mp_pos = self.mp_ts = None

    def _on_bcn(self, m, addr):
        seq, st = m.get("seq"), m.get("st")
        base, t0, ep = num(m.get("base")), num(m.get("t0")), num(m.get("ep"))
        f = m.get("file")
        if f is not None and not file_name(f):
            self._dropped("beacon with a bad file name")
            return
        if (not isinstance(seq, int) or st not in ("idle", "paused", "playing")
                or not isinstance(m.get("loop"), bool)
                or (st == "playing" and t0 is None)):
            self._dropped("beacon with bad fields")
            return
        epoch = m.get("epoch")
        if epoch != self.host_epoch:
            self._new_host(epoch)
        if seq and seq <= self.last_bcn_seq:
            return
        self.last_bcn_seq = seq
        with self.lock:
            file_changed = self.mirror["file"] != f
            self.mirror.update(file=f, st=st, base=base or 0.0, t0=t0,
                               loop=m.get("loop"), seq=seq)
        mp = num(m.get("mp"))
        if mp is not None:
            self.mp_pos = mp
            self.mp_ts = mono()   # local monotonic clock at receipt — never mix clocks
        # keep the system clock aligned with the master's clock (optional, see
        # --step-clock): offline boots restore stale fake-hwclock times
        if self.cfg.step_clock and ep is not None:
            off = now_us() - ep
            if abs(off) > 2_000_000 and now_us() - self.last_clk_step > 300_000_000:
                self.last_clk_step = now_us()
                sec, ms = divmod(ep, 1_000_000)
                os.popen(f"sudo -n /bin/date -s @{sec}.{ms:03d} >/dev/null 2>&1")
                log(f"system clock was {off / 1e6:+.1f} s off master — stepping to master time")
                # every offset sample taken before the step is wrong now; our
                # clock equals the master's, so start again from zero offset
                self.off_samples = []
                self.off_us = 0
                self.rtt_ms = None
                self.mp_ts = None
        if file_changed:
            self.next_load_try = 0.0
            self.load_failures = 0
            self._ensure_loaded_async()
        self._reconcile()

    def _on_cmd(self, m, addr):
        cid, op = m.get("cid"), m.get("op")
        if not isinstance(cid, str) or not isinstance(op, str):
            return
        with self.lock:
            if cid in self.recent:
                return
            self.recent.add(cid)
            while len(self.recent) > 64:
                self.recent.pop()
        epoch = m.get("epoch")
        if epoch is not None and epoch != self.host_epoch:
            self._new_host(epoch)
        f = m.get("file")
        if f is not None and not file_name(f):
            self._dropped("command with a bad file name")
            return
        base, t0 = num(m.get("base")), num(m.get("t0"))
        if op == "load":
            if not f:
                return
            with self.lock:
                self.mirror.update(file=f, st="paused", base=0.0, t0=None)
            self.next_load_try = 0.0
            self._ensure_loaded_async()
            self._reconcile()
        elif op == "play":
            if t0 is None:
                return
            with self.lock:
                self.mirror.update(st="playing", t0=t0, base=base or 0.0)
            if self.loaded is None and mono() >= self.next_load_try:
                self._ensure_loaded_async()
            self.grace_until = mono() + POST_START_GRACE
            self._reconcile()
        elif op == "pause":
            if base is None:
                return
            with self.lock:
                self.mirror.update(st="paused", base=base, t0=None)
            self._reconcile()
        elif op == "stop":
            with self.lock:
                self.mirror.update(file=None, st="idle", base=0.0, t0=None)
            self.loaded = None
            self.player.stop()
        elif op == "loop":
            on = bool(m.get("on"))
            with self.lock:
                self.mirror["loop"] = on
            self.player.set_loop(on)

    # ---- media loading ----------------------------------------------------
    def _ensure_loaded_async(self):
        if self.loading:
            return
        self.loading = True

        def w():
            try:
                self._ensure_loaded()
            finally:
                self.loading = False
            self._reconcile()
        threading.Thread(target=w, daemon=True).start()

    def _missing(self, msg):
        now = time.time()
        if self._missing_log[0] != msg or now - self._missing_log[1] > 10:
            log(f"missing media: {msg}")
            self._missing_log = (msg, now)

    def _retry_later(self):
        """Wait before the next try to load: 5 s, 10 s, 20 s, then every 30 s."""
        self.load_failures += 1
        self.next_load_try = mono() + min(5 * 2 ** (self.load_failures - 1),
                                          LOAD_RETRY_MAX_SEC)

    def _check_media(self):
        """Keep trying to load the session file while it is not loaded
        (it may be missing, or the player may have failed or restarted)."""
        with self.lock:
            f = self.mirror.get("file")
        if not f or self.loaded == f or self.loading:
            return
        if mono() < self.next_load_try:
            return
        self._ensure_loaded_async()

    def _ensure_loaded(self):
        with self.lock:
            f = self.mirror.get("file")
        path = media_path(self.cfg.media_dir, f) if f else None
        if not f:
            if self.loaded:
                self.player.stop()
                self.loaded = None
            return
        if path is None:
            self._missing(f"{f!r} is not a valid file name")
            self.loaded = None
            return
        if self.loaded == f:
            return
        if not self.cfg.sim and not os.path.isfile(path):
            self._missing(f"media not found yet: {path}")
            self._retry_later()
            return
        ok = self.player.load(path, timeout=60)
        self.loaded = f if ok else None
        if not ok:
            log("player failed to load the file — trying again later")
            self._retry_later()
            return
        self.load_failures = 0
        with self.lock:
            lp = self.mirror.get("loop", True)
        self.player.set_loop(lp)
        if self.host_addr:
            self.net.send({"t": "rdy", "ch": self.cfg.channel, "file": f,
                           "dur": self.player.dur()}, tuple(self.host_addr))

    def _restart_player(self):
        """mpv died: start a new one. The media is loaded again by _check_media."""
        log("mpv died — restarting")
        proc = getattr(self.player, "proc", None)
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(3)
            except Exception:
                pass
        try:
            self.player = make_player(self.cfg)
        except Exception as e:
            log(f"mpv restart failed: {e!r}")
            return
        self.loaded = None
        self.next_load_try = 0.0
        self.load_failures = 0

    def _wrap_delta(self, pos, exp, s, d):
        delta = pos - exp
        if s.get("loop") and d and abs(delta) > d - 1.0:
            delta -= round(delta / d) * d
        return delta

    # ---- staying in sync ----------------------------------------------------
    def _reconcile(self):
        if self.hold:
            return
        with self.lock:
            s = dict(self.mirror)
        if not s["file"] or self.loaded != s["file"]:
            if not s["file"] and self.loaded:
                self.player.stop()
                self.loaded = None
            return
        if s["st"] == "playing":
            if s["t0"] is None:
                return
            if self.player.paused():
                rem = (s["t0"] - self.host_now()) / 1e6
                if rem > 0.05:
                    self.player.seek_abs(s["base"])
                    self.player.play_at(s["t0"] - self.off_us)
                else:
                    exp = self._expected()
                    if exp is not None:
                        self.player.seek_abs(exp)
                    self.player.unpause()
            else:
                # already playing
                rem = (s["t0"] - self.host_now()) / 1e6
                pos = self.player.pos()
                if rem > 0.05:
                    # a new start moment is coming (a seek): the master waits
                    # at the new position until then, so we do the same
                    self.player.pause()
                    self.player.seek_abs(s["base"])
                    self.player.play_at(s["t0"] - self.off_us)
                elif pos is not None:
                    # hard re-anchor if we are far from the master timeline
                    exp = self._expected()
                    if exp is not None and abs(self._wrap_delta(pos, exp, s, self.player.dur())) > DRIFT_SEEK_SEC:
                        self.player.seek_abs(exp)
                        self.player.set_speed(1.0)
                        self.last_speed = 1.0
                        self.grace_until = mono() + POST_SEEK_GRACE
                        log(f"re-anchor to master at {exp:.2f}s")
        else:
            if not self.player.paused():
                self.player.pause()
            pos = self.player.pos()
            if pos is None or abs(pos - s["base"]) > 0.05:
                self.player.seek_abs(s["base"])

    def _correct_loop(self):
        while not self.stop_flag:
            time.sleep(0.5)
            if self.hold:
                continue
            if not self.cfg.sim and not self.player.alive():
                if mono() >= self.next_player_try:
                    self.next_player_try = mono() + PLAYER_RETRY_SEC
                    self._restart_player()
                continue
            self._check_media()
            with self.lock:
                s = dict(self.mirror)
            if self.hold or not s["file"] or self.loaded != s["file"] \
                    or s["st"] != "playing":
                continue
            if self.player.paused():
                self._reconcile()
                continue
            if mono() < self.grace_until:
                continue
            pos = self.player.pos()
            d = self.player.dur()
            # primary target: the master screen's actual position, extrapolated
            # in the SLAVE's own clock from beacon arrival — immune to the
            # clock offsets between units
            if self.mp_pos is not None and self.mp_ts is not None:
                exp = self.mp_pos + (mono() - self.mp_ts)
                if d:
                    exp %= d
            else:
                exp = self._expected()
            if pos is None or exp is None:
                continue
            delta = self._wrap_delta(pos, exp, s, d)
            ad = abs(delta)
            if ad > DRIFT_SEEK_SEC:
                self.player.seek_abs(exp)
                self.player.set_speed(1.0)
                self.last_speed = 1.0
                self.grace_until = mono() + POST_SEEK_GRACE
                log(f"resync: off {delta * 1000:+.0f} ms -> seek {exp:.2f}s")
            elif ad > DRIFT_SMOOTH_SEC:
                # ahead of the master -> slow down, behind -> speed up
                spd = 1.0 - max(-DRIFT_MAX, min(DRIFT_MAX, delta * DRIFT_KP))
                if abs(spd - self.last_speed) > 1e-4:
                    self.player.set_speed(spd)
                    self.last_speed = spd
            elif self.last_speed != 1.0:
                self.player.set_speed(1.0)
                self.last_speed = 1.0

    def _sts_loop(self):
        while not self.stop_flag:
            time.sleep(STATUS_SEC)
            if not self.host_addr:
                continue
            with self.lock:
                st = self.mirror["st"]
            self.net.send({"t": "sts", "ch": self.cfg.channel, "st": st,
                           "pos": self.player.pos(), "ts": self.host_now(),
                           "dur": self.player.dur(), "file": self.loaded,
                           "rtt_ms": self.rtt_ms,
                           "off_ms": round(self.off_us / 1000, 1)}, self.host_addr)

    def _hello_loop(self):
        while not self.stop_flag:
            if self.host_addr is None:
                self.net.send({"t": "hello", "ch": self.cfg.channel},
                              (self.cfg.bcast, self.cfg.host_port))
            else:
                # keeps the host replying with announces, which drives the
                # ping/pong clock-offset exchange every second
                self.net.send({"t": "hello", "ch": self.cfg.channel},
                              tuple(self.host_addr))
            if self.host_addr and self.last_host and \
                    now_us() - self.last_host > int(HOST_LOST_SEC * 1e6):
                if not self.hold:
                    log("host lost — holding frame, searching...")
                    self.hold = True
                with self.lock:
                    was_playing = self.mirror["st"] == "playing"
                if was_playing:
                    self.player.pause()
                if not self.cfg.host_ip:
                    self.host_addr = None
                # the host may come back as a new run, with lower sequence numbers
                self.host_epoch = None
                self.last_bcn_seq = 0
                self.mp_pos = self.mp_ts = None
                self.last_host = now_us()
            time.sleep(HELLO_SEC)


def start_slave_threads(s):
    """Start the slave's background loops (shared with the test suite)."""
    for name, loop in (("slave rx", s._rx_loop), ("slave hello", s._hello_loop),
                       ("slave correct", s._correct_loop), ("slave status", s._sts_loop)):
        threading.Thread(target=guarded(name, loop), daemon=True).start()


def run_slave(cfg):
    s = Slave(cfg)
    start_slave_threads(s)
    log(f"SLAVE {cfg.channel} udp:{cfg.port} media={cfg.media_dir} sim={cfg.sim}")
    log("waiting for host..." if not cfg.host_ip else f"host at {cfg.host_ip}:{cfg.host_port}")
    try:
        while not s.stop_flag:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        s.stop_flag = True
        proc = getattr(s.player, "proc", None)
        if not cfg.sim and proc is not None:
            proc.terminate()
        log("slave down")


# ================================================================ remote control

def send_ctl(cfg):
    if not cfg.to:
        return "no target — use --to HOST_IP"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", 0))
    s.settimeout(3.0)
    s.sendto((json.dumps({"t": "ctl", "text": cfg.send}) + "\n").encode(),
             (cfg.to, cfg.host_port if cfg.to != cfg.bcast else cfg.port))
    deadline = time.time() + 2.5
    while time.time() < deadline:
        try:
            data, _addr = s.recvfrom(65536)
            m = json.loads(data.decode().strip())
            if m.get("t") == "ctlout":
                return m.get("text", "")
        except socket.timeout:
            break
        except (OSError, ValueError):
            break
    return "no reply from host"


# ================================================================ live monitor

def _mon_render(d, color=True):
    def c(text, code):
        return f"\x1b[{code}m{text}\x1b[0m" if color else text

    def severity(v):
        a = abs(v)
        return "32" if a < 30 else ("33" if a < 100 else "31")

    m = d.get("master", {})
    lines = [f"master[{m.get('ch')}]  {m.get('st', '?')}  file={m.get('file')}  "
             f"pos={fmt(m.get('pos'))}/{fmt(m.get('dur'))}s  "
             f"loop={'on' if m.get('loop') else 'off'}"]
    deltas = []
    for sl in sorted(d.get("slaves", []), key=lambda r: str(r.get("name"))):
        dm = sl.get("delta_ms")
        age = sl.get("age_s")
        offline = age is None or age > 8
        st = f"{('OFFLINE' if offline else (sl.get('st') or '?')):8}"
        if offline:
            st = c(st, "31")
        if dm is None:
            dtxt = "       ?"
        else:
            dtxt = c(f"{dm:+7.1f}ms", severity(dm))
            if not offline:
                deltas.append(dm)
        lines.append(f"  {str(sl.get('name')):8} {str(sl.get('ip')):15} {st}  "
                     f"pos={fmt(sl.get('pos'))}  delta={dtxt}  "
                     f"rtt={fmt(sl.get('rtt_ms'))}ms")
    if deltas:
        worst = max(abs(x) for x in deltas)
        spread = max(deltas + [0.0]) - min(deltas + [0.0])
        lines.append(f"sync   worst={c(f'{worst:5.0f}ms', severity(worst))}  "
                     f"spread={spread:5.0f}ms   (ok<30ms  warn<100ms)")
    lines.append("")
    lines.append(c("udp wire (live packets, master <-> slaves)", "2"))
    for w in d.get("wire", [])[-9:]:
        ts = time.strftime("%H:%M:%S", time.localtime(w.get("t", 0) / 1e6))
        arrow = "->" if w.get("d") == ">" else "<-"
        lines.append(c(f" {ts}  {arrow} {str(w.get('ty')):5} {str(w.get('p')):9.9} "
                       f"{str(w.get('x'))[:46]}", "2"))
    lines.append("refresh 1s · Ctrl-C to quit")
    return lines


def run_monitor(cfg):
    target = cfg.to or "127.0.0.1"
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.bind(("", 0))
    s.settimeout(0.8)
    tty = sys.stdout.isatty()
    if tty:
        if os.name == "nt":
            os.system("")
        print("\x1b[2J", end="", flush=True)
    try:
        while True:
            s.sendto((json.dumps({"t": "ctl", "text": "stats"}) + "\n").encode(),
                     (target, cfg.host_port))
            reply = None
            try:
                while True:
                    data, _addr = s.recvfrom(65536)
                    m = json.loads(data.decode().strip())
                    if m.get("t") == "ctlout":
                        reply = m.get("text", "")
                        break
            except (socket.timeout, OSError, ValueError):
                pass
            if reply is None:
                lines = [f"waiting for host at {target}:{cfg.host_port} ..."]
            else:
                try:
                    lines = _mon_render(json.loads(reply), color=tty)
                except ValueError:
                    lines = [reply[:400]]
            header = time.strftime("%H:%M:%S") + "  syncplayer monitor -> " + target
            if tty:
                print("\x1b[H" + "".join(l + "\x1b[K\n" for l in [header] + lines),
                      end="", flush=True)
                time.sleep(0.2)
            else:
                print("\n".join([header] + lines), flush=True)
                return
    except KeyboardInterrupt:
        pass
    finally:
        if tty:
            print()


# ================================================================ config

def parse_args():
    ap = argparse.ArgumentParser(
        prog="syncplayer",
        description="Synchronized multi-screen video player (host + slaves over UDP)")
    ap.add_argument("--config", help="JSON config file")
    ap.add_argument("--role", choices=["host", "slave"])
    ap.add_argument("--channel",
                    help="screen name shown in status (default: this machine's hostname)")
    ap.add_argument("--media-dir", default=None, help="where the videos are (default /srv/videos)")
    ap.add_argument("--port", type=int, help="my UDP bind port (default 5005)")
    ap.add_argument("--host-port", type=int, help="port the host listens on (default 5005)")
    ap.add_argument("--host-ip", help="slave: skip discovery, unicast this host")
    ap.add_argument("--bcast", help="broadcast address (default: subnet broadcast)")
    ap.add_argument("--slaves", type=int,
                    help="host: number of slaves to wait for (default 0 = wait for all that check in)")
    ap.add_argument("--mpv-extra", action="append", default=[],
                    help='extra mpv args, e.g. --mpv-extra "--vo=gpu --fps=60"')
    ap.add_argument("--mute", action="store_true",
                    help="silence this node's audio (nodes are unmuted by default)")
    ap.add_argument("--mon", action="store_true",
                    help="live sync dashboard (run on the host)")
    ap.add_argument("--sim", action="store_true", help="dry-run without mpv")
    ap.add_argument("--sim-drift", type=float, default=1.0, help="sim clock drift factor")
    ap.add_argument("--sim-offset-ms", type=int, default=0, help="sim clock offset")
    ap.add_argument("--send", help='send a command to a host, e.g. --send "status"')
    ap.add_argument("--to", help="target host IP for --send")
    ap.add_argument("--step-clock", action="store_true",
                    help="slave: set this Pi's system clock to the host's clock "
                         "(needs a sudoers rule for 'date -s'; off by default)")
    return ap, ap.parse_args()


def base_config():
    """A config with every field on its default (used by build_cfg and the tests)."""
    cfg = types.SimpleNamespace()
    cfg.role = None
    cfg.channel = socket.gethostname()
    cfg.media_dir = "/srv/videos"
    cfg.port = PORT_DEFAULT
    cfg.host_port = PORT_DEFAULT
    cfg.host_ip = None
    cfg.bcast = lan_broadcast()
    cfg.slaves = 0            # 0 = auto: wait for every slave that checks in
    cfg.autostart = True
    cfg.mute = False
    cfg.mon = False
    cfg.sim = False
    cfg.sim_drift = 1.0
    cfg.sim_offset_ms = 0
    cfg.mpv_extra = []
    cfg.send = None
    cfg.to = None
    cfg.step_clock = False
    return cfg


def build_cfg():
    global CLOCK_OFFSET_US
    ap, a = parse_args()
    conf = {}
    if a.config:
        try:
            with open(a.config) as f:
                conf = json.load(f)
        except (OSError, ValueError) as e:
            sys.exit(f"bad config {a.config}: {e}")

    def pick(key, default=None):
        v = getattr(a, key, None)
        return v if v is not None else conf.get(key, default)

    cfg = base_config()
    cfg.role = pick("role")
    cfg.channel = pick("channel") or socket.gethostname()
    cfg.media_dir = pick("media_dir", "/srv/videos")
    cfg.port = pick("port", PORT_DEFAULT)
    cfg.host_port = pick("host_port", PORT_DEFAULT)
    cfg.host_ip = pick("host_ip")
    cfg.bcast = pick("bcast") or lan_broadcast()
    cfg.slaves = int(pick("slaves", 0) or 0)
    cfg.autostart = conf.get("autostart", True)
    cfg.mute = a.mute or bool(conf.get("mute", False))
    cfg.mon = a.mon or bool(conf.get("mon", False))
    cfg.sim = a.sim or bool(conf.get("sim", False))
    cfg.sim_drift = a.sim_drift
    cfg.sim_offset_ms = a.sim_offset_ms
    cfg.step_clock = a.step_clock or bool(conf.get("step_clock", False))
    cfg.mpv_extra = []
    for item in (a.mpv_extra or conf.get("mpv_extra", [])):
        cfg.mpv_extra.extend(shlex.split(item))
    cfg.send = a.send
    cfg.to = a.to
    CLOCK_OFFSET_US = cfg.sim_offset_ms * 1000

    return cfg


def main():
    cfg = build_cfg()
    if cfg.mon:
        run_monitor(cfg)
        return
    if cfg.send is not None:
        print(send_ctl(cfg))
        return
    if not cfg.sim and not sys.platform.startswith("linux"):
        sys.exit("mpv backend needs Linux — use --sim for a dry-run on this OS")
    if cfg.role == "host":
        run_host(cfg)
    elif cfg.role == "slave":
        run_slave(cfg)
    else:
        sys.exit("need --role host|slave (or --send CMD)")


if __name__ == "__main__":
    main()
