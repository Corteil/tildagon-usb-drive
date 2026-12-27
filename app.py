"""USB Drive: share the badge's SD cards with a computer over the REPL USB port,
as USB drives it can read and write. The badge lets go of the cards meanwhile."""
import machine
import math
import time

import app
from events.input import BUTTON_TYPES, ButtonDownEvent
from system.eventbus import eventbus
from system.scheduler.events import RequestForegroundPushEvent

try:
    from system.patterndisplay.events import PatternDisable, PatternEnable
    from tildagonos import tildagonos
except ImportError:            # off the badge
    tildagonos = None

from . import cards, usbcore
from .msc import MAX_UNITS, MSC, Unit

TEXT = (1, 1, 1)
MUTED = (0.62, 0.62, 0.68)
OK = (0.2, 0.9, 0.4)
WARN = (1.0, 0.7, 0.1)
BAD = (1.0, 0.35, 0.35)
LATE_MS = 1000     # a C this soon after the cards are back was pressed while the badge was busy


def find_drivers():
    """What holds the mounted SD cards, see cards.py."""
    try:
        from system.scheduler import scheduler
        apps = list(scheduler.apps)
    except Exception:
        apps = []
    return cards.find(apps)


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


def eject_text(cards, units):
    """What is left to do on the computer."""
    if len(units) == 1:
        return "Eject on the computer"
    left = [c for c, u in zip(cards, units) if not (u.ejected or u.gone)]
    if len(left) == len(units):
        return "Eject both on the computer" if len(units) == 2 else "Eject all %d on the computer" % len(units)
    if len(left) > 1:
        return "%d of %d left to eject" % (len(left), len(units))
    c = left[0] if left else None
    if c and c.label:
        return "Now eject " + c.label + (" (%s)" % c.name if c.name else "")
    return "Now eject " + ("card " + c.name if c and c.name else "the SD card")


def sizes_text(units):
    if len(units) < 3:
        return " + ".join(size_text(u.blocks * 512) for u in units)
    return "%d cards, %s" % (len(units), size_text(sum(u.blocks for u in units) * 512))


def m_err(m):
    return m.error if m else None


class UsbDriveApp(app.App):
    def __init__(self):
        super().__init__()
        self.state = "start"       # start, nocard, sharing, returning, done, left
        self.back_at = None        # when the badge got its cards back
        self.msg = ""
        self.msc = None
        self.drivers = []          # whose cards are shared
        self.cards = []            # those cards, in the order of msc.units
        self.why = ""              # what to say once the cards are back
        self.seen = False          # "Restarting" has been on the screen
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
        self.ports = ()            # the SD hexpansions' ports, 1-6
        self.port_c = None         # what the port LED shows now
        self.on_screen = leds_off()  # LEDs turned off: show the ring on screen
        eventbus.on(ButtonDownEvent, self._down, self)
        eventbus.on(RequestForegroundPushEvent, self._opened, self)

    # ---- sharing ------------------------------------------------------------

    def _start(self):
        self.on_screen = leds_off()
        self.confirm = False
        self.bad = False
        self.port_c = None
        try:
            found = find_drivers()
        except Exception as e:
            self.state, self.msg = "nocard", "Card error (%s)" % e
            return
        if not found:
            self.state, self.msg = "nocard", "No SD card found"
            return
        self.drivers = []
        for d in found:                # the badge lets go: never both at once
            self.drivers.append(d)
            try:
                d.take()
            except OSError as e:
                self._give_back()
                self.state, self.msg = "nocard", "Card busy (%s)" % e
                return
        self.cards = [c for d in self.drivers for c in d.cards]
        self.ports = {c.port for c in self.cards if c.port and 1 <= c.port <= 6}
        self.cards.sort(key=lambda c: c.name)
        del self.cards[MAX_UNITS:]     # more than a badge can hold
        self.msc = MSC([Unit(c.dev, c.blocks, ("SD card " + c.name).strip()) for c in self.cards])
        self.last_read = self.last_written = 0         # the new drives count from 0
        self.active_at = None
        usbd = machine.USBDevice()
        try:
            usbcore.get().init(self.msc, builtin_driver=usbd.BUILTIN_CDC,
                               device_class=0xEF, device_subclass=2, device_protocol=1)
        except Exception as e:
            self._stop("")
            self._finish()
            self.msg, self.bad = "USB: %s" % e, True
            return
        self.state = "sharing"

    def _stop(self, why):
        """Take the drives from the computer. _finish() then gives the badge its cards, once
        the screen says so, as that takes a moment."""
        self.bad = False
        self.confirm = False
        t = time.ticks_ms()
        try:
            usb_normal()
        except Exception as e:
            why, self.bad = "USB: %s" % e, True
        self.usb_ms = time.ticks_diff(time.ticks_ms(), t)
        self.why = why
        self.seen = False
        self.state = "returning"

    def _finish(self):
        t = time.ticks_ms()
        wrong = self._give_back()
        self.msg = self.why
        if wrong:
            self.msg, self.bad = "Remount failed (%s)" % wrong, True
        self.msc = None                # its buffer is 32 KB
        self.cards = []
        self.ports = ()
        self.state = "done"
        self.done_ms = 0
        self.back_at = time.ticks_ms()
        print("USB Drive: USB back in %d ms, cards in %d ms" % (
            self.usb_ms, time.ticks_diff(time.ticks_ms(), t)))

    def _give_back(self):
        """Restart the SD hexpansions and mount the cards. Returns what went wrong, or None."""
        wrong = None
        for d in self.drivers:
            try:
                d.give_back()
            except Exception as e:
                wrong = e
        self.drivers = []
        return wrong

    # ---- input --------------------------------------------------------------

    def _opened(self, event):
        """Opened again from the launcher: share again."""
        if event.app is self and self.state == "left":
            self.state = "start"

    def _down(self, event):
        button = event.button
        if BUTTON_TYPES["CANCEL"] in button:
            if self.state == "sharing":
                if self.confirm or self.msc.ejected:
                    self._stop("Returned to\nbadge control")
                else:
                    self.confirm = True
            elif self.state != "returning":
                # Not "start": update() can still be called before the badge has put this away,
                # and would share the cards again with nobody looking.
                self.state = "left"
                self.minimise()
        elif BUTTON_TYPES["CONFIRM"] in button:
            if self.state == "sharing":
                self.confirm = False
            elif self.state != "returning" and (
                    self.back_at is None or time.ticks_diff(time.ticks_ms(), self.back_at) > LATE_MS):
                self._start()

    # ---- running ------------------------------------------------------------

    def update(self, delta):
        if self.state == "start":
            self._start()
        elif self.state == "returning":
            if self.seen:
                self._finish()
        elif self.state == "sharing":
            self._look_for_cards()
            if self.msc.ejected:
                out = all(u.gone for u in self.msc.units)
                self._stop("Card taken out" if out else "Ejected:\nreturned to\nbadge control")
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

    def _look_for_cards(self):
        """A card that was pulled out is no longer there for the computer either."""
        for d in self.drivers:
            for c in d.cards:
                if not d.here(c) and c in self.cards:
                    self.msc.units[self.cards.index(c)].gone = True

    def _show_ring(self):
        bad = self.bad or (self.state == "sharing" and m_err(self.msc) is not None)
        leds = ring(self.state, self.confirm, bad, self.blink, self.writing, self.step, self.done_ms)
        port_c = port_led(self.state, self.blink, self.writing, self.flash) if self.ports else None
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
        busy = self.cards[self.msc.units.index(self.msc.unit)].port if self.cards and self.msc else None
        for p in self.ports:
            tildagonos.leds[12 + p] = port_c if port_c and p == busy else (0, 0, 0)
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
            line(sizes_text(m.units), -10, MUTED)
            line("Read " + size_text(m.read_bytes), 13)
            line("Written " + size_text(m.written_bytes), 35)
            if m.error:
                line("Error: %s" % m.error, 54, BAD, 14)
            if self.confirm:
                line("Not ejected!", 62, WARN)
                line("F again: stop anyway", 84, WARN, 14)
            elif not m.error:
                line(eject_text(self.cards, m.units), 66, MUTED, 14)
                line("or F to stop", 84, MUTED, 14)
        elif self.state == "returning":
            line("Restarting the", -20, WARN)
            line("SD hexpansion...", 2, WARN)
            self.seen = True
        else:
            ctx.font_size = 18
            rows = wrap(self.msg, lambda t: ctx.text_width(t), 170)
            y = -20 - (len(rows) - 1) * 11
            for i, row in enumerate(rows):
                line(row, y + i * 22, BAD if self.state == "nocard" else OK, 18)
            line("C: share again" if self.state in ("done", "left") else "C: try again", 30, MUTED, 15)
            line("F: leave", 52, MUTED, 15)
        if self.on_screen and self.leds:
            draw_ring(ctx, self.leds)
        ctx.restore()

    def minimise(self):
        if self.state == "sharing":
            self._stop("Returned to\nbadge control")
        if self.state == "returning":      # not in front any more: update() won't be called
            self._finish()
        self._release_ring()
        super().minimise()


__app_export__ = UsbDriveApp
