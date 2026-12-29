"""A strict ELM327 on a pseudo-terminal.

Unlike FakeConnection it sits below ObdConnection and python-obd, and behaves
like the real chip where that has bitten us: it only understands ASCII, a bare CR
repeats the last line, ATD turns echo on and headers off, and replies outside
0x7E8-0x7EF are dropped unless receive filters and flow control are set up.
"""

from __future__ import annotations

import os
import pty
import select
import threading
import time
import tty

# request ID -> (reply ID, {request hex: reply payload hex})
CAR = {
    0x7E0: (0x7E8, {
        "0100": "4100BE3FA813", "0120": "412000000000", "010C": "410C0F02",
        "03": "43010420", "07": "47010420", "3E00": "7E00",
        "0904": "490401" + b"4F2910115B  0040".hex(),
        "1902FF": "5902FF" + "04200008",
    }),
    0x713: (0x77D, {
        "3E00": "7F3E11",  # refuses, but is clearly there
        "1902FF": "5902FF" + "C1000008" + "50AB0009" + "50AC0008",  # multi-frame
    }),
}


class StrictElm:
    def __init__(self, link: str, delay: float = 0.01) -> None:
        self.delay = delay
        self.log: list[str] = []
        self.collisions = 0
        self._last = ""
        self._defaults()
        self._master, self._slave = pty.openpty()
        tty.setraw(self._slave)
        tmp = link + ".new"
        os.symlink(os.ttyname(self._slave), tmp)
        os.replace(tmp, link)
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _defaults(self) -> None:
        self.echo, self.headers, self.header = True, False, 0x7DF
        self.cf = self.cm = None
        self.fc_mode, self.fc_header = "0", None

    def unplug(self) -> None:
        self._stop = True
        self._thread.join()
        os.close(self._master)
        os.close(self._slave)

    def _run(self) -> None:
        buf = b""
        while not self._stop:
            if not select.select([self._master], [], [], 0.02)[0]:
                continue
            buf += os.read(self._master, 256)
            while b"\r" in buf:
                raw, buf = buf.split(b"\r", 1)
                time.sleep(self.delay)
                if buf or select.select([self._master], [], [], 0)[0]:
                    self.collisions += 1  # someone wrote before we answered
                reply = "\r".join(self._handle(raw)) + "\r\r>"
                os.write(self._master, reply.encode())

    def _handle(self, raw: bytes) -> list[str]:
        out = [raw.decode("latin1")] if self.echo else []
        line = raw.decode("latin1").replace(" ", "").upper()
        if not line.isascii() or (line and not line.isprintable()):
            self.log.append("BINARY")
            return [*out, "?"]
        line = line or self._last
        self._last = line
        self.log.append(line)
        return out + (self._at(line[2:]) if line.startswith("AT") else self._obd(line))

    def _at(self, c: str) -> list[str]:
        if c in ("Z", "D"):
            self._defaults()
            return ["ELM327 v1.5"] if c == "Z" else ["OK"]
        simple = {"I": "ELM327 v1.5", "RV": "13.2V", "DPN": "A6", "DP": "ISO 15765-4 (CAN 11/500)"}
        if c in simple:
            return [simple[c]]
        if c in ("E0", "E1"):
            self.echo = c == "E1"
        elif c in ("H0", "H1"):
            self.headers = c == "H1"
        elif c.startswith("SH"):
            self.header = int(c[2:], 16)
        elif c.startswith("FCSH"):
            self.fc_header = int(c[4:], 16)
        elif c.startswith("FCSM"):
            self.fc_mode = c[4:]
        elif c.startswith("CF"):
            self.cf = int(c[2:], 16)
        elif c.startswith("CM"):
            self.cm = int(c[2:], 16)
        elif c == "AR":
            self.cf = self.cm = None
        return ["OK"]

    def _obd(self, req: str) -> list[str]:
        if len(req) % 2:
            req = req[:-1]  # trailing digit = number of replies to wait for
        lines: list[str] = []
        for addr, (reply_id, answers) in CAR.items():
            functional = self.header == 0x7DF and addr == 0x7E0
            if (self.header != addr and not functional) or req not in answers:
                continue
            if self.cf is not None and self.cm is not None:
                received = reply_id & self.cm == self.cf & self.cm
            else:
                received = 0x7E8 <= reply_id <= 0x7EF
            if not received:
                continue
            data = bytes.fromhex(answers[req])
            if len(data) <= 7:
                frames = [bytes([len(data)]) + data]
            else:
                frames = [bytes([0x10, len(data)]) + data[:6]]
                auto_fc = 0x7E8 <= reply_id <= 0x7EF and self.fc_mode == "0"
                if auto_fc or (self.fc_mode == "1" and self.fc_header == addr):
                    frames += [
                        bytes([0x20 | (n + 1) & 15]) + data[i:i + 7].ljust(7, b"\0")
                        for n, i in enumerate(range(6, len(data), 7))
                    ]
            prefix = f"{reply_id:03X}" if self.headers else ""
            lines += [prefix + f.hex().upper() for f in frames]
        return lines or ["NO DATA"]
