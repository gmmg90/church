#!/usr/bin/env python3
# Calibrazione touch: mostra bersagli sullo schermo (in orizzontale 800x480) e registra le
# coordinate grezze del GSL168x per ognuno; poi chiede i 3 tasti sotto lo schermo.
# Salva /opt/campane/touch-calib.json
import importlib.util, json, os, time
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


lcd = load("lcd", "campane-lcd.py")
gt = load("gt", "gsl_touch.py")
W, H = 800, 480
TARGETS = [("A", 60, 60), ("B", 740, 60), ("C", 740, 420), ("D", 60, 420), ("E", 400, 240)]
KEYS = ["tasto SINISTRO", "tasto CENTRALE", "tasto DESTRO"]


def screen(msg, target=None):
    img = Image.new("RGB", (W, H), lcd.BG)
    d = ImageDraw.Draw(img)
    d.text((40, 200 if target is None or target[2] > 240 else 300), msg, font=lcd.F("Barlow-SemiBold", 30), fill=lcd.TEXT)
    if target:
        _, x, y = target
        d.ellipse((x - 26, y - 26, x + 26, y + 26), outline=lcd.BRASS, width=4) if hasattr(d, "textbbox") else d.ellipse((x - 26, y - 26, x + 26, y + 26), outline=lcd.BRASS)
        d.ellipse((x - 8, y - 8, x + 8, y + 8), fill=lcd.BRASS)
    return img


def tap(g):
    """Aspetta un tocco completo e ritorna la media delle coordinate grezze."""
    while g.read():
        time.sleep(0.03)
    pts = []
    while True:
        p = g.read()
        if p:
            pts.append(p[0])
        elif pts:
            break
        time.sleep(0.03)
    pts = pts[len(pts) // 3:] or pts
    xs = sorted(q[1] for q in pts); ys = sorted(q[2] & 0x0fff for q in pts)
    return xs[len(xs) // 2], ys[len(ys) // 2], [q[2] >> 12 for q in pts][0]


def main():
    scr = lcd.Screen()
    g = gt.GSL()
    scr.show(screen("Avvio del touch..."))
    print("init:", g.init(), flush=True)
    res = {"targets": [], "keys": []}
    for t in TARGETS:
        scr.show(screen("Tocca il centro del cerchio %s" % t[0], t))
        raw = tap(g)
        res["targets"].append({"screen": [t[1], t[2]], "raw": raw[:2], "flag": raw[2]})
        print(t[0], "schermo", t[1:], "grezzo", raw, flush=True)
        time.sleep(0.3)
    for k in KEYS:
        scr.show(screen("Premi il %s sotto lo schermo" % k))
        raw = tap(g)
        res["keys"].append({"name": k, "raw": raw[:2], "flag": raw[2]})
        print(k, "grezzo", raw, flush=True)
        time.sleep(0.3)
    json.dump(res, open(os.path.join(HERE, "touch-calib.json"), "w"), indent=1)
    scr.show(screen("Calibrazione salvata. Grazie!"))
    print("FINE", flush=True)


if __name__ == "__main__":
    main()
