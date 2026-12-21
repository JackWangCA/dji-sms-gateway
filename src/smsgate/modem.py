"""AT-command access to the DJI dongle's Quectel modem, plus SMS PDU decoding.

Standard library only on Linux (serial port). pyusb is used only as a fallback
when there is no serial port: on macOS, or for a dongle still in DJI mode.
"""
import datetime as dt
import glob
import os
import sys
import re
import select
import time

QUECTEL = (0x2C7C, 0x0125)   # EC25 identity: what the working setup uses
DJI = (0x2CA3, 0x4006)       # factory DJI-only mode
AT_INTERFACE = 2             # AT command port in both modes
DEFAULT_TTY = "/dev/dongle-at"   # udev symlink made by install.sh

FINAL = re.compile(r"\r\n(OK|ERROR|\+CM[ES] ERROR:[^\r]*)\r\n")


class ATError(Exception):
    pass


# ---------------------------------------------------------------- transports
class SerialPort:
    def __init__(self, path):
        import termios
        import tty
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(self.fd)
        attrs = termios.tcgetattr(self.fd)
        attrs[4] = attrs[5] = termios.B115200
        attrs[2] |= termios.CLOCAL | termios.CREAD
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.name = path

    def write(self, data):
        os.write(self.fd, data)

    def read(self, timeout):
        r, _, _ = select.select([self.fd], [], [], timeout)
        if not r:
            return b""
        try:
            return os.read(self.fd, 4096)
        except (BlockingIOError, OSError):
            return b""

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


class UsbPort:
    def __init__(self, ids=None):
        import usb.core
        import usb.util
        self.usb = usb
        try:
            import libusb_package
            backend = libusb_package.get_libusb1_backend()
        except Exception:
            backend = None
        dev = None
        for vid_pid in ([ids] if ids else [QUECTEL, DJI]):
            dev = usb.core.find(idVendor=vid_pid[0], idProduct=vid_pid[1], backend=backend)
            if dev is not None:
                self.ids = vid_pid
                break
        if dev is None:
            raise ATError("dongle not found on USB")
        cfg = dev.get_active_configuration()
        if {i.bInterfaceClass for i in cfg} != {0xFF}:
            raise ATError("dongle exposes a standard network interface; refusing (unplug it)")
        intf = usb.util.find_descriptor(cfg, bInterfaceNumber=AT_INTERFACE)
        self.detached = False
        try:
            if dev.is_kernel_driver_active(AT_INTERFACE):
                dev.detach_kernel_driver(AT_INTERFACE)
                self.detached = True         # give it back to the serial driver on close()
        except (NotImplementedError, usb.core.USBError):
            pass
        usb.util.claim_interface(dev, AT_INTERFACE)

        def ep(direction):
            return usb.util.find_descriptor(intf, custom_match=lambda e:
                usb.util.endpoint_direction(e.bEndpointAddress) == direction and
                usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK)
        self.dev, self.ep_out, self.ep_in = dev, ep(usb.util.ENDPOINT_OUT), ep(usb.util.ENDPOINT_IN)
        self.name = "usb:%04x:%04x" % self.ids

    def write(self, data):
        self.ep_out.write(data, timeout=2000)

    def read(self, timeout):
        try:
            return bytes(self.ep_in.read(4096, timeout=max(1, int(timeout * 1000))))
        except self.usb.core.USBError:
            return b""

    def close(self):
        try:
            self.usb.util.release_interface(self.dev, AT_INTERFACE)
            if self.detached:
                self.dev.attach_kernel_driver(AT_INTERFACE)
            self.usb.util.dispose_resources(self.dev)
        except Exception:
            pass


# ---------------------------------------------------------------- discovery
def usb_ids_present():
    """Return the dongle's (vid, pid) if attached, else None. Uses sysfs on Linux."""
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        base = os.path.dirname(d)
        try:
            vid = int(open(f"{base}/idVendor").read(), 16)
            pid = int(open(f"{base}/idProduct").read(), 16)
        except OSError:
            continue
        if (vid, pid) in (QUECTEL, DJI):
            return (vid, pid)
    if os.path.isdir("/sys/bus/usb"):
        return None
    try:  # macOS etc.
        import usb.core
        try:
            import libusb_package
            backend = libusb_package.get_libusb1_backend()
        except Exception:
            backend = None
        for ids in (QUECTEL, DJI):
            if usb.core.find(idVendor=ids[0], idProduct=ids[1], backend=backend):
                return ids
    except ImportError:
        pass
    return None


def find_tty(sysfs="/sys/bus/usb/devices"):
    """The kernel's serial port for the dongle's AT interface (e.g. /dev/ttyUSB2), or None."""
    for vid_file in sorted(glob.glob(os.path.join(sysfs, "*", "idVendor"))):
        base = os.path.dirname(vid_file)
        try:
            vid = int(open(vid_file).read(), 16)
            pid = int(open(os.path.join(base, "idProduct")).read(), 16)
        except (OSError, ValueError):
            continue
        if (vid, pid) != QUECTEL:
            continue
        dev = os.path.basename(base)
        for tty in sorted(glob.glob(os.path.join(sysfs, f"{dev}:*.{AT_INTERFACE}", "ttyUSB*"))):
            return "/dev/" + os.path.basename(tty)
    return None


def open_port(path=None):
    path = path or os.environ.get("SMSGATE_PORT") or DEFAULT_TTY
    if path and not path.startswith("usb"):
        if os.path.exists(path):
            return SerialPort(path)
        tty = find_tty()                     # udev symlink missing: use the kernel port directly
        if tty and os.path.exists(tty):
            return SerialPort(tty)
        if sys.platform.startswith("linux") and usb_ids_present() == QUECTEL:
            raise ATError("the dongle's serial port is missing (no /dev/ttyUSB for its AT interface); "
                          "unplug the dongle, wait 5 s and plug it back in")
    return UsbPort()


# ---------------------------------------------------------------- AT layer
class Modem:
    def __init__(self, port):
        self.port = port
        self.urcs = []

    def close(self):
        self.port.close()

    def _drain(self):
        buf = b""
        while True:
            chunk = self.port.read(0.05)
            if not chunk:
                break
            buf += chunk
        for line in buf.decode(errors="replace").splitlines():
            if line.strip():
                self.urcs.append(line.strip())

    def cmd(self, command, timeout=5.0, check=True):
        """Send one AT command. Returns response lines (no echo, no final OK)."""
        self._drain()
        self.port.write((command + "\r").encode())
        buf, end = b"", time.time() + timeout
        while time.time() < end:
            buf += self.port.read(0.3)
            text = buf.decode(errors="replace")
            m = FINAL.search(text)
            if m:
                break
        else:
            raise ATError(f"timeout waiting for reply to {command}")
        lines = [l.strip() for l in text[:m.start()].splitlines() if l.strip()]
        lines = [l for l in lines if l != command]
        for extra in text[m.end():].splitlines():      # notifications after the result
            if extra.strip():
                self.urcs.append(extra.strip())
        final = m.group(1)
        if final != "OK" and check:
            raise ATError(f"{command} -> {final}")
        return lines

    def send_pdu(self, length, pdu, timeout=60.0):
        """AT+CMGS in PDU mode. Returns the message reference."""
        self._drain()
        self.port.write(f"AT+CMGS={length}\r".encode())
        buf, end = b"", time.time() + 10
        while time.time() < end:
            buf += self.port.read(0.3)
            if b">" in buf:
                break
            if b"ERROR" in buf:
                raise ATError("send refused: " + buf.decode(errors="replace").strip())
        else:
            self.port.write(b"\x1b")
            raise ATError("modem did not ask for the message")
        self.port.write(pdu.encode() + b"\x1a")
        buf, end = b"", time.time() + timeout
        while time.time() < end:
            buf += self.port.read(0.5)
            text = buf.decode(errors="replace")
            m = FINAL.search(text)
            if m:
                break
        else:
            raise ATError("timed out waiting for the network to accept the text")
        if m.group(1) != "OK":
            raise ATError(f"network refused the text: {m.group(1)}")
        ref = re.search(r"\+CMGS:\s*(\d+)", text)
        return int(ref.group(1)) if ref else None

    def query(self, command, prefix=None, timeout=5.0):
        """First response line starting with prefix (default: '+CMD:'), value part only."""
        prefix = prefix or command[2:].split("=")[0].rstrip("?") + ":"
        for line in self.cmd(command, timeout):
            if line.startswith(prefix):
                return line[len(prefix):].strip()
        return None

    def reboot(self):
        try:
            self.port.write(b"AT+CFUN=1,1\r")
            time.sleep(1)
        finally:
            self.close()


def wait_for_modem(path=None, timeout=120):
    """After a reboot: wait for the dongle to come back and answer AT."""
    end = time.time() + timeout
    time.sleep(15)
    while time.time() < end:
        try:
            m = Modem(open_port(path))
            m.cmd("AT", timeout=2)
            return m
        except Exception:
            time.sleep(3)
    raise ATError("dongle did not come back after reboot")


# ---------------------------------------------------------------- status helpers
def parse_reg(value):
    """'+CEREG: 0,5' value part -> stat int."""
    try:
        return int(value.split(",")[1])
    except (AttributeError, IndexError, ValueError):
        return None


REG_TEXT = {0: "not registered", 1: "registered (home)", 2: "searching", 3: "denied",
            4: "unknown", 5: "registered (roaming)"}


def apn(m, cid):
    v = m.query(f"AT+QICSGP={cid}", "+QICSGP:")
    # '1,"ims","","",0'
    try:
        return v.split(",")[1].strip('"')
    except (AttributeError, IndexError):
        return None


def active_mbn(m):
    for line in m.cmd('AT+QMBNCFG="List"', timeout=10):
        f = line.split(",")
        if len(f) >= 5 and f[2] == "1" and f[3] == "1":
            return f[4].strip('"')
    return None


# ---------------------------------------------------------------- SMS PDU decoding
GSM7 = ("@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
        "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà")
GSM7_EXT = {0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\", 0x3C: "[",
            0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€"}


def _semi(h):
    return "".join(h[i + 1] + h[i] for i in range(0, len(h), 2)).rstrip("Ff")


def _unpack7(data, nchars, skip_bits=0):
    bits = int.from_bytes(data[::-1], "big")
    out, esc = [], False
    for k in range(nchars):
        c = (bits >> (skip_bits + 7 * k)) & 0x7F
        if esc:
            out.append(GSM7_EXT.get(c, "?")); esc = False
        elif c == 0x1B:
            esc = True
        else:
            out.append(GSM7[c] if c < len(GSM7) else "?")
    return "".join(out)


def decode_pdu(pdu):
    """Decode an SMS-DELIVER PDU (with SMSC prefix). Returns dict or None."""
    b = bytes.fromhex(pdu)
    p = 1 + b[0]
    first = b[p]; p += 1
    if first & 0x03 != 0:          # not SMS-DELIVER (e.g. status report)
        return None
    udhi = bool(first & 0x40)
    alen, atype = b[p], b[p + 1]; p += 2
    araw = b[p:p + (alen + 1) // 2]; p += (alen + 1) // 2
    if (atype & 0x70) == 0x50:
        sender = _unpack7(araw, alen * 4 // 7)
    else:
        sender = ("+" if (atype & 0x70) == 0x10 else "") + _semi(araw.hex().upper())
    p += 1                         # protocol id
    dcs = b[p]; p += 1
    ts = b[p:p + 7]; p += 7
    udl = b[p]; p += 1
    ud = b[p:]

    digits = _semi(ts[:6].hex().upper())
    tzraw = ts[6]
    quarters = (tzraw & 0x07) * 10 + (tzraw >> 4)
    offset = dt.timedelta(minutes=15 * quarters) * (-1 if tzraw & 0x08 else 1)
    try:
        local = dt.datetime(2000 + int(digits[0:2]), int(digits[2:4]), int(digits[4:6]),
                            int(digits[6:8]), int(digits[8:10]), int(digits[10:12]),
                            tzinfo=dt.timezone(offset))
        sent_utc = local.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        sent_utc = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")

    ref = part = total = None
    hdr_len = 0
    if udhi:
        hdr_len = ud[0] + 1
        i = 1
        while i < hdr_len:
            iei, ln = ud[i], ud[i + 1]
            v = ud[i + 2:i + 2 + ln]
            if iei == 0x00:
                ref, total, part = v[0], v[1], v[2]
            elif iei == 0x08:
                ref, total, part = int.from_bytes(v[:2], "big"), v[2], v[3]
            i += 2 + ln

    # 3GPP TS 23.038: 0=GSM 7-bit, 1=8-bit data, 2=UCS2
    if dcs < 0x80:                      # general / auto-delete groups
        alphabet = (dcs >> 2) & 0x03
    elif (dcs & 0xF0) == 0xE0:          # message waiting, UCS2
        alphabet = 2
    elif (dcs & 0xF0) == 0xF0:          # data coding / message class
        alphabet = 1 if dcs & 0x04 else 0
    else:                               # 0xC0-0xDF message waiting, GSM 7-bit
        alphabet = 0
    if alphabet == 2:
        text = ud[hdr_len:udl].decode("utf-16-be", errors="replace")
    elif alphabet == 1:
        text = ud[hdr_len:udl].decode("latin-1")
    else:
        hchars = (hdr_len * 8 + 6) // 7
        text = _unpack7(ud, udl - hchars, hchars * 7)
    return dict(sender=sender, sent_utc=sent_utc, text=text, ref=ref, part=part, total=total)


def list_pdus(m, storage):
    """All texts in one storage ('SM' or 'ME') as [(index, decoded dict)]."""
    m.cmd(f'AT+CPMS="{storage}","SM","SM"')
    m.cmd("AT+CMGF=0")
    lines = m.cmd("AT+CMGL=4", timeout=30)
    out, it = [], iter(lines)
    for line in it:
        if line.startswith("+CMGL:"):
            idx = int(line.split(":")[1].split(",")[0])
            pdu = next(it, "")
            try:
                d = decode_pdu(pdu)
            except Exception as e:
                d = dict(sender="?", sent_utc=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                         text=f"[undecodable PDU: {e}] {pdu}", ref=None, part=None, total=None)
            out.append((idx, d))
    return out


# ---------------------------------------------------------------- SMS PDU encoding (sending)
_GSM7_REV = {c: i for i, c in enumerate(GSM7) if i != 0x1B}
_GSM7_EXT_REV = {v: k for k, v in GSM7_EXT.items()}
MAX_PARTS = 10


def _gsm7_chars(text):
    """Per-character septet lists, or None if the text needs UCS2."""
    out = []
    for ch in text:
        if ch in _GSM7_REV:
            out.append([_GSM7_REV[ch]])
        elif ch in _GSM7_EXT_REV:
            out.append([0x1B, _GSM7_EXT_REV[ch]])
        else:
            return None
    return out


def _pack7(septets, fill_bits=0):
    acc, n = 0, fill_bits
    for s in septets:
        acc |= s << n
        n += 7
    return acc.to_bytes((n + 7) // 8, "little") if n else b""


def _address(number):
    number = number.strip()
    digits = re.sub(r"\D", "", number)
    if not 3 <= len(digits) <= 20:
        raise ValueError("phone number must have 3-20 digits")
    padded = digits + ("F" if len(digits) % 2 else "")
    swapped = "".join(padded[i + 1] + padded[i] for i in range(0, len(padded), 2))
    return f"{len(digits):02X}{'91' if number.startswith('+') else '81'}{swapped}"


def split_message(text):
    """-> (encoding, parts). encoding 'gsm7' (parts = septet lists) or 'ucs2' (parts = bytes)."""
    chars = _gsm7_chars(text)
    if chars is not None:
        total = sum(len(c) for c in chars)
        if total <= 160:
            return "gsm7", [[s for c in chars for s in c]]
        parts, cur = [], []
        for c in chars:
            if len(cur) + len(c) > 153:
                parts.append(cur)
                cur = []
            cur += c
        parts.append(cur)
        return "gsm7", parts
    data = text.encode("utf-16-be")
    units = [data[i:i + 2] for i in range(0, len(data), 2)]
    if len(units) <= 70:
        return "ucs2", [data]
    parts, cur = [], []
    for u in units:
        if len(cur) == 67 or (len(cur) == 66 and 0xD8 <= u[0] <= 0xDB):   # keep emoji pairs together
            parts.append(b"".join(cur))
            cur = []
        cur.append(u)
    parts.append(b"".join(cur))
    return "ucs2", parts


def segments(text):
    """How many SMS parts a text needs (for the composer counter)."""
    return len(split_message(text)[1])


def encode_submit(number, text, ref=None):
    """SMS-SUBMIT PDUs for AT+CMGS: list of (tpdu_length, pdu_hex)."""
    import random
    if not text:
        raise ValueError("empty message")
    enc, parts = split_message(text)
    if len(parts) > MAX_PARTS:
        raise ValueError(f"message too long ({len(parts)} parts; limit {MAX_PARTS})")
    da = _address(number)
    ref = random.randint(0, 255) if ref is None else ref
    multi = len(parts) > 1
    out = []
    for i, part in enumerate(parts, 1):
        udh = bytes([5, 0, 3, ref, len(parts), i]) if multi else b""
        if enc == "gsm7":
            if multi:
                ud = udh + _pack7(part, fill_bits=1)   # 48 header bits + 1 fill = 7 septets
                udl = 7 + len(part)
            else:
                ud, udl = _pack7(part), len(part)
            dcs = "00"
        else:
            ud, udl, dcs = udh + part, len(udh) + len(part), "08"
        first = 0x11 | (0x40 if multi else 0)          # SMS-SUBMIT, relative validity period
        pdu = f"00{first:02X}00{da}00{dcs}AA{udl:02X}{ud.hex().upper()}"
        out.append(((len(pdu) - 2) // 2, pdu))
    return out
