"""PC test of the USB drive protocol: plays the computer's side against MSC,
with a RAM block device for the SD card. Run: python3 tests/test_msc.py"""
import os
import struct
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.modules["machine"] = types.SimpleNamespace(USBDevice=object)
sys.modules["micropython"] = types.SimpleNamespace(const=lambda x: x)
pkg = types.ModuleType("ud")
pkg.__path__ = [ROOT]
sys.modules["ud"] = pkg
from ud import msc  # noqa: E402

BLOCKS = 100


class Ram:
    def __init__(self):
        self.data = bytearray(BLOCKS * 512)
        self.fail = False

    def readblocks(self, n, buf):
        if self.fail:
            raise OSError(5)
        buf[:] = self.data[n * 512:n * 512 + len(buf)]

    def writeblocks(self, n, buf):
        if self.fail:
            raise OSError(5)
        self.data[n * 512:n * 512 + len(buf)] = buf


class Host:
    """The computer: sends commands (CBWs), moves data, reads the status (CSW)."""

    def __init__(self, read_only=False, units=1):
        self.rams = [Ram() for _ in range(units)]
        self.ram = self.rams[0]
        self.lun = 0
        self.m = msc.MSC([msc.Unit(r, BLOCKS + i, "SD card %d" % (i + 1)) for i, r in enumerate(self.rams)], read_only)
        self.m.desc_cfg(types.SimpleNamespace(interface=lambda *a: None,
                                              endpoint=lambda *a: None), 0, 3, [])
        self.pending = {}
        self.m.submit_xfer = lambda ep, data, cb: self.pending.__setitem__(ep, (data, cb))
        self.tag = 0
        self.m.on_open()

    def out(self, data):
        buf, cb = self.pending.pop(self.m.ep_out)
        n = min(len(buf), len(data))
        buf[:n] = data[:n]
        cb(self.m.ep_out, 0, n)
        return n

    def take_in(self):
        data, cb = self.pending.pop(self.m.ep_in)
        data = bytes(data)
        cb(self.m.ep_in, 0, len(data))
        return data

    def cmd(self, cb, dlen=0, din=True, data=b""):
        self.tag += 1
        cbw = struct.pack("<IIIBBB", 0x43425355, self.tag, dlen, 0x80 if din else 0, self.lun, len(cb))
        cbw += bytes(cb) + bytes(16 - len(cb))
        assert len(cbw) == 31
        self.out(cbw)
        got = b""
        sent = 0
        while True:
            if self.m.ep_out in self.pending and not din:
                sent += self.out(data[sent:] or bytes(64))
                continue
            chunk = self.take_in()
            if len(chunk) == 13 and chunk[:4] == b"USBS":
                sig, tag, residue, status = struct.unpack("<IIIB", chunk)
                assert tag == self.tag
                assert self.m.ep_out in self.pending          # ready for the next command
                return got, status, residue
            got += chunk

    def sense(self):
        data, status, _ = self.cmd([0x03, 0, 0, 0, 18, 0], 18)
        return data[2], data[12]


def rw10(op, lba, count):
    return [op, 0] + list(struct.pack(">I", lba)) + [0, count >> 8, count & 0xFF, 0]


def test_identify():
    h = Host()
    data, status, _ = h.cmd([0x12, 0, 0, 0, 36, 0], 36)
    assert status == 0 and len(data) == 36 and data[1] == 0x80        # removable
    assert data[8:16] == b"Tildagon" and data[16:23] == b"SD card"
    data, status, _ = h.cmd([0x25] + [0] * 9, 8)
    assert struct.unpack(">II", data) == (BLOCKS - 1, 512)
    assert h.cmd([0x00] * 6)[1] == 0                                  # ready
    data, status, _ = h.cmd([0x1A, 0, 0x3F, 0, 4, 0], 4)
    assert data == b"\x03\x00\x00\x00"                                # writable
    data, status, _ = h.cmd([0x23, 0, 0, 0, 0, 0, 0, 0, 12, 0], 12)
    assert status == 0 and struct.unpack(">I", data[4:8])[0] == BLOCKS
    assert h.m.on_interface_control_xfer(1, bytes((0xA1, 0xFE, 0, 0, 0, 0, 1, 0))) == b"\x00"


def test_write_read_back():
    h = Host()
    payload = bytes((i * 7 + i // 512) & 0xFF for i in range(20 * 512))  # > one chunk
    _, status, residue = h.cmd(rw10(0x2A, 5, 20), 20 * 512, False, payload)
    assert status == 0 and residue == 0
    assert h.ram.data[5 * 512:25 * 512] == payload
    data, status, residue = h.cmd(rw10(0x28, 5, 20), 20 * 512)
    assert status == 0 and residue == 0 and data == payload
    assert h.m.read_bytes == h.m.written_bytes == 20 * 512


def test_big_transfers():
    """SD card moves 32 KB at a time; USB never more than 4 KB a transfer."""
    h = Host()
    sizes = []
    real = h.m.submit_xfer
    h.m.submit_xfer = lambda ep, data, cb: (sizes.append(len(data)), real(ep, data, cb))
    calls = []
    rb, wb = h.ram.readblocks, h.ram.writeblocks
    h.ram.readblocks = lambda n, buf: (calls.append(("r", len(buf))), rb(n, buf))
    h.ram.writeblocks = lambda n, buf: (calls.append(("w", len(buf))), wb(n, buf))
    payload = bytes(range(256)) * (90 * 2)                        # 90 blocks
    _, status, residue = h.cmd(rw10(0x2A, 3, 90), 90 * 512, False, payload)
    assert status == 0 and residue == 0
    data, status, residue = h.cmd(rw10(0x28, 3, 90), 90 * 512)
    assert status == 0 and residue == 0 and data == payload
    assert calls == [("w", 32768), ("w", 13312), ("r", 32768), ("r", 13312)], calls
    assert max(sizes) == 4096


def test_errors():
    h = Host()
    data, status, residue = h.cmd(rw10(0x28, BLOCKS - 1, 2), 1024)   # past the end
    assert status == 1 and residue == 1024 and data == b""
    assert h.sense() == (0x05, 0x21)
    data, status, residue = h.cmd([0x4A] + [0] * 9, 8)             # unknown, wants data
    assert status == 1 and residue == 8
    assert h.sense() == (0x05, 0x20)
    h.ram.fail = True
    _, status, _ = h.cmd(rw10(0x28, 0, 1), 512)
    assert status == 1 and h.sense() == (0x03, 0x11) and h.m.error
    h.ram.fail = False
    h.out(b"junk")                                                   # not a command
    assert h.cmd([0x00] * 6)[1] == 0                                 # still answers


def test_read_only():
    h = Host(read_only=True)
    data, _, _ = h.cmd([0x1A, 0, 0x3F, 0, 4, 0], 4)
    assert data[2] == 0x80
    _, status, residue = h.cmd(rw10(0x2A, 0, 2), 1024, False, bytes(1024) + b"x")
    assert status == 1 and residue == 0                              # data taken, dropped
    assert h.sense() == (0x07, 0x27) and h.ram.data[:1024] == bytes(1024)


def test_eject():
    h = Host()
    assert h.cmd([0x1B, 0, 0, 0, 0x02, 0])[1] == 0                   # eject
    assert h.m.ejected
    assert h.cmd([0x00] * 6)[1] == 1 and h.sense() == (0x02, 0x3A)  # no medium now
    assert h.cmd([0x12, 0, 0, 0, 36, 0], 36)[1] == 0                 # INQUIRY still works


def test_two_cards():
    h = Host(units=2)
    assert h.m.on_interface_control_xfer(1, bytes((0xA1, 0xFE, 0, 0, 0, 0, 1, 0))) == b"\x01"
    one, two = b"1" * 1024, b"2" * 1024
    for h.lun, data in ((0, one), (1, two)):
        assert h.cmd(rw10(0x2A, 7, 2), 1024, False, data)[1] == 0
    assert h.rams[0].data[7 * 512:9 * 512] == one and h.rams[1].data[7 * 512:9 * 512] == two
    for h.lun, data in ((0, one), (1, two)):
        assert h.cmd(rw10(0x28, 7, 2), 1024)[0] == data
        assert struct.unpack(">II", h.cmd([0x25] + [0] * 9, 8)[0])[0] == BLOCKS + h.lun - 1
        assert h.cmd([0x12, 0, 0, 0, 36, 0], 36)[0][16:25] == b"SD card %d" % (h.lun + 1)
    h.lun = 0
    assert h.cmd([0x1B, 0, 0, 0, 0x02, 0])[1] == 0                   # eject one: the other stays
    assert not h.m.ejected
    assert h.cmd([0x00] * 6)[1] == 1
    h.lun = 1
    assert h.cmd([0x00] * 6)[1] == 0 and h.sense() == (0, 0)         # each has its own error
    assert h.cmd(rw10(0x28, 7, 2), 1024)[0] == two
    h.lun = 0
    assert h.sense() == (0x02, 0x3A)
    h.lun = 1
    h.rams[1].readblocks = None                                      # pulled out: not an OSError
    assert h.cmd(rw10(0x28, 0, 1), 512)[1] == 1 and h.m.error
    h.m.units[1].gone = True
    assert h.m.ejected and not h.m.error


def test_no_such_drive():
    h = Host(units=2)
    h.lun = 2
    data, status, _ = h.cmd([0x12, 0, 0, 0, 36, 0], 36)
    assert status == 0 and data[0] == 0x7F and len(data) == 36
    assert h.cmd([0x00] * 6)[1] == 1 and h.sense() == (0x05, 0x25)
    assert h.cmd(rw10(0x2A, 0, 1), 512, False, b"x" * 512)[1] == 1
    assert not any(any(r.data) for r in h.rams)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
