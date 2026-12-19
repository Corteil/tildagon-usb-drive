"""USB mass storage (bulk-only transport, SCSI commands) over the runtime USB
device, so a computer sees a block device (the SD card) as a USB drive."""
import struct

try:
    from micropython import const
except ImportError:
    def const(x):
        return x

from .usbcore import Interface

BLOCK = 512
CHUNK = 64                       # blocks per SD card read/write: 32 KB (bigger is faster)
XFER = 4096                      # bytes per USB transfer: 4 KB works, 8 KB stalls the badge
_PACKET = const(64)              # full-speed bulk packet

_CBW_SIG = const(0x43425355)
_CSW_SIG = const(0x53425355)
_GOOD, _FAILED = 0, 1

_STAGE_SETUP = const(1)
_REQ_TYPE_CLASS = const(1)
_GET_MAX_LUN = const(0xFE)
_BOT_RESET = const(0xFF)

# sense: (key, asc, ascq)
OK = (0, 0, 0)
NO_MEDIUM = (0x02, 0x3A, 0)
BAD_COMMAND = (0x05, 0x20, 0)
BAD_FIELD = (0x05, 0x24, 0)
OUT_OF_RANGE = (0x05, 0x21, 0)
WRITE_PROTECTED = (0x07, 0x27, 0)
READ_ERROR = (0x03, 0x11, 0)
WRITE_ERROR = (0x03, 0x0C, 0)


class MSC(Interface):
    """One drive (LUN 0). `bdev` has readblocks(n, buf) and writeblocks(n, buf)
    with 512-byte blocks; `blocks` is how many there are."""

    def __init__(self, bdev, blocks, read_only=False, vendor="Tildagon", product="SD card"):
        super().__init__()
        self.bdev, self.blocks, self.read_only = bdev, blocks, read_only
        self.vendor, self.product = vendor, product
        self.ejected = False       # the computer said "eject"
        self.read_bytes = self.written_bytes = 0
        self.busy = 0              # counts transfers, for an activity light
        self.error = None          # last block device error, for the screen
        self.ep_in = self.ep_out = 0
        self._cbw = bytearray(_PACKET)
        self._csw = bytearray(13)
        self._buf = bytearray(CHUNK * BLOCK)
        self._sense = OK
        self._tag = 0
        self._left = 0             # bytes of the data stage not moved yet
        self._lba = self._count = 0
        self._off = self._end = 0   # the part of _buf being moved over USB

    # ---- descriptors --------------------------------------------------------

    def desc_cfg(self, desc, itf_num, ep_num, strs):
        desc.interface(itf_num, 2, 0x08, 0x06, 0x50)    # mass storage, SCSI, bulk-only
        self.ep_out = ep_num
        self.ep_in = ep_num | 0x80
        desc.endpoint(self.ep_out, "bulk", _PACKET, 0)
        desc.endpoint(self.ep_in, "bulk", _PACKET, 0)

    def num_eps(self):
        return 1

    def on_open(self):
        super().on_open()
        self._next_cbw()

    def on_reset(self):
        super().on_reset()
        self._left = self._count = 0

    def on_interface_control_xfer(self, stage, request):
        if (request[0] >> 5) & 3 != _REQ_TYPE_CLASS:
            return False
        if request[1] == _GET_MAX_LUN:
            return b"\x00" if stage == _STAGE_SETUP else True
        if request[1] == _BOT_RESET:
            if stage == _STAGE_SETUP:
                self._left = self._count = 0
            return True
        return False

    # ---- commands -----------------------------------------------------------

    def _next_cbw(self):
        try:
            self.submit_xfer(self.ep_out, self._cbw, self._got_cbw)
        except RuntimeError:
            pass                   # not open (unplugged): on_open starts again

    def _got_cbw(self, ep, result, n):
        cbw = self._cbw
        if n != 31 or struct.unpack_from("<I", cbw, 0)[0] != _CBW_SIG:
            self._next_cbw()       # not a command: wait for the next one
            return
        self._tag, self._left = struct.unpack_from("<II", cbw, 4)
        self._in = bool(cbw[12] & 0x80)
        self.busy += 1
        self.command(bytes(cbw[15:15 + (cbw[14] & 0x1F)]))

    def command(self, cb):
        op = cb[0] if cb else -1
        ready = not self.ejected
        if op == 0x00:                                  # TEST UNIT READY
            self._done(OK if ready else NO_MEDIUM)
        elif op == 0x03:                                # REQUEST SENSE
            key, asc, ascq = self._sense
            self._sense = OK
            self._send(bytes((0x70, 0, key, 0, 0, 0, 0, 10, 0, 0, 0, 0, asc, ascq, 0, 0, 0, 0)), cb[4])
        elif op == 0x12:                                # INQUIRY
            if cb[1] & 1:                               # vital product pages: none
                self._done(BAD_FIELD)
                return
            data = bytes((0, 0x80, 0x04, 0x02, 31, 0, 0, 0))
            data += ("%-8s%-16s%-4s" % (self.vendor[:8], self.product[:16], "1.0")).encode()
            self._send(data, cb[4])
        elif not ready:
            self._done(NO_MEDIUM)
        elif op == 0x25:                                # READ CAPACITY (10)
            self._send(struct.pack(">II", self.blocks - 1, BLOCK), 8)
        elif op == 0x23:                                # READ FORMAT CAPACITIES
            self._send(b"\x00\x00\x00\x08" + struct.pack(">I", self.blocks) + b"\x02\x00\x02\x00",
                       (cb[7] << 8) | cb[8])
        elif op == 0x1A:                                # MODE SENSE (6)
            self._send(bytes((3, 0, 0x80 if self.read_only else 0, 0)), cb[4])
        elif op == 0x5A:                                # MODE SENSE (10)
            self._send(bytes((0, 6, 0, 0x80 if self.read_only else 0, 0, 0, 0, 0)),
                       (cb[7] << 8) | cb[8])
        elif op == 0x1B:                                # START STOP UNIT
            if cb[4] & 3 == 2:                          # eject
                self.ejected = True
            self._done(OK)
        elif op in (0x1E, 0x2F, 0x35):                  # lock door, VERIFY, SYNC CACHE
            self._done(OK)
        elif op in (0x28, 0x2A):                        # READ (10), WRITE (10)
            lba = struct.unpack_from(">I", cb, 2)[0]
            count = (cb[7] << 8) | cb[8]
            if lba + count > self.blocks:
                self._done(OUT_OF_RANGE)
            elif op == 0x2A and self.read_only:
                self._done(WRITE_PROTECTED)
            elif count * BLOCK != self._left:
                self._done(BAD_FIELD)                   # sizes disagree
            elif count == 0:
                self._done(OK)
            else:
                self._lba, self._count = lba, count
                if op == 0x28:
                    self._read_more()
                else:
                    self._write_more()
        else:
            self._done(BAD_COMMAND)

    # ---- data stage ---------------------------------------------------------

    def _send(self, data, alloc):
        """Answer with data (cut to what the host asked for), then the status."""
        data = data[:min(alloc, self._left)]
        self._left -= len(data)
        if not data:
            self._status(OK)
            return
        self._xfer(self.ep_in, data, lambda ep, r, n: self._status(OK))

    def _read_more(self):
        n = min(self._count, CHUNK)
        try:
            self.bdev.readblocks(self._lba, memoryview(self._buf)[:n * BLOCK])
        except OSError as e:
            self.error = e
            self._done(READ_ERROR)
            return
        self._lba += n
        self._count -= n
        self._off, self._end = 0, n * BLOCK
        self.read_bytes += n * BLOCK
        self._send_piece()

    def _send_piece(self):
        k = min(XFER, self._end - self._off)
        self._xfer(self.ep_in, memoryview(self._buf)[self._off:self._off + k], self._piece_sent)

    def _piece_sent(self, ep, result, n):
        self._off += n
        self._left -= n
        if n and self._off < self._end:
            self._send_piece()
        elif self._count and n:
            self._read_more()
        else:
            self._status(OK)

    def _write_more(self):
        n = min(self._count, CHUNK)
        self._off, self._end = 0, n * BLOCK
        self._get_piece()

    def _get_piece(self):
        k = min(XFER, self._end - self._off)
        self._xfer(self.ep_out, memoryview(self._buf)[self._off:self._off + k], self._piece_got)

    def _piece_got(self, ep, result, got):
        self._off += got
        self._left -= got
        if got and self._off < self._end:
            self._get_piece()
            return
        n = self._off // BLOCK
        if n == 0:
            self._done(WRITE_ERROR)
            return
        try:
            self.bdev.writeblocks(self._lba, memoryview(self._buf)[:n * BLOCK])
        except OSError as e:
            self.error = e
            self._done(WRITE_ERROR)
            return
        self._lba += n
        self._count -= n
        self.written_bytes += n * BLOCK
        if self._count and got:
            self._write_more()
        else:
            self._status(OK)

    def _done(self, sense):
        """End a command with no (more) data: a failure skips the data stage
        (a short IN packet, or OUT data read and dropped)."""
        if sense is OK or not self._left:
            self._status(sense)
        elif self._in:
            self._xfer(self.ep_in, b"", lambda ep, r, n: self._status(sense))
        else:
            self._drop(sense)

    def _drop(self, sense):
        n = min(self._left, len(self._buf))

        def got(ep, r, k):
            self._left -= k
            if self._left > 0 and k:
                self._drop(sense)
            else:
                self._status(sense)
        self._xfer(self.ep_out, memoryview(self._buf)[:n], got)

    def _status(self, sense):
        if sense is not OK:
            self._sense = sense
        struct.pack_into("<IIIB", self._csw, 0, _CSW_SIG, self._tag, max(self._left, 0),
                         _GOOD if sense is OK else _FAILED)
        self._left = 0
        self._xfer(self.ep_in, self._csw, lambda ep, r, n: self._next_cbw())

    def _xfer(self, ep, data, done):
        try:
            self.submit_xfer(ep, data, done)
        except RuntimeError:
            pass                   # unplugged mid-command: on_open starts again
