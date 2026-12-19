"""USB Drive: share the badge's SD card with a computer over the REPL USB port,
as a USB drive it can read and write. The badge lets go of the card meanwhile."""
import machine
import math
import time
import vfs

import app
from events.input import BUTTON_TYPES, ButtonDownEvent
from system.eventbus import eventbus

try:
    from system.patterndisplay.events import PatternDisable, PatternEnable
    from tildagonos import tildagonos
except ImportError:            # off the badge
    tildagonos = None

from . import usbcore
from .msc import MSC

SD_PREFIX = "/sdcard"

TEXT = (1, 1, 1)
MUTED = (0.62, 0.62, 0.68)
OK = (0.2, 0.9, 0.4)
WARN = (1.0, 0.7, 0.1)
BAD = (1.0, 0.35, 0.35)


def find_card():
    """(SDCard, mount point, owner app) for a mounted SD card, or None.
    The SD hexpansion's app keeps its card in `.sd`; any app holding an SDCard
    is looked at, so other SD hexpansions work too."""
    points = sorted(p for _fs, p in vfs.mount()
                    if p == SD_PREFIX or p.startswith(SD_PREFIX + "_"))
    if not points:
        return None
    try:
        from system.scheduler import scheduler
        apps = scheduler.apps
    except Exception:
        apps = []
    for a in apps:
        for v in getattr(a, "__dict__", {}).values():
            if isinstance(v, machine.SDCard):
                return v, points[0], a
    return None


def usb_normal():
    """Back to the badge's usual USB: only the REPL serial port."""
    usbd = machine.USBDevice()
    usbd.active(False)
    try:
        usbd.builtin_driver = usbd.BUILTIN_DEFAULT
        usbd.config(usbd.BUILTIN_DEFAULT.desc_dev, usbd.BUILTIN_DEFAULT.desc_cfg, None)
    finally:
        usbd.active(True)          # whatever happened, never leave USB off


def wrap(text, width_of, max_width):
    """Split text into lines no wider than max_width (a long word keeps its own line)."""
    rows = []
    for part in text.split("\n"):              # a newline always starts a line
        start = len(rows)
        for word in part.split():
            if len(rows) > start and width_of(rows[-1] + " " + word) <= max_width:
                rows[-1] += " " + word
            else:
                rows.append(word)
    return rows or [""]


DIM_GREEN = (0, 40, 0)
GREEN = (0, 200, 0)
BLUE = (0, 80, 255)
ORANGE = (255, 90, 0)
AMBER = (200, 120, 0)
RED = (200, 0, 0)
DONE_MS = 2000
ACTIVE_MS = 500                # lights stay on this long after a command                 # green after sharing ends, then the usual pattern


def ring(state, confirm=False, bad=False, activity=0, writing=False, step=0, done_ms=0):
    """The 12 ring colours for the app's state, or None to give the LEDs back
    to the badge's own pattern."""
    if state == "nocard" or bad:
        return [RED] * 12
    if state == "done":
        return [GREEN] * 12 if done_ms < DONE_MS else None
    if state != "sharing":
        return None
    if confirm:
        return [AMBER] * 12
    leds = [DIM_GREEN] * 12
    if activity:               # a light going round, like a disk light
        head = ORANGE if writing else BLUE
        for k in range(3):
            leds[(step - k) % 12] = tuple(c >> k for c in head)
    return leds


def leds_off():
    """Has the owner turned the LEDs off (Settings > Pattern: off)?"""
    try:
        import settings
        pattern = settings.get("pattern", ("rainbow", None))
        name = pattern[0] if isinstance(pattern, (list, tuple)) else pattern
        return name == "off" or settings.get("pattern_generator_enabled", True) is False
    except Exception:
        return False


def draw_ring(ctx, leds):
    """The ring colours as 12 arcs round the screen edge, where the LEDs are."""
    ctx.line_width = 8
    step = math.pi / 6
    for i, c in enumerate(leds):
        if c == (0, 0, 0):
            continue
        a = -math.pi / 2 + i * step + step / 2      # LED 1 just right of the top
        rgb = [v / 255 for v in c]
        top = max(rgb)
        if top < 0.3:                               # dim green: still visible
            rgb = [v * 0.3 / top for v in rgb]
        ctx.rgb(*rgb).begin_path()
        ctx.arc(0, 0, 114, a - step / 2 + 0.04, a + step / 2 - 0.04, False).stroke()


def port_led(state, activity=0, writing=False, step=0):
    """The SD hexpansion's port LED: flashes blue (read) or orange (write)
    while the computer uses the card, off while idle, None = the badge's own."""
    if state != "sharing":
        return None
    if activity and step % 2 == 0:
        return ORANGE if writing else BLUE
    return (0, 0, 0)


def size_text(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024


def m_err(m):
    return m.error if m else None


class UsbDriveApp(app.App):
    def __init__(self):
        super().__init__()
        self.state = "start"       # start, nocard, sharing, done
        self.msg = ""
        self.msc = None
        self.card = None           # (sd, mount point, owner app)
        self.owner_flags = None
        self.confirm = False       # F pressed once without an eject
        self.blink = 0
        self.bad = False           # the last stop went wrong
        self.writing = False
        self.last_written = 0
        self.last_read = 0
        self.step = 0              # spinning light position
        self.flash = 0             # port LED on/off phase
        self.active_at = None      # when the computer last sent a command
        self.done_ms = 0
        self.leds = None           # what the ring shows now
        self.ring_held = False     # have we paused the badge's LED pattern?
        self.port = None
        self.port_c = None         # what the port LED shows now
        self.on_screen = leds_off()  # LEDs turned off: show the ring on screen
        eventbus.on(ButtonDownEvent, self._down, self)

    # ---- sharing ------------------------------------------------------------

    def _start(self):
        self.on_screen = leds_off()
        self.confirm = False
        self.bad = False
        card = find_card()
        if card is None:
            self.state, self.msg = "nocard", "No SD card found"
            return
        sd, point, owner = card
        try:
            blocks = sd.ioctl(4, 0)
        except Exception:
            blocks = sd.info()[0] // 512
        try:
            vfs.umount(point)      # the badge lets go: never both at once
        except OSError as e:
            self.state, self.msg = "nocard", "Card busy (%s)" % e
            return
        self.owner_flags = {k: getattr(owner, k) for k in ("mounted", "automount")
                            if hasattr(owner, k)}
        for k in self.owner_flags:
            setattr(owner, k, False)          # so it does not remount the card
        self.card = card
        config = getattr(owner, "config", None)
        self.port = getattr(config, "port", None)       # the SD hexpansion's port, 1-6
        self.msc = MSC(sd, blocks)
        self.last_read = self.last_written = 0         # the new drive counts from 0
        usbd = machine.USBDevice()
        usbcore.get().init(self.msc, builtin_driver=usbd.BUILTIN_CDC,
                           device_class=0xEF, device_subclass=2, device_protocol=1)
        self.state = "sharing"

    def _stop(self, why):
        self.bad = False
        try:
            usb_normal()
        except Exception as e:
            why, self.bad = "USB: %s" % e, True
        sd, point, owner = self.card
        try:
            vfs.mount(sd, point)
            self.msg = why
        except OSError as e:
            self.msg, self.bad = "Remount failed (%s)" % e, True
        for k, v in (self.owner_flags or {}).items():
            setattr(owner, k, v)
        if hasattr(owner, "mounted"):
            owner.mounted = point in [p for _fs, p in vfs.mount()]
        self.card = None
        self.state = "done"
        self.done_ms = 0

    # ---- input --------------------------------------------------------------

    def _down(self, event):
        button = event.button
        if BUTTON_TYPES["CANCEL"] in button:
            if self.state == "sharing":
                if self.confirm or self.msc.ejected:
                    self._stop("Returned to\nbadge control")
                else:
                    self.confirm = True
            else:
                self.state = "start"
                self.minimise()
        elif BUTTON_TYPES["CONFIRM"] in button:
            if self.state == "sharing":
                self.confirm = False
            else:
                self._start()

    # ---- running ------------------------------------------------------------

    def update(self, delta):
        if self.state == "start":
            self._start()
        elif self.state == "sharing" and self.msc.ejected:
            self._stop("Ejected:\nreturned to\nbadge control")
        # Timed by the clock: during a copy the card and USB work leave this
        # only a turn every few hundred ms, so counting down by delta lost it.
        now = time.ticks_ms()
        m = self.msc
        # Only data moving counts: computers also ask "still there?" every
        # couple of seconds while idle, which must not light anything.
        if m and m.written_bytes != self.last_written:
            self.last_written = m.written_bytes
            self.active_at, self.writing = now, True
        elif m and m.read_bytes != self.last_read:
            self.last_read = m.read_bytes
            self.active_at, self.writing = now, False
        busy = self.active_at is not None and time.ticks_diff(now, self.active_at) < ACTIVE_MS
        self.blink = 1 if busy else 0
        self.step = (now // 70) % 12
        self.flash = (now // 150) % 2
        self.done_ms += delta
        self._show_ring()
        return True

    def _show_ring(self):
        bad = self.bad or (self.state == "sharing" and m_err(self.msc) is not None)
        leds = ring(self.state, self.confirm, bad, self.blink, self.writing, self.step, self.done_ms)
        port_c = port_led(self.state, self.blink, self.writing, self.flash) if self.port else None
        if leds == self.leds and port_c == self.port_c:
            return
        self.leds, self.port_c = leds, port_c
        if tildagonos is None:
            return
        hw_ring = None if self.on_screen else leds  # LEDs off: ring drawn on screen
        if hw_ring is None and port_c is None:
            self._release_ring()
            return
        if not self.ring_held:
            eventbus.emit(PatternDisable())          # pauses the pattern and the port LEDs
            self.ring_held = True
        for i in range(12):
            tildagonos.leds[i + 1] = hw_ring[i] if hw_ring else (0, 0, 0)
        if self.port and 1 <= self.port <= 6:
            tildagonos.leds[12 + self.port] = port_c or (0, 0, 0)
        tildagonos.leds.write()

    def _release_ring(self):
        self.port_c = None
        if self.ring_held and tildagonos is not None:
            for i in range(1, 13):
                tildagonos.leds[i] = (0, 0, 0)
            tildagonos.leds.write()
            eventbus.emit(PatternEnable())
        self.ring_held = False

    def draw(self, ctx):
        ctx.save()
        ctx.rgb(0, 0, 0).rectangle(-120, -120, 240, 240).fill()
        ctx.text_align = ctx.CENTER
        ctx.text_baseline = ctx.MIDDLE

        def line(text, y, colour=TEXT, size=18):
            ctx.font_size = size
            ctx.rgb(*colour).move_to(0, y).text(text)

        line("USB Drive", -80, MUTED, 20)
        if self.state == "sharing":
            m = self.msc
            line("Connected to", -56, OK if self.blink else TEXT, 22)
            line("computer", -34, OK if self.blink else TEXT, 22)
            line(size_text(m.blocks * 512), -10, MUTED)
            line("Read " + size_text(m.read_bytes), 13)
            line("Written " + size_text(m.written_bytes), 35)
            if m.error:
                line("Error: %s" % m.error, 54, BAD, 14)
            if self.confirm:
                line("Not ejected!", 62, WARN)
                line("F again: stop anyway", 84, WARN, 14)
            else:
                line("Eject on the computer", 66, MUTED, 14)
                line("or F to stop", 84, MUTED, 14)
        else:
            ctx.font_size = 18
            rows = wrap(self.msg, lambda t: ctx.text_width(t), 170)
            y = -20 - (len(rows) - 1) * 11
            for i, row in enumerate(rows):
                line(row, y + i * 22, BAD if self.state == "nocard" else OK, 18)
            line("C: share the card", 30, MUTED, 15)
            line("F: leave", 52, MUTED, 15)
        if self.on_screen and self.leds:
            draw_ring(ctx, self.leds)
        ctx.restore()

    def minimise(self):
        if self.state == "sharing":
            self._stop("Returned to\nbadge control")
        self._release_ring()
        super().minimise()


__app_export__ = UsbDriveApp
