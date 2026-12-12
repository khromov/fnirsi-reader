#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["hidapi>=0.14"]
# ///
"""Read voltage, current and power from a FNIRSI USB power meter over USB HID.

Supports FNB48, C1, FNB58 and FNB48S/FNB48P. Protocol as reverse-engineered in
https://github.com/baryluk/fnirsi-usb-power-data-logger:

* Host sends 64-byte commands: 0xAA, command, 61 zero bytes, CRC-8.
  Start streaming with 0x81, 0x82, then 0x82 (FNB58/FNB48S) or 0x83 (FNB48/C1).
  Keep it streaming by sending 0x83: every second on FNB58/FNB48S, after every
  packet on FNB48/C1.
* Device answers with 64-byte packets. data[1] == 0x04 marks a data packet that
  holds 4 samples of 15 bytes each, starting at offset 2, 10 ms apart (100 sps):
    +0..3  voltage, uint32 LE, / 100000  -> V
    +4..7  current, uint32 LE, / 100000  -> A
    +8..9  D+,      uint16 LE, / 1000    -> V
    +10..11 D-,     uint16 LE, / 1000    -> V
    +13..14 temp,   uint16 LE, / 10      -> degC
  data[63] is a CRC-8 (poly 0x39, init 0x42) over data[1:63].
* The device does not send power: it is computed here as V * A per sample.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime

import hid

# (vendor id, product id) -> (model name, uses the FNB58/FNB48S protocol variant)
DEVICES = {
    (0x0483, 0x003A): ("FNB48", False),
    (0x0483, 0x003B): ("C1", False),
    (0x2E3C, 0x5558): ("FNB58", True),
    (0x2E3C, 0x0049): ("FNB48S/FNB48P", True),
}

PACKET_SIZE = 64
SAMPLES_PER_PACKET = 4
SAMPLE_INTERVAL = 0.01  # seconds; the meter streams 100 samples per second
STALL_TIMEOUT = 2.0  # seconds without a valid packet before giving up
DRAIN_LIMIT = 1.0  # seconds to spend draining the meter's queue on close


class MeterError(Exception):
    pass


def crc8(data: bytes, poly: int = 0x39, init: int = 0x42) -> int:
    crc = init
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def command(code: int) -> bytes:
    body = bytes([code]) + bytes(PACKET_SIZE - 3)
    return b"\xaa" + body + bytes([crc8(body)])


@dataclass
class Sample:
    voltage: float  # V
    current: float  # A
    time: float  # wall-clock time (time.time()) the sample was taken, estimated on the host

    @property
    def power(self) -> float:  # W
        return self.voltage * self.current


class Stat:
    """Running average, min and max, so long runs use constant memory."""

    def __init__(self) -> None:
        self.count, self.total, self.min, self.max = 0, 0.0, math.inf, -math.inf

    def add(self, value: float) -> None:
        self.count += 1
        self.total += value
        self.min = min(self.min, value)
        self.max = max(self.max, value)

    @property
    def avg(self) -> float:
        return self.total / self.count

    def summary(self) -> dict:
        # The meter resolves 0.00001 V / A, so 6 decimals keeps every digit that means anything.
        return {"avg": round(self.avg, 6), "min": round(self.min, 6), "max": round(self.max, 6)}


class Reading:
    """Voltage, current and power statistics over a set of samples."""

    def __init__(self) -> None:
        self.voltage, self.current, self.power = Stat(), Stat(), Stat()

    def add(self, sample: Sample) -> None:
        self.voltage.add(sample.voltage)
        self.current.add(sample.current)
        self.power.add(sample.power)

    @property
    def count(self) -> int:
        return self.voltage.count


def find_devices() -> list[dict]:
    return [d for d in hid.enumerate() if (d["vendor_id"], d["product_id"]) in DEVICES]


class Meter:
    def __init__(self, info: dict, check_crc: bool = True):
        self.model, self.new_protocol = DEVICES[(info["vendor_id"], info["product_id"])]
        self.serial = info.get("serial_number") or ""
        self.check_crc = check_crc
        self.bad_packets = 0
        self.keepalive_every = 1.0 if self.new_protocol else 0.003
        self.dev = hid.device()
        try:
            self.dev.open_path(info["path"])
        except OSError as e:
            # hidapi on macOS opens devices exclusively, so this is usually another program.
            raise MeterError("could not open the meter (is another program using it?)") from e

    def _send(self, code: int) -> None:
        # The leading 0x00 is the HID report id (the meter does not use report ids).
        if self.dev.write(b"\x00" + command(code)) < 0:
            raise MeterError("could not send a command to the meter (unplugged?)")

    def start(self) -> None:
        self._send(0x81)
        self._send(0x82)
        self._send(0x82 if self.new_protocol else 0x83)
        self.next_keepalive = time.monotonic() + self.keepalive_every

    def read_samples(self, until: float = math.inf) -> list[Sample]:
        """Return the 4 samples of the next valid data packet, or [] once `until` passes.

        `until` is a time.monotonic() value. Raises MeterError if no valid packet arrives
        for STALL_TIMEOUT seconds, so a stream of rejected packets cannot hang the caller.
        """
        give_up = time.monotonic() + STALL_TIMEOUT
        while True:
            now = time.monotonic()
            if now >= until:
                return []
            if now >= give_up:
                hint = (f" ({self.bad_packets} packets failed the CRC check; try --no-crc)"
                        if self.bad_packets else "")
                raise MeterError(f"no data from the meter for {STALL_TIMEOUT:g} s{hint}")
            timeout_ms = max(1, int((min(until, give_up) - now) * 1000))
            try:
                data = bytes(self.dev.read(PACKET_SIZE, timeout_ms))
            except OSError as e:
                raise MeterError("lost the connection to the meter (unplugged?)") from e
            received = time.time()
            if time.monotonic() >= self.next_keepalive:
                self._send(0x83)
                self.next_keepalive = time.monotonic() + self.keepalive_every
            if len(data) != PACKET_SIZE or data[1] != 0x04:
                continue
            if self.check_crc and crc8(data[1:-1]) != data[-1]:
                self.bad_packets += 1
                continue
            samples = []
            for i in range(SAMPLES_PER_PACKET):
                o = 2 + 15 * i
                voltage = int.from_bytes(data[o : o + 4], "little") / 100_000
                current = int.from_bytes(data[o + 4 : o + 8], "little") / 100_000
                taken = received - (SAMPLES_PER_PACKET - 1 - i) * SAMPLE_INTERVAL
                samples.append(Sample(voltage, current, taken))
            return samples

    def close(self) -> None:
        # Without keep-alives the meter stops streaming (~0.5 s on an FNB48P). Drain what it still
        # sends so its display does not freeze (seen on FNB48), but never for more than DRAIN_LIMIT.
        end = time.monotonic() + DRAIN_LIMIT
        try:
            while time.monotonic() < end and self.dev.read(PACKET_SIZE, 50):
                pass
        except OSError:
            pass
        finally:
            self.dev.close()


def run_once(meter: Meter, seconds: float, fmt: str) -> int:
    """One immediate reading (seconds == 0) or average/min/max over `seconds`."""
    reading = Reading()
    stopped = None  # why the run ended early, if it did
    started = time.monotonic()
    try:
        meter.start()
        started = time.monotonic()
        if seconds == 0:
            batches = [meter.read_samples()[-1:]]
        else:
            until = started + seconds
            batches = iter(lambda: meter.read_samples(until), [])
        for batch in batches:
            for sample in batch:
                reading.add(sample)
    except KeyboardInterrupt:
        stopped = "interrupted"
    except MeterError as e:
        stopped = str(e)
    finally:
        elapsed = time.monotonic() - started
        meter.close()

    if not reading.count:
        print(f"Error: {stopped or 'no samples received'}", file=sys.stderr)
        return 130 if stopped == "interrupted" else 1

    result = {
        "model": meter.model,
        "serial": meter.serial,
        "samples": reading.count,
        "duration_s": round(elapsed, 2),
        "voltage_v": reading.voltage.summary(),
        "current_a": reading.current.summary(),
        "power_w": reading.power.summary(),
        "bad_packets": meter.bad_packets,
        "stopped_early": stopped,
    }

    if fmt == "json":
        print(json.dumps(result, indent=2))
    elif fmt == "jsonl":
        print(json.dumps(result))
    else:
        rows = [("Voltage", "V", result["voltage_v"]), ("Current", "A", result["current_a"]),
                ("Power", "W", result["power_w"])]
        if reading.count == 1:
            for name, unit, s in rows:
                print(f"{name + ':':<9}{s['avg']:9.5f} {unit}")
        else:
            note = f" (stopped early: {stopped})" if stopped else ""
            print(f"{result['samples']} samples over {result['duration_s']:.2f} s{note}")
            print(f"{'':<9}{'avg':>10}{'min':>10}{'max':>10}")
            for name, unit, s in rows:
                print(f"{name:<9}{s['avg']:10.5f}{s['min']:10.5f}{s['max']:10.5f} {unit}")
        if meter.bad_packets:
            print(f"({meter.bad_packets} packets dropped for bad CRC)", file=sys.stderr)
    # A Ctrl-C during a timed run is the documented way to stop early; a meter error is not.
    return 1 if stopped and stopped != "interrupted" else 0


def write_line(when: float, reading: Reading, fmt: str) -> None:
    stamp = datetime.fromtimestamp(when).astimezone()
    v, a, w = reading.voltage.avg, reading.current.avg, reading.power.avg
    if fmt == "text":
        clock = stamp.strftime("%Y-%m-%d %H:%M:%S.") + f"{stamp.microsecond // 1000:03d}"
        print(f"{clock}  {v:9.5f} V  {a:9.5f} A  {w:9.5f} W", flush=True)
    else:
        print(json.dumps({
            "time": stamp.isoformat(timespec="milliseconds"),
            "samples": reading.count,
            "voltage_v": round(v, 6),
            "current_a": round(a, 6),
            "power_w": round(w, 6),
        }), flush=True)


def run_continuous(meter: Meter, interval: float, fmt: str) -> int:
    """Write one line per `interval` seconds (the average over it), or one per sample if 0."""
    try:
        meter.start()
        if interval == 0:
            while True:
                for sample in meter.read_samples():
                    reading = Reading()
                    reading.add(sample)
                    write_line(sample.time, reading, fmt)
        window_end = time.monotonic() + interval
        reading = Reading()
        while True:
            for sample in meter.read_samples(window_end):
                reading.add(sample)
            if time.monotonic() >= window_end:
                if reading.count:  # windows shorter than a packet (40 ms) can be empty
                    write_line(time.time(), reading, fmt)
                reading = Reading()
                while window_end <= time.monotonic():
                    window_end += interval
    except KeyboardInterrupt:
        return 0
    except MeterError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        meter.close()


def interrupt_once() -> None:
    """Make Ctrl-C raise KeyboardInterrupt once and ignore repeats.

    Under `uv run` a terminal Ctrl-C reaches the script twice (from the terminal and forwarded
    by uv); without this the second one would kill the partial report and the meter cleanup.
    """
    def handler(signum, frame):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, handler)


def duration(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"must be a number of seconds >= 0, got {text!r}")
    return value


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read voltage, current and power from a FNIRSI USB power meter."
    )
    parser.add_argument(
        "-d", "--duration", type=duration,
        help="average over this many seconds (default: one immediate reading). With -c: the "
             "length of each line's averaging window (default 1; 0 = a line for every sample)",
    )
    parser.add_argument(
        "-c", "--continuous", action="store_true",
        help="keep reading until Ctrl-C, writing one line per -d seconds",
    )
    parser.add_argument(
        "-f", "--format", choices=["text", "json", "jsonl"], default="text",
        help="output format (default: text). With -c, json and jsonl both write JSON Lines",
    )
    parser.add_argument("--json", dest="format", action="store_const", const="json",
                        help="same as --format json")
    parser.add_argument("--no-crc", action="store_true", help="do not drop packets with a bad CRC")
    parser.add_argument("--serial", help="use the meter with this serial number")
    parser.add_argument("--list", action="store_true", help="list connected meters and exit")
    args = parser.parse_args()

    devices = find_devices()
    if args.list:
        for d in devices:
            model = DEVICES[(d["vendor_id"], d["product_id"])][0]
            print(f"{model}  {d['vendor_id']:04x}:{d['product_id']:04x}  serial {d['serial_number']}")
        return 0
    if args.serial:
        devices = [d for d in devices if d.get("serial_number") == args.serial]
    if not devices:
        print("No FNIRSI meter found.", file=sys.stderr)
        return 1
    if len(devices) > 1:
        print("Several meters match; pick one with --serial:", file=sys.stderr)
        for d in devices:
            print(f"  {DEVICES[(d['vendor_id'], d['product_id'])][0]}  serial {d['serial_number']}",
                  file=sys.stderr)
        return 2

    try:
        meter = Meter(devices[0], check_crc=not args.no_crc)
    except MeterError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    interrupt_once()
    if args.continuous:
        interval = 1.0 if args.duration is None else args.duration
        return run_continuous(meter, interval, "text" if args.format == "text" else "jsonl")
    return run_once(meter, args.duration or 0, args.format)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:
        # Output piped into something that quit early, such as `head`.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
