#!/usr/bin/env python3
# Driver touch in user space per il controller Silead GSL168x dell'Orange Pi 2G-IoT
# (bus I2C 2, indirizzo 0x40, reset su GPO_2 = gpio130). Il kernel Linux di questa immagine
# non ha il driver, quindi carichiamo noi il firmware (estratto dal repository Android
# Orange Pi: gsl168x_model_OrangePi_2G-IOT.h) e leggiamo le coordinate.
# Coordinate in verticale: x 0..479, y 0..800; i 3 tasti sotto lo schermo sono a y ~828.
# Prova:  python3 gsl_touch.py   (stampa i tocchi)
import ctypes, fcntl, os, struct, time

I2C_BUS, I2C_ADDR, RESET_GPIO = 2, 0x40, 130
HERE = os.path.dirname(os.path.abspath(__file__))
FW = os.path.join(HERE, "gsl168x_orangepi_2g_iot.fw")
I2C_SLAVE_FORCE, I2C_SMBUS = 0x0706, 0x0720


class I2CSmbusData(ctypes.Structure):
    _fields_ = [("read_write", ctypes.c_uint8), ("command", ctypes.c_uint8),
                ("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


class GSL:
    def __init__(self):
        self.fd = os.open("/dev/i2c-%d" % I2C_BUS, os.O_RDWR)
        fcntl.ioctl(self.fd, I2C_SLAVE_FORCE, I2C_ADDR)

    # Il driver I2C RDA rifiuta read()/write() diretti (EPERM): uso i trasferimenti SMBus
    # "I2C block" (max 32 byte), gli stessi che usa i2cget.
    def _smbus(self, rw, cmd, size, data):
        args = I2CSmbusData(rw, cmd, size, ctypes.addressof(data))
        for tent in range(20):  # il chip non risponde (NACK -> EPERM) per un po' dopo il reset
            try:
                fcntl.ioctl(self.fd, I2C_SMBUS, args)
                return
            except OSError:
                if tent == 19:
                    raise
                time.sleep(0.02)

    def w(self, reg, data):
        data = bytes(data)
        for i in range(0, len(data), 32):
            chunk = data[i:i + 32]
            blk = (ctypes.c_uint8 * 34)()
            blk[0] = len(chunk)
            for j, b in enumerate(chunk):
                blk[1 + j] = b
            if len(chunk) == 1:
                self._smbus(0, reg + i, 2, self._byte(chunk[0]))  # I2C_SMBUS_BYTE_DATA
            else:
                self._smbus(0, reg + i, 8, blk)  # I2C_SMBUS_I2C_BLOCK_DATA

    @staticmethod
    def _byte(v):
        b = (ctypes.c_uint8 * 34)()
        b[0] = v
        return b

    def r(self, reg, n):
        out = b""
        while len(out) < n:
            k = min(32, n - len(out))
            blk = (ctypes.c_uint8 * 34)()
            blk[0] = k
            self._smbus(1, reg + len(out), 8, blk)
            out += bytes(blk[1:1 + k])
        return out

    @staticmethod
    def gpio(v):
        p = "/sys/class/gpio/gpio%d" % RESET_GPIO
        if not os.path.exists(p):
            with open("/sys/class/gpio/export", "w") as f:
                f.write(str(RESET_GPIO))
        with open(p + "/direction", "w") as f:
            f.write("out")
        with open(p + "/value", "w") as f:
            f.write("1" if v else "0")

    def reset_gpio(self):
        for v in (1, 0, 1):
            self.gpio(v); time.sleep(0.01)
        time.sleep(0.1)

    def clr_reg(self):
        self.w(0xe0, [0x88, 0, 0, 0]); time.sleep(0.02)
        self.w(0x80, [0x03, 0, 0, 0]); time.sleep(0.01)
        self.w(0xe4, [0x04, 0, 0, 0]); time.sleep(0.01)
        self.w(0xe0, [0, 0, 0, 0]); time.sleep(0.01)

    def reset_chip(self):
        self.w(0xe0, [0x88, 0, 0, 0]); time.sleep(0.02)
        self.w(0xe4, [0x04, 0, 0, 0]); time.sleep(0.01)
        self.w(0xbc, [0, 0, 0, 0]); time.sleep(0.01)

    def startup(self):
        self.w(0xe0, [0])

    def load_fw(self):
        data = open(FW, "rb").read()
        buf, reg = b"", None
        for i in range(0, len(data), 5):
            off, val = struct.unpack_from("<BI", data, i)
            if off == 0xf0:
                if buf:
                    self.w(reg, buf); buf = b""
                self.w(0xf0, [val & 0xff])
                continue
            if not buf:
                reg = off
            buf += struct.pack("<I", val)
            if len(buf) == 32:
                self.w(reg, buf); buf = b""
        if buf:
            self.w(reg, buf)

    def init(self):
        self.reset_gpio()
        self.clr_reg()
        self.reset_chip()
        self.load_fw()
        self.w(0xe0, [0, 0, 0, 0])  # start core
        self.startup()
        self.reset_chip()
        self.startup()
        time.sleep(0.05)
        ok = self.r(0xb0, 4) == b"\x5a\x5a\x5a\x5a"
        return ok

    def read(self):
        """Ritorna lista di (id, x, y) in coordinate verticali; [] se nessun dito."""
        d = self.r(0x80, 24)
        n = d[0]
        if n == 0xff or n == 0:
            return []
        pts = []
        for i in range(min(n, 5)):
            b = 4 + 4 * i
            pid = d[b + 3] >> 4
            x = ((d[b + 3] & 0x0f) << 8) | d[b + 2]
            y = (d[b + 1] << 8) | d[b]
            pts.append((pid, x, y))
        return pts


def main():
    g = GSL()
    t = time.time()
    ok = g.init()
    print("firmware caricato in %.1f s, verifica memoria: %s" % (time.time() - t, "OK" if ok else "FALLITA"), flush=True)
    last = None
    while True:
        try:
            p = g.read()
        except OSError as e:
            print("errore i2c:", e, flush=True); time.sleep(0.5); continue
        if p != last:
            print(time.strftime("%H:%M:%S"), p if p else "rilasciato", flush=True)
            last = p
        time.sleep(0.03)


if __name__ == "__main__":
    main()
