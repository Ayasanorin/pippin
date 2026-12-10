#!/usr/bin/env python3
"""Live connection-quality overlay for a pippin session.

Reads only the per-second file that pippin itself writes with --stats-json, so it
works against an unmodified upstream build. Every counter in that file is an
interval delta (metrics.rs swaps each atomic to 0 per line), so session totals are
summed here.
"""
import argparse
import ctypes
import json
import os
import re
import subprocess
import sys
import time

STATES = {"ok": "#8bd5a0", "warn": "#e8c85c", "bad": "#ef7d7d", "dim": "#9aa0a8", "fg": "#dfe3e8"}
FONT = "DejaVu Sans Mono 10"

# socket.csv columns, after t and recvq/rcvbuf
RX_BYTES, RX_DROPS, RX_ERRORS, RX_PACKETS, TX_BYTES, IFACE, KIND, SIGNAL, TX_RATE, RX_RATE = range(3, 13)


def worse(v, warn, crit):
    """Colour for a value where higher is worse."""
    if v is None:
        return "dim"
    if v >= crit:
        return "bad"
    if v >= warn:
        return "warn"
    return "ok"


def f(v, nd=1):
    return "--" if v is None else f"{float(v):.{nd}f}"


class Hud:
    def __init__(self, stats_path, csv_path, pid=None):
        self.stats_path = stats_path
        self.csv_path = csv_path
        self.pid = pid
        self.off = 0
        self.rec = None
        self.net = None
        self.prev_net = None
        self.updated = 0.0
        self.tot = {}
        self.mib = 0.0

    def poll(self):
        self._read_stats()
        self._read_net()

    def _read_stats(self):
        try:
            with open(self.stats_path, "rb") as fh:
                fh.seek(self.off)
                chunk = fh.read()
                self.off += len(chunk)
        except OSError:
            return
        for raw in chunk.splitlines():
            raw = raw.strip()
            if not raw.startswith(b"{"):
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            dt = float(rec.get("dt") or 1.0)
            self.mib += float(rec.get("video_bytes_ps") or 0.0) * dt / 1048576.0
            for key, name in (("frozen_ms", "frozen"), ("concealed_ms", "concealed"),
                              ("nacks", "nacks"), ("recovery_n", "recovery"),
                              ("holds_given_up", "gaveup")):
                self.tot[name] = self.tot.get(name, 0.0) + float(rec.get(key) or 0.0)
            self.rec = rec
            self.updated = time.time()

    def _read_net(self):
        try:
            with open(self.csv_path, "r", encoding="utf-8", errors="replace") as fh:
                rows = [ln.split(",") for ln in fh.read().splitlines()[1:] if ln]
        except OSError:
            return
        if rows:
            self.prev_net, self.net = self.net, rows[-1]

    def _rate(self, idx):
        """Per-second delta of a cumulative /sys/class/net counter."""
        cur, prev = self.net, self.prev_net
        if not cur or not prev or len(cur) <= idx or len(prev) <= idx:
            return None
        try:
            span = float(cur[0]) - float(prev[0])
            return None if span <= 0 else max(0.0, (float(cur[idx]) - float(prev[idx])) / span)
        except ValueError:
            return None

    def _tile(self, key):
        tiles = (self.rec or {}).get("tiles") or []
        vals = [t.get(key) for t in tiles if t.get(key) is not None]
        return sum(vals) / len(vals) if vals else None

    def rows(self):
        r = self.rec
        if r is None:
            return [("hud", "waiting for stats...", "dim")]
        n = self.net
        mbit = float(r.get("video_bytes_ps") or 0.0) * 8.0 / 1e6
        fps = r.get("presented_fps")
        src = max([float(t.get("fps") or 0.0) for t in (r.get("tiles") or [])] or [0.0])
        avg = r.get("decode_avg_ms")
        busy = None if avg is None or not fps else float(avg) * float(fps) / 10.0
        gap = time.time() - self.updated
        out = []
        if gap > 3:
            out.append(("!", f"no stats for {int(gap)} s", "bad"))
        out += [
            ("session", f"{int(r.get('session_t') or 0)}s", "fg"),
            ("bitrate", f"{f(mbit)} Mbit/s  Sum {self.mib:.0f} MiB", "fg"),
            ("rtt", f"{f(r.get('rtt_ms'))} ms", worse(r.get("rtt_ms"), 80, 150)),
            ("loss", f"{f(self._tile('loss_pre_pct'), 2)} -> {f(self._tile('loss_pct'), 2)} %",
             worse(self._tile("loss_pct"), 0.5, 2.0)),
            ("jitter", f"{f(self._tile('jitter_ms'))} ms", worse(self._tile("jitter_ms"), 25, 60)),
            ("nack", f"{f(r.get('nacks'), 0)}/s retries {f(r.get('nack_retries'), 0)}",
             worse(r.get("nack_retries"), 3, 10)),
            ("fps", f"{f(fps)} presented / {f(src)} source",
             "bad" if src and fps and (src - float(fps)) / src > 0.15 else "ok"),
            ("decode", f"{f(avg)} ms  busy {f(busy, 0)}%", worse(busy, 70, 90)),
            ("worst", f"{f(r.get('decode_worst_ms'))} ms", worse(r.get("decode_worst_ms"), 33, 80)),
            ("frozen", f"{f(r.get('frozen_ms') or 0, 0)}/s  Sum {int(self.tot.get('frozen', 0))} ms",
             worse(r.get("frozen_ms"), 200, 600)),
            ("conceal", f"{int(self.tot.get('concealed', 0))} ms  pics {f(r.get('concealed_pictures'), 0)}", "dim"),
            ("recovery", f"p50 {f(r.get('recovery_p50_ms'), 0)} max {f(r.get('recovery_max_ms'), 0)} ms",
             worse(r.get("recovery_max_ms"), 500, 1500)),
            ("holds", f"up {f(r.get('holds_started'), 0)} gave up {int(self.tot.get('gaveup', 0))}", "dim"),
        ]
        if n:
            rx = self._rate(RX_BYTES)
            rxd = self._rate(RX_DROPS)
            out.append(("nic rx", f"{f((rx or 0) * 8 / 1e6)} Mbit/s  drop {f(rxd, 1)}/s", worse(rxd, 0.1, 2.0)))
            out.append(("kernel", f"rcvbuf {int(n[2]) / 1048576.0:.1f} MiB  Recv-Q {n[1]}", "dim"))
            out.append(("link", self._link_text(n), "dim"))
        out.append(("config", f"{(r.get('op') or {}).get('decoder')} canvas {r.get('canvas')}", "dim"))
        return out

    @staticmethod
    def _link_text(n):
        if n[KIND] == "wifi":
            return f"{n[IFACE]} {n[TX_RATE]}/{n[RX_RATE]} MBit/s {n[SIGNAL]} dBm"
        return f"{n[IFACE]} {n[RX_RATE] or '?'} Mb/s link"

    def dead(self):
        """True once pippin is gone and no fresh stats arrived."""
        if time.time() - self.updated < 6:
            return False
        if self.pid:
            return not os.path.exists(f"/proc/{self.pid}")
        return True


def _click_through(xid):
    """Empty input region, so clicks reach the remote-desktop window underneath."""
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xext = ctypes.CDLL("libXext.so.6")
    except OSError as exc:
        sys.stderr.write(f"hud: no X11 libs ({exc}); overlay will swallow clicks\n")
        return False
    x11.XOpenDisplay.restype = ctypes.c_void_p
    disp = x11.XOpenDisplay(None)
    if not disp:
        sys.stderr.write("hud: XOpenDisplay failed; overlay will swallow clicks\n")
        return False
    # X11/extensions/shape.h: ShapeBounding=0, ShapeClip=1, ShapeInput=2. Using 1 here
    # clips the label away instead of passing clicks through.
    SHAPE_INPUT, SHAPE_SET = 2, 0
    xext.XShapeCombineRectangles(disp, ctypes.c_ulong(xid), ctypes.c_int(SHAPE_INPUT),
                                ctypes.c_int(0), ctypes.c_int(0), None, ctypes.c_int(0),
                                ctypes.c_int(SHAPE_SET), ctypes.c_int(0))
    x11.XSync(disp, ctypes.c_int(1))
    x11.XCloseDisplay(disp)
    return True


def _find_xid(token):
    """xdotool matches --name against name *and* class, so anchor by comparing the
    resolved window's name instead of with a regex."""
    try:
        found = subprocess.run(["xdotool", "search", "--name", token],
                               capture_output=True, text=True, timeout=5).stdout.split()
        for cand in found:
            name = subprocess.run(["xdotool", "getwindowname", cand],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
            if name == token:
                return int(cand, 10)
        return int(found[0], 10) if found else 0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0


def text_loop(hud, every=1.0):
    while True:
        hud.poll()
        cells = [f"{k} {v}" for k, v, _ in hud.rows()]
        try:
            line = ""
            for cell in cells:
                if len(line) + len(cell) > 96:
                    print(line, flush=True)
                    line = ""
                line = f"{line}  {cell}" if line else cell
            if line:
                print(line, flush=True)
        except BrokenPipeError:
            # Piping into head is how the CI smoke test runs this; without the dup2 the
            # interpreter's flush at shutdown raises again and exits 120.
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            return
        if hud.dead():
            return
        time.sleep(every)


def gui_loop(hud, pos, alpha):
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    css = Gtk.CssProvider()
    css.load_from_data((
        ".hud { background-color: rgba(8,9,14,%.2f); border: 1px solid rgba(255,255,255,0.16);"
        " border-radius: 6px; padding: 6px 9px; }" % alpha
    ).encode())
    Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                           Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    token = f"pippin-hud-{os.getpid()}"
    win = Gtk.Window(type=Gtk.WindowType.POPUP)
    win.set_title(token)
    visual = win.get_screen().get_rgba_visual()
    if visual is not None:
        win.set_visual(visual)
    win.set_app_paintable(True)
    win.set_decorated(False)
    win.set_skip_taskbar_hint(True)
    win.set_skip_pager_hint(True)
    win.set_accept_focus(False)
    win.set_keep_above(True)
    win.set_type_hint(Gdk.WindowTypeHint.UTILITY)

    label = Gtk.Label(xalign=0.0, yalign=0.0)
    label.set_use_markup(True)
    box = Gtk.Box()
    box.get_style_context().add_class("hud")
    box.pack_start(label, True, True, 0)
    win.add(box)
    win.connect("destroy", Gtk.main_quit)

    mx = re.fullmatch(r"([+-]\d+)([+-]\d+)", pos or "")
    if mx:
        want = (int(mx.group(1)), int(mx.group(2)))
    else:
        if pos:
            sys.stderr.write(f"hud: ignoring PIPPIN_HUD_POS={pos!r} (expected +X+Y)\n")
        monitors = win.get_display().get_monitors()
        geo = monitors[0].get_geometry() if monitors else None
        width = geo.width if geo else 1280
        want = ((geo.x if geo else 0) + width - 430, (geo.y if geo else 0) + 10)

    def apply_shape():
        if os.environ.get("PIPPIN_HUD_CLICKTHROUGH", "1") == "0":
            sys.stderr.write("hud: click-through disabled by PIPPIN_HUD_CLICKTHROUGH=0\n")
            return False
        xid = _find_xid(token)
        if not xid:
            sys.stderr.write("hud: could not resolve its own window id; overlay will swallow clicks\n")
        elif _click_through(xid):
            sys.stderr.write(f"hud: click-through enabled (xid 0x{xid:x})\n")
        return False

    def tick():
        hud.poll()
        width = max(len(k) for k, _, _ in hud.rows())
        label.set_markup("\n".join(
            f'<span font_family="{FONT}" foreground="{STATES["dim"]}">{k:>{width}}</span>'
            f'<span font_family="{FONT}" foreground="{STATES[s]}"> {v}</span>'
            for k, v, s in hud.rows()))
        # Filling the label resizes the window, and GTK then drops the earlier move,
        # so re-assert the position every refresh.
        if win.get_position()[:2] != want:
            win.move(*want)
        if hud.dead():
            Gtk.main_quit()
            return False
        return True

    win.show_all()
    tick()
    GLib.timeout_add(400, apply_shape)
    GLib.timeout_add(1000, tick)
    Gtk.main()


def main():
    ap = argparse.ArgumentParser(description="pippin connection HUD")
    ap.add_argument("--stats", required=True, help="path passed to pippin --stats-json")
    ap.add_argument("--net", help="per-second socket samples written by pippin-debug")
    ap.add_argument("--pid", type=int, help="exit once this pippin pid is gone")
    ap.add_argument("--text", action="store_true", help="print rows to stdout instead of drawing an overlay")
    ap.add_argument("--pos", default=os.environ.get("PIPPIN_HUD_POS", ""), help="window offset, like +1500+10")
    ap.add_argument("--alpha", type=float, default=float(os.environ.get("PIPPIN_HUD_ALPHA", "0.72")))
    args = ap.parse_args()

    hud = Hud(args.stats, args.net or "", args.pid)
    if args.text:
        text_loop(hud)
    else:
        gui_loop(hud, args.pos, max(0.2, min(1.0, args.alpha)))


if __name__ == "__main__":
    main()
