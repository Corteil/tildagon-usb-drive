"""The app with the real SD drivers, on the fake hexpansion from the drivers' own tests.
Needs https://github.com/Corteil/tildagon-sd-driver beside this repository, or its folder in
SD_DRIVER. The drivers are tried as they are written and as they are shortened for the
hexpansion's chip. Run: python3 tests/test_app.py"""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVERS = os.environ.get("SD_DRIVER") or os.path.join(os.path.dirname(ROOT), "tildagon-sd-driver")
if not os.path.exists(DRIVERS + "/tests/fakes.py"):
    sys.exit("needs tildagon-sd-driver, see the top of this file")
sys.path[:0] = [DRIVERS + "/tests", DRIVERS + "/tools"]
import build  # noqa: E402
import cases  # noqa: E402  (installs the fake badge modules)
import fakes  # noqa: E402
from fakes import BUS, CLOCK, HWCard, mod  # noqa: E402

GB = 2 * 1024 * 1024
VFS = sys.modules["vfs"]
_mount = VFS.mount


def mount(*a):
    if a:
        return _mount(*a)
    return [(None, p) for p in VFS.mounts]


VFS.mount = mount
USB = []


class USBDevice:
    BUILTIN_CDC, BUILTIN_DEFAULT = "cdc", types.SimpleNamespace(desc_dev=0, desc_cfg=0)

    def active(self, on):
        USB.append(on)

    def config(self, *a):
        USB.append("normal")


sys.modules["machine"].USBDevice = USBDevice
mod("micropython", const=lambda x: x)
B = {"CONFIRM": "confirm", "CANCEL": "cancel"}
sys.modules["events.input"].BUTTON_TYPES = B
sys.modules["events.input"].ButtonDownEvent = object
apps = []
mod("system.scheduler", scheduler=types.SimpleNamespace(apps=apps))
_on = sys.modules["system.eventbus"].eventbus
sys.modules["system.eventbus"].eventbus = types.SimpleNamespace(on=lambda *a: None, emit=_on.emit)

pkg = types.ModuleType("ud")
pkg.__path__ = [ROOT]
sys.modules["ud"] = pkg
from ud import app, label, usbcore  # noqa: E402

usbcore.get = lambda: types.SimpleNamespace(init=lambda *a, **k: USB.append("drive"))


class Ctx:
    CENTER = MIDDLE = 0

    def __init__(self):
        self.said = []

    def text(self, t):
        assert len(t) * self.font_size * 0.5 < 215, "too wide: " + t
        self.said.append(t)
        return self

    def text_width(self, t):
        return len(t) * self.font_size * 0.5

    def __getattr__(self, name):
        return lambda *a: self


def frame(a, n=1):
    for _ in range(n):
        CLOCK.sleep(50)
        a.update(50)
        c = Ctx()
        a.draw(c)
    return " ".join(c.said)


def press(a, b):
    a._down(types.SimpleNamespace(button=[B[b]]))


def look(d, ms=2000):
    """Let the driver's card detect run for a while."""
    async def go():
        t = asyncio.ensure_future(d.background_task())
        for _ in range(200):
            await real_sleep(0)
        t.cancel()
    real_sleep = asyncio.sleep

    async def quick(ms):
        await real_sleep(0)
    cases.NS["sleep_ms"] = quick
    asyncio.run(go())


def setup(board, c1, c2=None, short=True, auto=True, **kw):
    src = build.read("src/core.py") + "\n\n" + build.read("src/board_%s.py" % board)
    src = build.minify(build.shorten(src)) if short else src
    cases.load(src.replace("from asyncio import sleep_ms", "sleep_ms = None"))
    kind = cases.NS["__app_export__"]
    kind.KEYS = getattr(kind, build.shorten("KEYS") if short else "KEYS")      # for fresh()
    d = cases.fresh(c1, c2, auto=auto, **kw)
    if board == "dual":
        look(d)
    else:
        d.mount(1)
    del USB[:]
    a = app.UsbDriveApp()
    apps[:] = [object(), a, d]
    return a, d


def clean():
    assert not BUS.errors, BUS.errors


def two_cards(short):
    one, two = HWCard(4 * GB), HWCard(16 * GB)
    a, d = setup("dual", one, two, short)
    assert sorted(VFS.mounts) == ["/sdcard_1_1", "/sdcard_1_2"], VFS.mounts
    s = frame(a, 2)
    assert a.state == "sharing" and "Eject both" in s and "4.0 GB + 16.0 GB" in s, s
    assert not VFS.mounts and not d.mounts                       # the badge let go of both
    u = a.msc.units
    assert [x.blocks for x in u] == [4 * GB, 16 * GB]
    assert [x.product for x in u] == ["SD card 1_1", "SD card 1_2"]
    for i in range(40):                                          # each to its own card
        u[i % 2].bdev.writeblocks(100 + i, bytes([i + 1]) * 512)
    for i in range(40):
        b = bytearray(512)
        u[i % 2].bdev.readblocks(100 + i, b)
        assert b == bytes([i + 1]) * 512
        assert (two if i % 2 else one).data[100 + i] == b and 100 + i not in (one if i % 2 else two).data
    u[1].bdev.writeblocks(5, b"z" * 512)                         # the last write is still going on
    u[0].ejected = True
    assert "Now eject card 1_2" in frame(a)
    press(a, "CANCEL")
    assert a.confirm and "Not ejected" in frame(a)               # one of the two isn't
    press(a, "CONFIRM")
    cuts = BUS.cuts
    u[1].ejected = True
    s = frame(a)
    assert a.state == "returning" and "Restarting" in s and not VFS.mounts, s
    press(a, "CONFIRM"), press(a, "CANCEL")                      # neither may get in between
    assert a.state == "returning"
    s = frame(a)
    assert a.state == "done" and "Ejected" in s and not a.bad, s
    assert BUS.cuts == cuts + 1                                  # the hexpansion was restarted
    assert sorted(VFS.mounts) == ["/sdcard_1_1", "/sdcard_1_2"] and d.opts[0] is True
    assert USB == ["drive", False, "normal", True]
    cuts = BUS.cuts
    look(d)
    assert BUS.cuts == cuts and len(VFS.mounts) == 2             # and the driver leaves it at that
    press(a, "CONFIRM")                                          # pressed while the badge was busy
    assert a.state == "done"
    frame(a, 30)
    press(a, "CONFIRM")                                          # share again
    assert a.state == "sharing" and not VFS.mounts
    a.minimise()                                                 # leaving gives them back at once
    assert a.state == "done" and len(VFS.mounts) == 2
    clean()


def leaving(short):
    """Leaving must not share again: the badge calls update() a few more times first."""
    a, d = setup("dual", HWCard(4 * GB), HWCard(16 * GB), short)
    frame(a, 2)
    for u in a.msc.units:
        u.ejected = True
    frame(a, 2)
    n = USB.count("drive")
    press(a, "CANCEL")
    frame(a, 40)
    assert a.state == "left" and len(VFS.mounts) == 2 and USB.count("drive") == n
    a._opened(types.SimpleNamespace(app=d))                      # some other app is opened
    frame(a, 2)
    assert a.state == "left"
    a._opened(types.SimpleNamespace(app=a))                      # this one is
    frame(a, 2)
    assert a.state == "sharing" and USB.count("drive") == n + 1
    a._opened(types.SimpleNamespace(app=a))
    frame(a, 2)
    assert a.state == "sharing" and USB.count("drive") == n + 1
    a.minimise()
    clean()


def names():
    """A card somebody named is asked for by that name."""
    card = lambda name, text: types.SimpleNamespace(name=name, label=text)      # noqa: E731
    unit = lambda gone: types.SimpleNamespace(ejected=gone, gone=False)         # noqa: E731
    text = lambda *c: app.eject_text(c, [unit(True)] * (len(c) - 1) + [unit(False)])  # noqa: E731
    assert text(card("1_1", "A"), card("6_1", "PHOTOS")) == "Now eject PHOTOS (6_1)"
    assert text(card("1_1", "A"), card("6_1", "")) == "Now eject card 6_1"
    assert text(card("1_1", "A"), card("", "PHOTOS")) == "Now eject PHOTOS"
    assert text(card("1_1", "A"), card("", "")) == "Now eject the SD card"


def named(short):
    """Cards with names, and naming one, through the driver with both cards on one bus."""
    if not shutil.which("mkfs.fat", path=os.environ["PATH"] + ":/usr/sbin"):
        print("skipped named: needs dosfstools")
        return
    pair = []
    for name in ("ONE", "TWO"):
        with tempfile.NamedTemporaryFile() as f:
            f.truncate(64 << 20)
            subprocess.run([shutil.which("mkfs.fat", path=os.environ["PATH"] + ":/usr/sbin"), "-F", "32", "-n", name, f.name],
                           check=True, capture_output=True)
            c = HWCard(4 * GB)
            raw = open(f.name, "rb").read()
            for i in range(0, len(raw), 512):
                if any(raw[i:i + 512]):
                    c.data[i // 512] = raw[i:i + 512]
            pair.append(c)
    a, d = setup("dual", pair[0], pair[1], short)
    was = [dict(c.data) for c in pair]
    assert label.rename("/sdcard_1_2", "photos", [d]) == "PHOTOS"
    assert sorted(VFS.mounts) == ["/sdcard_1_1", "/sdcard_1_2"] and VFS.mounts["/sdcard_1_2"] is d.cards[2]
    assert pair[0].data == was[0]                                # the other card is as it was
    assert len([k for k in pair[1].data if pair[1].data[k] != was[1].get(k)]) == 1
    frame(a, 2)
    assert [c.label for c in a.cards] == ["ONE", "PHOTOS"]
    a.msc.units[0].ejected = True
    assert "Now eject PHOTOS (1_2)" in frame(a)
    a.msc.units[1].ejected = True
    frame(a, 2)
    assert a.state == "done" and len(VFS.mounts) == 2
    clean()


def one_in_dual(short):
    a, d = setup("dual", HWCard(4 * GB), None, short)
    assert d.mode == "SD 1-bit"
    s = frame(a, 2)
    assert "Eject on the computer" in s and len(a.msc.units) == 1, s
    cuts = BUS.cuts
    BUS.slots[2] = HWCard(8 * GB)                                # put in while sharing
    BUS.slots[2], late = None, BUS.slots[2]                      # (the fake bus allows one in SD mode)
    a.msc.units[0].bdev.writeblocks(1, b"q" * 512)
    a.msc.units[0].ejected = True
    BUS.slots[2] = None
    frame(a, 2)
    assert a.state == "done" and list(VFS.mounts) == ["/sdcard_1_1"] and BUS.cuts > cuts
    BUS.slots[2] = late
    look(d)
    assert len(VFS.mounts) == 2                                  # auto mount works again
    clean()


def put_in_while_sharing(short):
    a, d = setup("dual", HWCard(4 * GB), None, short, fast=False)
    assert d.mode == "SPI"
    frame(a, 2)
    BUS.slots[2] = HWCard(8 * GB)
    look(d)
    assert not VFS.mounts and a.msc.units[0].bdev is d.cards[1]  # nothing mounted or restarted
    a.msc.units[0].ejected = True
    frame(a, 2)
    look(d)
    assert sorted(VFS.mounts) == ["/sdcard_1_1", "/sdcard_1_2"], VFS.mounts
    clean()


def pulled_out(short):
    a, d = setup("dual", HWCard(4 * GB), HWCard(8 * GB), short)
    frame(a, 2)
    BUS.slots[1] = None
    look(d)
    assert "Now eject card 1_2" in frame(a) and a.state == "sharing"
    BUS.slots[2] = None
    look(d)
    frame(a, 2)
    assert a.state == "done" and a.msg == "Card taken out" and not VFS.mounts and not a.bad, a.msg
    frame(a, 30)
    press(a, "CONFIRM")
    assert a.state == "nocard"


def single(short):
    for fast in (False, True):
        a, d = setup("single", HWCard(4 * GB), None, short, fast=fast)
        assert list(VFS.mounts) == ["/sdcard_1"]
        s = frame(a, 2)
        assert a.state == "sharing" and not VFS.mounts and a.msc.units[0].product == "SD card 1", s
        a.msc.units[0].bdev.writeblocks(9, b"k" * 512)
        a.msc.units[0].ejected = True
        frame(a, 2)
        assert a.state == "done" and not a.bad and list(VFS.mounts) == ["/sdcard_1"] == list(d.mounts.values())
        clean()


def plain_driver():
    """Somebody else's app with one SDCard: as before, unmounted and mounted here."""
    BUS.reset()
    VFS.mounts.clear()
    BUS.slots[1] = HWCard(GB)
    sd = fakes.SDCard(1)
    d = types.SimpleNamespace(sd=sd, mounted=True, automount=True, config=types.SimpleNamespace(port=3))
    _mount(sd, "/sdcard")
    a = app.UsbDriveApp()
    apps[:] = [d]
    frame(a)
    assert a.state == "sharing" and not VFS.mounts and not d.mounted and not d.automount
    a.msc.units[0].ejected = True
    frame(a, 2)
    assert a.state == "done" and list(VFS.mounts) == ["/sdcard"] and d.mounted and d.automount
    _mount(sd, "/sdcard_2")                                      # whose is which can't be told
    a = app.UsbDriveApp()
    frame(a)
    assert a.state == "nocard" and len(VFS.mounts) == 2


def twelve():
    """Six ports with two cards each: more than the drivers manage so far, so with stand-ins."""
    class Dev:
        def __init__(self):
            self.data = {}

        def ioctl(self, op, arg):
            return 32 * GB

        def readblocks(self, n, buf):
            buf[:] = self.data.get(n, bytes(512))

        def writeblocks(self, n, buf):
            self.data[n] = bytes(buf)

    class Dual:
        CARDS, mode, seen = (1, 2), "SD 1-bit", [None, True, True]

        def __init__(self, port):
            self.config, self.opts, self.mounts = types.SimpleNamespace(port=port), [True], {}
            self.cards = {1: Dev(), 2: Dev()}
            self.devs = dict(self.cards)
            self.mount(1), self.mount(2)

        def mount(self, n):
            self.cards = self.devs
            path = "/sdcard_%d" % n
            if path in VFS.mounts:
                path = "/sdcard_%d_%d" % (self.config.port, n)
            VFS.mounts[path], self.mounts[n] = self.cards[n], path

        def umount(self, n):
            del VFS.mounts[self.mounts.pop(n)]

        def stop(self):
            self.cards = {}

    VFS.mounts.clear()
    apps[:] = [Dual(p) for p in range(1, 7)]
    before = sorted(VFS.mounts)
    assert len(before) == 12
    a = app.UsbDriveApp()
    s = frame(a, 2)
    units = a.msc.units
    assert "12 cards, 384.0 GB" in s and "Eject all 12" in s and len(units) == 12, s
    assert [u.product for u in units] == ["SD card " + p[8:] for p in before]
    for i, u in enumerate(units):
        u.bdev.writeblocks(7, bytes([i]) * 512)
    for i, u in enumerate(units):
        assert u.bdev.data == {7: bytes([i]) * 512}
    apps[2].cards = {2: apps[2].devs[2]}                         # /sdcard_3_1 is pulled out
    frame(a)
    assert [u.product for u in units if u.gone] == ["SD card 3_1"]
    apps[2].cards = apps[2].devs
    for u in units[:-1]:
        assert "eject" in frame(a).lower() and a.state == "sharing"
        u.ejected = True
    assert "Now eject card 6_2" in frame(a)
    units[-1].ejected = True
    frame(a, 2)
    assert a.state == "done" and not a.bad and len(VFS.mounts) >= 11, a.msg


if __name__ == "__main__":
    for short in (False, True):
        for t in (two_cards, leaving, named, one_in_dual, put_in_while_sharing, pulled_out, single):
            t(short)
            print("ok", t.__name__, "(shortened driver)" if short else "")
    names()
    print("ok names")
    plain_driver()
    print("ok plain_driver")
    twelve()
    print("ok twelve")
