#!/usr/bin/env python3
"""Talk to a VM serial console pty (used for the "VM disk damaged" repair in README.md).
Sends one line (if given) and prints whatever the console outputs during <wait-seconds>.
usage: con.py <pty> <wait-seconds> [text-to-send]   (text '' sends just Enter, omit to only read)
"""
import os, sys, time, select, termios, tty

pty, wait = sys.argv[1], float(sys.argv[2])
fd = os.open(pty, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
tty.setraw(fd)
if len(sys.argv) > 3:
    os.write(fd, (sys.argv[3] + "\r").encode())
end = time.time() + wait
buf = b""
while time.time() < end:
    r, _, _ = select.select([fd], [], [], 0.5)
    if r:
        try:
            buf += os.read(fd, 65536)
        except BlockingIOError:
            pass
sys.stdout.write(buf.decode(errors="replace"))
