# fnirsi-reader

Reads voltage, current and power from a FNIRSI USB power meter over USB. It can take a single
reading, average over a time period, or log continuously as text or JSON Lines.

Tested on macOS with an FNB48P (USB id `2e3c:0049`, firmware 2.00). The FNB48, C1, FNB58 and
FNB48S use the same protocol and should work too.

## Usage

You need [uv](https://docs.astral.sh/uv/). The script declares its own dependency (`hidapi`), and
uv installs it on the first run.

```sh
./fnirsi_reader.py                    # one immediate reading
./fnirsi_reader.py -d 10              # average, min and max over 10 seconds
./fnirsi_reader.py -d 60 --json       # the same as JSON (or --format jsonl for one line)
./fnirsi_reader.py -c                 # continuous: one line per second until Ctrl-C
./fnirsi_reader.py -c -d 0.5 -f jsonl # continuous JSON Lines, averaged over 0.5 s windows
./fnirsi_reader.py -c -d 0 >> log.txt # continuous, one line per sample (100 per second)
./fnirsi_reader.py --list             # list connected meters
./fnirsi_reader.py --serial ABC123456789   # pick one meter when several are connected
```

### One reading, or an average over a period

```
$ ./fnirsi_reader.py
Voltage:   4.79220 V
Current:   0.03294 A
Power:     0.15786 W

$ ./fnirsi_reader.py -d 3
304 samples over 3.00 s
                avg       min       max
Voltage     4.79332   4.78032   4.79595 V
Current     0.03583   0.03238   0.05603 A
Power       0.17175   0.15525   0.26785 W
```

Ctrl-C during `-d` stops early and still reports what was collected. The JSON output marks such
a run with `"stopped_early": "interrupted"`. If the meter stops sending data or is unplugged
partway through, the partial result is printed too, along with the error, and the exit status
is 1.

### Continuous logging

`-c` writes one line per `-d` seconds (default 1) until Ctrl-C. Each line holds the average over
that window, and `-d 0` writes every sample. Lines are flushed as they are written, so
`tail -f` on a log file works.

```
$ ./fnirsi_reader.py -c
2026-12-12 03:22:14.882    4.79333 V    0.03534 A    0.16938 W
2026-12-12 03:22:15.879    4.79378 V    0.03423 A    0.16410 W

$ ./fnirsi_reader.py -c -d 0.5 -f jsonl
{"time": "2026-12-12T03:22:18.183+01:00", "samples": 48, "voltage_v": 4.794211, "current_a": 0.03463, "power_w": 0.166021}
{"time": "2026-12-12T03:22:18.687+01:00", "samples": 52, "voltage_v": 4.794671, "current_a": 0.03435, "power_w": 0.164695}
```

### Notes

- The meter streams 100 samples per second, so `-d N` averages about `100 × N` samples. Power
  is computed per sample as V × A. Average power is the mean of those values, not average
  V × average A.
- Timestamps are host time. Samples arrive in packets of 4, so each sample's time is estimated
  from its packet's arrival.
- Packets that fail the meter's CRC are dropped. `--no-crc` keeps them.
- On macOS, hidapi opens the meter exclusively, so only one program can read it at a time.

## Protocol

The protocol comes from
[baryluk/fnirsi-usb-power-data-logger](https://github.com/baryluk/fnirsi-usb-power-data-logger).
The meter is a plain USB HID device with 64-byte reports. This script uses `hidapi` rather than
pyusb because macOS will not let pyusb detach the HID driver.

- **Commands** (host → meter): `AA <cmd> 00×61 <crc>`. To start streaming, send `81`, `82`, `82`
  (FNB58/FNB48S/FNB48P) or `81`, `82`, `83` (FNB48/C1). After that, keep it streaming by sending
  `83`: once a second on FNB58/FNB48S/FNB48P, and after every packet on FNB48/C1. The FNB48P
  stops streaming about 0.5 s after the last keep-alive.
- **Data packets** (meter → host): `data[1] == 0x04`. Each holds 4 samples of 15 bytes each,
  10 ms apart, starting at offset 2:

  | Bytes  | Field       | Format    | Scale      |
  |--------|-------------|-----------|------------|
  | 0–3    | voltage     | uint32 LE | ÷ 100000 V |
  | 4–7    | current     | uint32 LE | ÷ 100000 A |
  | 8–9    | D+          | uint16 LE | ÷ 1000 V   |
  | 10–11  | D−          | uint16 LE | ÷ 1000 V   |
  | 13–14  | temperature | uint16 LE | ÷ 10 °C    |

- **CRC**: CRC-8, poly `0x39`, init `0x42`, no reflection. It is computed over bytes 1–62 and
  stored in byte 63. The same CRC gives the command checksums (`8E`, `96`, `9E`).

## License

MIT, see [LICENSE](LICENSE).
