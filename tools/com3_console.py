#!/usr/bin/env python3
"""
COM3 (J303) console — send commands to the TFT one at a time and see anything it
sends back. For working out the originate sequence on your firmware.

    sudo systemctl stop tft911-eas-web          # free the port first
    venv/bin/python tools/com3_console.py
    ...
    sudo systemctl start tft911-eas-web

Type a command and press Enter. {PIN} is replaced with the PIN from config.ini,
so it never has to appear on screen or in your shell history:

    *{PIN}40#     originate, no audio (step 1)
    *31#          event: DMO (step 2)
    *1#           location key 1 (step 3)
    *01#          duration 15 min (step 4)
    #             stop / cancel
    /raw *{PIN}40#  send it one character at a time (like keypad presses)
    /orig 40 31 1 01   originate in one write: *{PIN}40#*31#*1#*01#
    /quit

WARNING: a completed originate goes out J101 like any alert. Use DMO or RWT and
make sure nothing on J101 feeds a transmitter or stream.
"""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

try:
    import serial
except ImportError:
    sys.exit("pyserial not installed — run: venv/bin/pip install pyserial")

from TFT_Control import load_config  # noqa: E402


def show(data: bytes) -> str:
    text = "".join(chr(b) if 32 <= b < 127 else "." for b in data)
    return f"{data.hex(' ')}   |{text}|"


def reader(ser, stop):
    while not stop.is_set():
        try:
            data = ser.read(ser.in_waiting or 1)
            if data:                      # gather the rest of a reply into one line
                time.sleep(0.1)
                data += ser.read(ser.in_waiting)
        except Exception as e:
            if not stop.is_set():
                print(f"\n[read error: {e}]")
            return
        if data:
            print(f"\n  ← {time.strftime('%H:%M:%S')}  {show(data)}\n> ", end="", flush=True)


def main():
    cfg = load_config()
    port, baud, pin = cfg["com3_port"], cfg["com3_baud"], str(cfg["com3_pin"])
    print(f"Opening {port} @ {baud} baud (PIN from config.ini, shown as {{PIN}})")
    ser = serial.Serial(port, baud, bytesize=8, stopbits=1, timeout=0.2)
    stop = threading.Event()
    threading.Thread(target=reader, args=(ser, stop), daemon=True).start()
    print("Anything the TFT sends back appears as  ← time  hex  |text|.  /quit to exit.\n")
    try:
        while True:
            line = input("> ").strip()
            if not line:
                continue
            if line in ("/quit", "/q", "quit", "exit"):
                break
            if line.startswith("/orig"):
                # /orig 40 31 1 01  ->  *PIN40#*31#*1#*01#  (one write, can't drop a *)
                parts = line.split()[1:]
                if len(parts) != 4 or not all(x.isdigit() for x in parts):
                    print("  usage: /orig <40|41> <event#> <keys> <duration>   e.g. /orig 40 31 1 01")
                    continue
                mode, ev, keys, dur = parts
                line = f"*{{PIN}}{mode}#*{ev}#*{keys}#*{dur}#"
            elif line.startswith("/") and not line.startswith("/raw "):
                print("  ! unknown command — use /orig, /raw or /quit. Not sent.")
                continue
            elif line[0] not in "*#/":
                print("  ! every command starts with * (or is just #) — not sent. "
                      "For an originate use: /orig 40 31 1 01")
                continue
            raw = line.startswith("/raw ")
            cmd = (line[5:] if raw else line).replace("{PIN}", pin)
            shown = (line[5:] if raw else line)
            if raw:
                for ch in cmd:
                    ser.write(ch.encode())
                    ser.flush()
                    time.sleep(0.15)
            else:
                ser.write(cmd.encode())
                ser.flush()
            print(f"  → {time.strftime('%H:%M:%S')}  {shown}{'  (one char at a time)' if raw else ''}")
    except (EOFError, KeyboardInterrupt):
        print()
    finally:
        stop.set()
        ser.close()


if __name__ == "__main__":
    main()
