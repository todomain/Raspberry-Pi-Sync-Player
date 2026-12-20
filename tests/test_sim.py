"""End-to-end tests for syncplayer in simulator mode (no Pi, no mpv needed).

The whole fleet (1 host + 4 slaves) runs inside this process on loopback
UDP ports. Run from the repository root:

    python -m pytest -q
"""
import importlib.util
import json
import os
import socket
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# set SYNCPLAYER_FILE to test another copy of the player
PLAYER = os.environ.get("SYNCPLAYER_FILE", os.path.join(ROOT, "syncplayer.py"))
_spec = importlib.util.spec_from_file_location("syncplayer", PLAYER)
sp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sp)

SHOW = "show.mp4"
DUR = 120.0          # length of the virtual video in the simulator


def free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def until(cond, timeout, what):
    """Wait until cond() is true; fail the test if it never is."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        time.sleep(0.1)
    pytest.fail(f"timed out waiting for {what}")


def gap(a, b):
    """Difference between two positions of a looping video."""
    return abs(((a - b) + DUR / 2) % DUR - DUR / 2)


class Node:
    """A host or a slave running in this process, with its background loops."""

    def __init__(self, role, port, host_port=None, name=None, **cfg):
        c = sp.base_config()
        c.role = role
        c.channel = name or f"{role}-{port}"
        c.port = port
        c.host_port = host_port or port
        c.host_ip = "127.0.0.1"
        c.bcast = "127.0.0.1"
        c.sim = True
        for k, v in cfg.items():
            setattr(c, k, v)
        self.cfg = c
        self.node = sp.Host(c) if role == "host" else sp.Slave(c)
        start = sp.start_host_threads if role == "host" else sp.start_slave_threads
        start(self.node)

    def stop(self):
        self.node.stop_flag = True
        try:
            self.node.net.s.close()       # wakes up the receive loop
        except OSError:
            pass


class Fleet:
    def __init__(self, slave_cfg=None):
        """One host and four slaves. slave_cfg is an optional list of extra
        config per slave, e.g. [{"sim_drift": 1.02}, {}, {}, {}]."""
        slave_cfg = slave_cfg or [{} for _ in range(4)]
        self.port = free_port()
        self.host = Node("host", self.port, name="screen1")
        self.slaves = [Node("slave", free_port(), host_port=self.port, name=f"screen{i + 2}",
                            **slave_cfg[i])
                       for i in range(4)]

    def play(self):
        out = self.host.node.command(f"play {SHOW}")
        assert "starting" in out, out       # the host loads and starts in the background

    def stats(self):
        return json.loads(self.host.node._stats())

    def playing(self):
        nodes = [s.node for s in self.slaves]
        return (len(self.stats()["slaves"]) == 4
                and all(s["st"] == "playing" for s in self.stats()["slaves"])
                and all(not n.player.paused() and n.loaded == SHOW for n in nodes))

    def deltas(self):
        return [s["delta_ms"] for s in self.stats()["slaves"]]

    def stop(self):
        self.host.stop()
        for s in self.slaves:
            s.stop()


@pytest.fixture
def fleet():
    f = Fleet()
    try:
        yield f
    finally:
        f.stop()


# ------------------------------------------------------------------ happy path

def test_five_screens_start_together_and_stay_in_sync():
    # screen 4 has a broken clock that runs 2% fast
    f = Fleet(slave_cfg=[{}, {}, {"sim_drift": 1.02}, {}])
    try:
        f.play()
        until(f.playing, 20, "all four slaves playing")
        time.sleep(6)                   # let the speed corrections settle
        deltas = f.deltas()
        assert all(d is not None for d in deltas), deltas
        assert all(abs(d) < 100 for d in deltas), deltas
    finally:
        f.stop()


def test_master_waits_for_the_agreed_start(fleet):
    """The host fixes a start moment a little in the future, and every screen
    starts at that moment. The master itself must wait too. If it starts
    early, it is seconds apart from the other screens and it takes a long
    time to meet again."""
    host = fleet.host.node
    fleet.play()
    until(lambda: host.sess["t0"] is not None, 5, "the host fixes the start moment")
    with host.lock:
        t0 = host.sess["t0"]
    # more than one beacon (1 s) passes before the start
    while sp.now_us() < t0 - 600_000:
        assert host.player.paused(), "the master started before the agreed moment"
        time.sleep(0.05)
    until(lambda: not host.player.paused(), 5, "the master starts at the agreed moment")
    until(fleet.playing, 20, "all four slaves playing")
    time.sleep(4)
    positions = [host.player.pos()] + [s.node.player.pos() for s in fleet.slaves]
    assert max(positions) - min(positions) < 0.3, positions


def test_seek_keeps_all_screens_together(fleet):
    """A seek gives every screen the same new start moment. The master must
    wait for it like the others. Playing on at once put it 0.8 s ahead of the
    other screens, and they needed about 8 s to meet again."""
    host = fleet.host.node
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    time.sleep(3)
    assert host.command("seek 60") == "seek -> 60.00s"
    worst = 0.0
    end = time.monotonic() + 8
    while time.monotonic() < end:
        worst = max(worst, *(abs(d) for d in fleet.deltas()))
        time.sleep(0.2)
    assert worst < 200, worst
    assert host.mspeed == 1.0              # the master had no reason to change speed
    assert 67 < host.player.pos() < 69     # and it really plays on from 60 s


def test_play_while_playing_lets_the_show_go_on(fleet):
    """"play" with no file name while the show runs must not disturb it:
    the show goes on and the timeline follows the master."""
    host = fleet.host.node
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    time.sleep(3)
    assert " now" in host.command("play")
    worst = jump = 0.0
    last = host.player.pos()
    end = time.monotonic() + 8
    while time.monotonic() < end:
        worst = max(worst, *(abs(d) for d in fleet.deltas()))
        p = host.player.pos()
        jump = max(jump, gap(p, last))
        last = p
        time.sleep(0.2)
    assert worst < 200, worst
    assert jump < 1.0, jump                # the master never jumped nor stood still
    assert host.mspeed == 1.0


def test_pause_resume_seek_and_stop(fleet):
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")

    fleet.host.node.command("pause")
    until(lambda: all(s.node.player.paused() for s in fleet.slaves), 10, "slaves paused")
    positions = [s.node.player.pos() for s in fleet.slaves] + [fleet.host.node.player.pos()]
    assert max(positions) - min(positions) < 0.3, positions

    fleet.host.node.command("resume")
    # the master waits a moment before it goes on; nothing moves in that time,
    # so the sync number must stay small from the first second on
    worst = 0.0
    end = time.monotonic() + 2.5
    while time.monotonic() < end:
        worst = max(worst, *(abs(d) for d in fleet.deltas() if d is not None))
        time.sleep(0.2)
    assert worst < 150, worst
    until(fleet.playing, 15, "slaves resumed")

    fleet.host.node.command("seek 60")
    time.sleep(6)
    host_pos = fleet.host.node.player.pos()
    for s in fleet.slaves:
        assert gap(s.node.player.pos(), host_pos) < 0.3, s.node.cfg.channel

    fleet.host.node.command("stop")
    until(lambda: all(s.node.loaded is None for s in fleet.slaves), 10, "slaves stopped")


def test_slave_that_restarts_rejoins_the_show(fleet):
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    gone = fleet.slaves[2]
    gone.stop()
    time.sleep(2)
    # the Pi came back: a new player process on the same address
    fleet.slaves[2] = Node("slave", gone.cfg.port, host_port=fleet.port, name="screen4")
    back = fleet.slaves[2].node
    until(lambda: back.loaded == SHOW and not back.player.paused(), 20, "restarted slave playing")
    time.sleep(4)
    assert gap(back.player.pos(), fleet.host.node.player.pos()) < 2


# ------------------------------------------------------------------ regressions

def test_status_shows_a_screen_that_is_seconds_late(fleet):
    """The sync number in 'status' is what a technician trusts. A screen that
    is 1.5 s late must show about 1500 ms, not a small 'ok' number."""
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    time.sleep(3)
    assert all(abs(d) < 100 for d in fleet.deltas()), fleet.deltas()
    # screen 3 now reports a position 1.5 s behind, as a real late screen would
    late = fleet.slaves[1].node
    real_send = late.net.send

    def send(msg, addr):
        if msg.get("t") == "sts":
            msg["pos"] = (msg["pos"] - 1.5) % DUR
        real_send(msg, addr)

    late.net.send = send
    until(lambda: (fleet.host.node.slaves["screen3"]["delta_ms"] or 0) < -1300, 4,
          "status reports the late screen")
    d = fleet.host.node.slaves["screen3"]["delta_ms"]
    assert -1700 < d < -1300, d


def test_slaves_follow_a_restarted_host(tmp_path, monkeypatch):
    """A host restart begins its beacon counter at 1 again. The slaves must
    still follow the new host run instead of ignoring its beacons."""
    monkeypatch.setattr(sp, "AUTOSTART_QUIET_SEC", 2)
    monkeypatch.setattr(sp, "LAST_SHOW_PATH", str(tmp_path / "last.json"))
    with open(sp.LAST_SHOW_PATH, "w") as f:
        json.dump({"file": SHOW, "loop": True}, f)

    fleet = Fleet()
    try:
        fleet.play()
        until(fleet.playing, 20, "all four slaves playing")
        # stand in for a host that has run for a day: its beacon counter is huge
        for s in fleet.slaves:
            s.node.last_bcn_seq = 50_000
        old_epoch = fleet.host.node.epoch
        fleet.host.stop()
        time.sleep(1)
        # the host service restarts: same address, counter starts at 1
        fleet.host = Node("host", fleet.port, name="screen1")
        sp.start_autostart(fleet.host.node)
        assert fleet.host.node.epoch != old_epoch
        until(lambda: fleet.host.node.sess["st"] == "playing", 40, "restarted host starts the show")
        time.sleep(6)
        for s in fleet.slaves:
            # the slave follows the NEW host run: it took the new counter and
            # its beacons are accepted and fresh
            assert s.node.host_epoch == fleet.host.node.epoch
            assert s.node.last_bcn_seq < 1000
            assert s.node.mp_ts is not None and sp.mono() - s.node.mp_ts < 2
        deltas = fleet.deltas()
        assert all(d is not None and abs(d) < 500 for d in deltas), deltas
    finally:
        fleet.stop()


def test_slave_loads_media_that_arrives_late(fleet, tmp_path):
    """A slave that boots before its video is copied must load it by itself."""
    late = fleet.slaves[1]
    late.cfg.media_dir = str(tmp_path)   # the folder is empty for now
    late.cfg.sim = False                 # makes the file check real (player stays virtual)
    fleet.play()
    others = fleet.slaves[:1] + fleet.slaves[2:]
    until(lambda: all(s.node.loaded == SHOW and not s.node.player.paused() for s in others),
          20, "the three slaves with their video playing")
    time.sleep(3)                        # every start command has been and gone
    assert late.node.loaded is None
    # the video is copied to the Pi only now: nothing but its own retry can load it
    with open(os.path.join(str(tmp_path), SHOW), "wb") as f:
        f.write(b"video")
    until(lambda: late.node.loaded == SHOW and not late.node.player.paused(),
          25, "late slave loads the video and plays")


def test_bad_packets_do_not_stop_the_show(fleet):
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    rogue = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    bad = [
        b"not json at all",
        b'{"t":"sts","ch":"x","ts":"abc","pos":"zzz"}',
        b'{"t":"sts","ch":{"a":1},"ts":{},"dur":[]}',
        b'{"t":"rdy","ch":"x","dur":"a","file":12}',
        b'{"t":"hello","ch":["a"]}',
        b'{"t":"bcn","seq":"x","file":123,"base":{},"t0":[]}',
        b'{"t":"cmd","op":"play","t0":null,"cid":5}',
        b'{"t":"ctl","text":{"not":"a string"}}',
        b'{"t":"ping","t0":"x"}',
        # garbage that claims to be a real screen
        b'{"t":"sts","ch":"screen2","ts":"abc","pos":"zzz","dur":"long"}',
        b'{"t":"sts","ch":"screen3","ts":[1,2],"pos":{"s":1}}',
        b'{"t":"rdy","ch":"screen4","dur":"a","file":12}',
    ]
    try:
        for _ in range(3):
            for raw in bad:
                rogue.sendto(raw, ("127.0.0.1", fleet.port))
                for s in fleet.slaves:
                    rogue.sendto(raw, ("127.0.0.1", s.cfg.port))
            time.sleep(0.3)
    finally:
        rogue.close()
    time.sleep(2)
    # the host still hears every screen ...
    now = sp.now_us()
    with fleet.host.node.lock:
        ages = {nm: (now - sl["last"]) / 1e6 for nm, sl in fleet.host.node.slaves.items()}
    for name in ("screen2", "screen3", "screen4", "screen5"):
        assert ages.get(name, 1e9) < 3, ages
    # ... and the garbage did not add phantom screens to the status ...
    assert set(ages) == {"screen2", "screen3", "screen4", "screen5"}, ages
    # ... and the show still runs and can still be controlled
    assert all(not s.node.player.paused() for s in fleet.slaves)
    fleet.host.node.command("pause")
    until(lambda: all(s.node.player.paused() for s in fleet.slaves), 10, "pause after bad packets")


def test_background_loops_survive_an_unexpected_error(fleet, monkeypatch):
    """No loop may die quietly. Here a function used by two host loops raises
    for a few seconds, as an unknown bug would."""
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    host = fleet.host.node
    real = host.expected
    hits = []

    def boom(at_us=None):
        hits.append(1)
        raise RuntimeError("simulated bug")

    monkeypatch.setattr(host, "expected", boom)
    time.sleep(3)
    monkeypatch.setattr(host, "expected", real)
    assert len(hits) >= 2                  # the loops ran into it again and again
    # the host still receives status from every screen and still works
    fleet.host.node.command("pause")
    until(lambda: all(s["st"] == "paused" for s in fleet.stats()["slaves"]), 15,
          "status reports still arrive after the error")
    fleet.host.node.command("resume")
    until(fleet.playing, 15, "show resumes after the error")


def test_slave_ignores_bad_beacons_and_other_hosts(fleet):
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    slave = fleet.slaves[0].node
    pinned = tuple(slave.host_addr)

    # a beacon that tries to load a file outside the media folder
    evil = {"t": "bcn", "seq": 999, "st": "playing", "file": "../../etc/passwd",
            "base": 0.0, "t0": 1, "loop": True, "mp": 0.0, "ep": 1, "epoch": "evil"}
    slave._on_bcn(evil, pinned)
    assert slave.mirror["file"] == SHOW and slave.loaded == SHOW

    # packets from another machine, even well-formed ones
    rogue = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for msg in ({"t": "ann", "ch": "rogue", "v": "0"},
                    dict(evil, file=SHOW, seq=1000), {"t": "cmd", "op": "stop", "cid": "x"}):
            rogue.sendto(json.dumps(msg).encode(), ("127.0.0.1", fleet.slaves[0].cfg.port))
    finally:
        rogue.close()
    time.sleep(1)
    assert tuple(slave.host_addr) == pinned
    assert slave.loaded == SHOW and not slave.player.paused()

    # malformed fields fed straight into the handler: dropped, never crash
    for m in ({"t": "bcn"}, {"t": "bcn", "seq": 1, "st": "weird", "file": 5},
              {"t": "bcn", "seq": 1, "st": "playing", "loop": True, "file": SHOW},
              {"t": "bcn", "seq": 1, "st": "playing", "loop": "yes", "file": SHOW, "t0": 5},
              {"t": "cmd", "op": "load", "file": "C:\\Windows\\win.ini", "cid": "a"},
              {"t": "cmd", "op": "play", "t0": "soon", "cid": "b"},
              {"t": "cmd", "op": "pause", "cid": "c"}, {"t": "cmd"}):
        if m.get("t") == "bcn":
            slave._on_bcn(m, pinned)
        else:
            slave._on_cmd(m, pinned)
    assert slave.mirror["file"] == SHOW and slave.loaded == SHOW


def test_system_clock_is_not_stepped_by_default(fleet, monkeypatch):
    calls = []
    monkeypatch.setattr(sp.os, "popen", lambda cmd: calls.append(cmd))
    slave = fleet.slaves[0].node
    slave._on_bcn({"t": "bcn", "seq": 1, "st": "paused", "file": SHOW, "base": 0.0,
                   "t0": None, "loop": True, "mp": None, "ep": sp.now_us() - 3600_000_000,
                   "epoch": "h"}, tuple(slave.host_addr))
    assert calls == []


def test_helpers_reject_bad_input():
    assert sp.num(3.5) == 3.5 and sp.num(-2) == -2
    assert sp.num("1") is None and sp.num(True) is None and sp.num(float("nan")) is None
    assert sp.file_name("show.mp4") == "show.mp4"
    for bad in ("../x", "a/b", "a\\b", "http://x", "..", ".", "", "a\x00b"):
        assert sp.file_name(bad) is None, bad


# ------------------------------------------------------------------ zero configuration

def test_autostart_waits_for_the_screens_then_plays(tmp_path, monkeypatch):
    monkeypatch.setattr(sp, "AUTOSTART_QUIET_SEC", 4)
    monkeypatch.setattr(sp, "LAST_SHOW_PATH", str(tmp_path / "last.json"))
    with open(sp.LAST_SHOW_PATH, "w") as f:
        json.dump({"file": SHOW, "loop": True}, f)

    port = free_port()
    host = Node("host", port, name="screen1")
    late = None
    try:
        sp.start_autostart(host.node)
        time.sleep(2)
        assert host.node.sess["st"] == "idle"          # nobody here yet: keep waiting
        first = Node("slave", free_port(), host_port=port, name="screen2")
        time.sleep(3)
        assert host.node.sess["st"] == "idle"          # quiet window not over yet
        until(lambda: host.node.sess["st"] == "playing", 15, "host starts by itself")
        until(lambda: first.node.loaded == SHOW and not first.node.player.paused(),
              15, "first slave playing")
        # a slow Pi that boots later joins the running show
        late = Node("slave", free_port(), host_port=port, name="screen3")
        until(lambda: late.node.loaded == SHOW and not late.node.player.paused(),
              20, "late slave joins the show")
        first.stop()
    finally:
        host.stop()
        if late:
            late.stop()


def test_send_command_round_trip(fleet):
    fleet.play()
    until(fleet.playing, 20, "all four slaves playing")
    cfg = sp.base_config()
    cfg.to = cfg.bcast = "127.0.0.1"
    cfg.port = cfg.host_port = fleet.port
    cfg.send = "status"
    out = sp.send_ctl(cfg)
    assert "master[screen1]" in out and "st=playing" in out, out
    cfg.send = "seek 30"
    out = sp.send_ctl(cfg)
    assert out == "seek -> 30.00s", out
