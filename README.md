# USB Drive

A Tildagon badge app that shares the badge's SD card with a computer as a USB
drive, over the same USB-C port as the REPL. The computer can read and write
the card like any USB stick. With two cards in, it gets two drives.

Install it from the badge's app store, under Apps.

## Use

1. Plug the badge into the computer (the REPL port) with an SD card in.
2. Open **USB Drive**. It shows **Connected to computer** and the card appears on the
   computer.
3. When you're done, **eject the drive on the computer**, both of them if there are two. The app
   then restarts the SD hexpansion and gives the badge its cards back.

| Button | Does |
|---|---|
| F (cancel) | Stop sharing. If the computer hasn't ejected the drive yet it asks first: press F again to stop anyway |
| C (confirm) | Share the card again |

The LEDs show what is happening:

| LEDs | Means |
|---|---|
| Dim green | Connected, nothing moving |
| Blue light going round | The computer is reading |
| Orange light going round | The computer is writing: eject before unplugging |
| Amber | Not ejected: F again stops anyway |
| Green for 2 seconds | Returned to badge control |
| Red | No SD card, card busy, or an error |

The LED by the SD hexpansion's port flashes blue while the computer reads and
orange while it writes.

If the LEDs are turned off (Settings > Pattern: off), the app leaves them off
and draws the same colours as a ring round the edge of the screen.

The badge lets go of the card while it is shared (it is unmounted at
`/sdcard_...`), because two computers writing one FAT card at once corrupts it.
Close any app that is using the card (an MP3 playing from it, say) first.

With two cards in the [Dual SD Hexpansion](https://github.com/DanNixon/microsd-hexpansion), the
computer sees a drive for each, such as "SD card 6_1" and "SD card 6_2": port 6, cards 1 and 2. A card with a name (its volume label) is also asked for by that name. Any more cards are
drives too, up to 16, as long as the badge has them mounted: how many it can run at once is up to the SD
hexpansions' driver. Leave the cards in while they are shared.

The REPL keeps working while the card is shared: the badge shows up as a
serial port and a drive together.

## Notes

- Works with the SD hexpansion (card at `/sdcard_5` in port 5) and any SD hexpansion whose
  app keeps a `machine.SDCard` (any name that starts with `/sdcard`). Two cards at once, and the restart
  afterwards, need [this driver](https://github.com/Corteil/tildagon-sd-driver).
- Speed: the card is read and written 32 KB at a time (SD cards are much
  faster in big pieces); USB moves 4 KB per transfer.
- Only the SD card: the badge's own flash is LittleFS, which computers can't
  read. (CircuitPython can show its flash because it formats it as FAT.)
- Needs firmware with `machine.USBDevice` (MicroPython 1.23 or later).

## How it works

`msc.py` is a USB mass storage interface (bulk-only transport, the SCSI
commands computers use: INQUIRY, READ CAPACITY, READ(10), WRITE(10), MODE
SENSE, REQUEST SENSE, START STOP UNIT for eject, ...) on top of MicroPython's
runtime USB device. `usbcore.py` is micropython-lib's `usb.device.core`
(MIT, Angus Gratton), bundled because the firmware doesn't include it.

`cards.py` takes the cards from the SD hexpansion's app and gives them back.

## Tests

`python3 tests/test_msc.py` plays the computer's side against a RAM disk, and `tests/test_app.py` runs the app with
the real SD drivers on a fake hexpansion (it needs tildagon-sd-driver beside this repository). Also
`tests/test_ring.py` and `tests/test_wrap.py`.

## Licence

MIT, see LICENSE.
