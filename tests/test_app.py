"""The app with the real SD drivers, on the fake hexpansion from the drivers' own tests.
Needs https://github.com/Corteil/tildagon-sd-driver beside this repository, or its folder in
SD_DRIVER. The drivers are tried as they are written and as they are shortened for the
hexpansion's chip. Run: python3 tests/test_app.py"""
import asyncio
import os
import sys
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
from ud import app, usbcore  # noqa: E402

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
    assert sorted(VFS.mounts) == ["/sdcard_1", "/sdcard_2"], VFS.mounts
    s = frame(a, 2)
    assert a.state == "sharing" and "Eject both" in s and "4.0 GB + 16.0 GB" in s, s
    assert not VFS.mounts and not d.mounts                       # the badge let go of both
    u = a.msc.units
    assert [x.blocks for x in u] == [4 * GB, 16 * GB]
    assert [x.product for x in u] == ["SD card 1", "SD card 2"]
    for i in range(40):                                          # each to its own card
        u[i % 2].bdev.writeblocks(100 + i, bytes([i + 1]) * 512)
    for i in range(40):
        b = bytearray(512)
        u[i % 2].bdev.readblocks(100 + i, b)
        assert b == bytes([i + 1]) * 512
        assert (two if i % 2 else one).data[100 + i] == b and 100 + i not in (one if i % 2 else two).data
    u[1].bdev.writeblocks(5, b"z" * 512)                         # the last write is still going on
    u[0].ejected = True
    assert "Now eject card 2" in frame(a)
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
    assert sorted(VFS.mounts) == ["/sdcard_1", "/sdcard_2"] and d.opts[0] is True
    assert USB == ["drive", False, "normal", True]
    cuts = BUS.cuts
    look(d)
    assert BUS.cuts == cuts and len(VFS.mounts) == 2             # and the driver leaves it at that
    press(a, "CONFIRM")                                          # share again
    assert a.state == "sharing" and not VFS.mounts
    a.minimise()                                                 # leaving gives them back at once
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
    assert a.state == "done" and list(VFS.mounts) == ["/sdcard_1"] and BUS.cuts > cuts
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
    assert sorted(VFS.mounts) == ["/sdcard_1", "/sdcard_2"], VFS.mounts
    clean()


def pulled_out(short):
    a, d = setup("dual", HWCard(4 * GB), HWCard(8 * GB), short)
    frame(a, 2)
    BUS.slots[1] = None
    look(d)
    assert "Now eject card 2" in frame(a) and a.state == "sharing"
    BUS.slots[2] = None
    look(d)
    frame(a, 2)
    assert a.state == "done" and a.msg == "Card taken out" and not VFS.mounts and not a.bad, a.msg
    press(a, "CONFIRM")
    assert a.state == "nocard"


def single(short):
    for fast in (False, True):
        a, d = setup("single", HWCard(4 * GB), None, short, fast=fast)
        assert list(VFS.mounts) == ["/sdcard"]
        s = frame(a, 2)
        assert a.state == "sharing" and not VFS.mounts and a.msc.units[0].product == "SD card", s
        a.msc.units[0].bdev.writeblocks(9, b"k" * 512)
        a.msc.units[0].ejected = True
        frame(a, 2)
        assert a.state == "done" and not a.bad and list(VFS.mounts) == ["/sdcard"] == list(d.mounts.values())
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


if __name__ == "__main__":
    for short in (False, True):
        for t in (two_cards, one_in_dual, put_in_while_sharing, pulled_out, single):
            t(short)
            print("ok", t.__name__, "(shortened driver)" if short else "")
    plain_driver()
    print("ok plain_driver")
