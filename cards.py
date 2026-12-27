"""The SD cards: finding them, taking them from the badge, and giving them back.

A driver with `cards` and `mounts` (https://github.com/Corteil/tildagon-sd-driver, one card or
two) is asked to do its own unmounting, and is stopped and started again afterwards, so the
badge gets a card that has just had its power cut. Those drivers are shortened to fit their
chip: only names that tools/build.py there leaves alone can be used here. Other drivers keep one SDCard: it is
unmounted here."""
import sys
import time
import vfs

import machine

from . import label

SD_PREFIX = "/sdcard"


def points():
    return sorted(p for _fs, p in vfs.mount() if p == SD_PREFIX or p.startswith(SD_PREFIX + "_"))


def count(dev):
    """How many 512-byte blocks the card has."""
    try:
        n = dev.ioctl(4, 0)
        if n:
            return n
    except Exception:
        pass
    size = dev.info()
    return size[0] // 512


def wait(dev):
    """A read is only answered once the card has finished its last write: after this its
    power can go."""
    try:
        dev.readblocks(0, bytearray(512))
    except Exception:
        pass


def restart_port(config):
    """Cut a hexpansion's power for a moment. Its detect line, low while it is in, switches
    the power: drive it high. The hexpansion manager watches the same line and would start
    the hexpansion's app again, so its interrupts are off meanwhile. (From the dual driver,
    which only does this itself for a card on its own.)"""
    import system.hexpansion.app as manager
    pins = list(config.pin) + [config.ls_pin[4]]        # the cards' lines: would keep them alive
    for p in pins:
        p.init(p.IN)
    p = manager.HexpansionManagerApp.hexpansion_pins[config.port - 1]
    p.irq(handler=None)
    try:
        p.init(p.OUT, value=1)
        time.sleep_ms(200)
    finally:
        p.init(p.IN)
        time.sleep_ms(200)
        p.value()              # the expander now has "plugged in" as the last level
        p.irq(handler=manager.Hexpansion_inserted, trigger=p.IRQ_FALLING)
        p.irq(handler=manager.Hexpansion_removed, trigger=p.IRQ_RISING)
        cs1, cs2 = config.pin[0], config.ls_pin[4]
        cs1.init(cs1.IN, cs1.PULL_UP)
        cs2.init(cs2.OUT)
        cs2.value(1)


class Card:
    def __init__(self, dev, port, path):
        self.dev, self.port = dev, port
        # "/sdcard_3_1" is card 3_1, so that it has one name here, in File Explorer and on
        # the computer. "/sdcard" has no number.
        self.name = path[len(SD_PREFIX):].strip("_")
        self.blocks = count(dev)
        self.label = label.read(dev)     # what somebody named it, or ""


class Driver:
    """The hexpansion's app has `cards` {slot: block device} and `mounts` {slot: path}."""

    def __init__(self, app):
        self.app = app
        self.slots = sorted(n for n in app.mounts if n in app.cards)
        port = getattr(getattr(app, "config", None), "port", None)
        self.dual = len(getattr(app, "CARDS", (1, 2))) > 1
        self.cards = [Card(app.cards[n], port, app.mounts[n]) for n in self.slots]
        self.paths = [app.mounts[n] for n in self.slots]
        self.auto = self.seen = None

    def take(self):
        # With auto mount on, a card put in now would start the bus again and mount
        # everything, while the computer is writing to it.
        opts = getattr(self.app, "opts", None)
        if opts:
            self.auto, opts[0] = opts[0], False
        self.seen = list(getattr(self.app, "seen", ()))
        for n in list(self.app.mounts):
            self.app.umount(n)
        self._refresh()
        left = [p for p in self.paths if p in points()]
        if left:
            raise OSError("%s is in use" % left[0])

    def here(self, card):
        """Is the card still in?"""
        return self.app.cards.get(self.slots[self.cards.index(card)]) is card.dev

    def give_back(self):
        a = self.app
        back = [n for n, c in zip(self.slots, self.cards) if self.here(c)]
        for c in self.cards:
            if self.here(c):
                wait(c.dev)
        wrong = None
        try:
            spi = getattr(a, "mode", "") == "SPI"
            a.stop()
            if self.dual and spi:
                restart_port(a.config)
            for n in back:
                try:
                    a.mount(n)
                except Exception as e:
                    wrong = e
        finally:
            if self.auto is not None:
                a.opts[0] = self.auto
        if self.auto and self.seen and list(a.seen) != self.seen:
            a.seen = [None] * len(self.seen)     # cards changed meanwhile: it looks again itself
        self._refresh()
        if wrong:
            raise wrong

    def _refresh(self):
        if hasattr(self.app, "refresh"):
            self.app.refresh()


class Plain:
    """Any other app that holds one SDCard, mounted at `path`."""

    def __init__(self, app, dev, path):
        self.app, self.path = app, path
        self.cards = [Card(dev, getattr(getattr(app, "config", None), "port", None), path)]
        self.flags = {}

    def take(self):
        vfs.umount(self.path)
        self.flags = {k: getattr(self.app, k) for k in ("mounted", "automount") if hasattr(self.app, k)}
        for k in self.flags:
            setattr(self.app, k, False)              # so it does not mount the card again

    def here(self, card):
        return True

    def give_back(self):
        a, dev = self.app, self.cards[0].dev
        wait(dev)
        if "automount" in self.flags:
            a.automount = self.flags["automount"]
        if hasattr(a, "start_card") and hasattr(a, "mount"):     # Corteil/sdhexpansion
            if self.path in sys.path:
                sys.path.remove(self.path)
            a.mount()                                # starts the card afresh
        else:
            vfs.mount(dev, self.path)
            if "mounted" in self.flags:
                a.mounted = True


def find(apps):
    """What holds the mounted SD cards: a list of Driver and Plain."""
    found, free, rest = [], points(), []
    for a in apps:
        mounts, cards = getattr(a, "mounts", None), getattr(a, "cards", None)
        if isinstance(mounts, dict) and isinstance(cards, dict) and hasattr(a, "umount") and hasattr(a, "stop"):
            if any(n in cards for n in mounts):
                d = Driver(a)
                found.append(d)
                free = [p for p in free if p not in d.paths]
        else:
            rest.append(a)
    # Which card is where can only be told if one is left: a wrong guess would have the
    # computer and the badge writing to the same card.
    if len(free) == 1:
        for a in rest:
            for v in list(getattr(a, "__dict__", {}).values()):
                if isinstance(v, machine.SDCard):
                    return found + [Plain(a, v, free[0])]
    return found
