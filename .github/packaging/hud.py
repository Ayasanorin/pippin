#!/usr/bin/env python3
"""Live connection-quality overlay for a pippin session.

Reads only the per-second file that pippin itself writes with --stats-json, so it
works against an unmodified upstream build. Every counter in that file is an
interval delta (metrics.rs swaps each atomic to 0 per line), so session totals are
summed here.

The panel itself is shaped away from the input, so it cannot swallow clicks meant for
the desktop below it. The handle beside it is the one clickable part: press it to fold
the panel down to two rows, drag it to move the whole overlay somewhere out of the way.
Both the fold and the spot survive the session, so the next reconnect reopens the
overlay where the user left it instead of in the corner at full height.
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
LABEL_FONT = None  # resolved by gui_loop(); the label column needs Chinese coverage


def _label_font():
    """Mono faces here carry no CJK glyphs, so ask fontconfig which family does.

    Left on Pango's implicit fallback the two columns get different point sizes, and a
    label column that shifts width as the numbers change moves the values under it.
    """
    for want in ("Noto Sans Mono CJK SC", "Source Han Mono SC", "Sarasa Mono SC", "WenQuanYi Zen Hei Mono"):
        if _fc_match(want) == want:
            return f"{want} 10"
    zh = _fc_match("sans:lang=zh")
    return f"{zh} 10" if zh else FONT


def _fc_match(pattern):
    try:
        got = subprocess.run(["fc-match", "-f", "%{family[0]}", pattern],
                             capture_output=True, text=True, timeout=5).stdout
        return got.split(",")[0].strip()
    except (OSError, subprocess.SubprocessError):
        return ""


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
    def __init__(self, stats_path, csv_path, pid=None, simple=False):
        self.stats_path = stats_path
        self.csv_path = csv_path
        self.pid = pid
        self.simple = simple
        self.off = 0
        self.started = time.time()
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

    def _tile(self, key, how="mean", active=False):
        """Aggregate a per-tile counter.

        Upstream reports one entry per tile, so a mean lets a genuinely stalled region
        hide behind healthy ones. But a tile over a quiet part of the desktop streams few
        pictures, and RFC 3550 jitter then grows on its own: across 1945 samples of a real
        session the lowest-fps tile also carried the highest jitter 98% of the time, with
        median jitter 878 ms below 5 fps against 18 ms above 25 fps. Score only the tiles
        that are updating (within half of the busiest one) when the value feeds a colour.
        """
        tiles = [t for t in ((self.rec or {}).get("tiles") or []) if t.get(key) is not None]
        if active:
            top = max((float(t.get("fps") or 0.0) for t in tiles), default=0.0)
            busy = [t for t in tiles if float(t.get("fps") or 0.0) >= 0.5 * top]
            tiles = busy or tiles
        vals = [float(t[key]) for t in tiles]
        if not vals:
            return None
        if how == "max":
            return max(vals)
        if how == "min":
            return min(vals)
        return sum(vals) / len(vals)

    def rows(self):
        r = self.rec
        if r is None:
            return [("状态", "等待 pippin 写出统计数据…", "dim")]
        n = self.net
        op = r.get("op") or {}
        mbit = float(r.get("video_bytes_ps") or 0.0) * 8.0 / 1e6
        dt = float(r.get("dt") or 1.0)
        # decode_aus is the number of access units fed to the decoder this interval,
        # which is what the decode time multiplies against. presented_fps is not
        # usable here: it counts tile pictures, so with 4 tiles it is ~4x the frame
        # rate the user sees.
        aus = r.get("decode_aus")
        avg = r.get("decode_avg_ms")
        busy = None if avg is None or not aus else float(avg) * float(aus) / (10.0 * dt)
        jit_active = self._tile("jitter_ms", "max", active=True)
        jit_all = self._tile("jitter_ms", "max")
        loss_bad = self._tile("loss_pct", "max", active=True)
        fps_best = self._tile("fps", "max")
        fps_worst = self._tile("fps", "min")
        want = op.get("fps")
        rtt = r.get("rtt_ms")
        gap = time.time() - self.updated
        out = []
        if gap > 3:
            out.append(("提醒", f"{int(gap)} 秒没有新数据", "bad"))
        out += [
            ("会话", f"{int(r.get('session_t') or 0)} 秒", "fg"),
            ("码率", f"{f(mbit)} Mbit/s  累计 {self.mib:.0f} MiB", "fg"),
            ("延迟", "-- 主机未回显" if rtt is None and (r.get("session_t") or 0) > 5
             else f"{f(rtt)} ms", worse(rtt, 80, 150)),
            ("丢包", f"{f(self._tile('loss_pre_pct', 'max', active=True), 2)} -> {f(loss_bad, 2)} %（活动块）",
             worse(loss_bad, 0.5, 2.0)),
            ("抖动", f"{f(jit_active)} ms  静止块最高 {f(jit_all)} ms", worse(jit_active, 25, 60)),
            ("重传", f"{f(r.get('nacks'), 0)}/s  重试 {f(r.get('nack_retries'), 0)}",
             worse(r.get("nack_retries"), 3, 10)),
            ("帧率", f"{f(fps_best)} / 目标 {f(want, 0)}  最慢块 {f(fps_worst)}",
             "bad" if fps_best is not None and want and fps_best < 0.6 * float(want)
             else "warn" if fps_best is not None and want and fps_best < 0.85 * float(want) else "ok"),
            ("解码", f"{f(avg)} ms  {f(aus, 0)} 单元/s  占用 {f(busy, 0)}%", worse(busy, 70, 90)),
            ("最差", f"{f(r.get('decode_worst_ms'))} ms", worse(r.get("decode_worst_ms"), 33, 80)),
            ("冻结", f"{f(r.get('frozen_ms') or 0, 0)} ms/s  累计 {int(self.tot.get('frozen', 0))} ms",
             worse(r.get("frozen_ms"), 200, 600)),
            ("补偿", f"{int(self.tot.get('concealed', 0))} ms  {f(r.get('concealed_pictures'), 0)} 张", "dim"),
            ("恢复", f"中位 {f(r.get('recovery_p50_ms'), 0)} 最大 {f(r.get('recovery_max_ms'), 0)} ms",
             worse(r.get("recovery_max_ms"), 500, 1500)),
            ("挂起", f"当前 {f(r.get('holds_started'), 0)} 已放弃 {int(self.tot.get('gaveup', 0))}", "dim"),
        ]
        if n:
            rx = self._rate(RX_BYTES)
            rxd = self._rate(RX_DROPS)
            out.append(("网卡", f"{f((rx or 0) * 8 / 1e6)} Mbit/s  丢 {f(rxd, 1)}/s", worse(rxd, 0.1, 2.0)))
            out.append(("内核", f"缓冲 {int(n[2]) / 1048576.0:.1f} MiB  队列 {n[1]}", "dim"))
            out.append(("链路", self._link_text(n), "dim"))
        out.append(("配置", f"{(r.get('op') or {}).get('decoder')} 画面 {r.get('canvas')}", "dim"))
        if self.simple:
            # The compact view answers "is it smooth and how much bandwidth is it using",
            # so it re-renders those two values short instead of trimming the detailed
            # rows' text, and keeps the stall warning that would otherwise be invisible.
            colour = {row[0]: row[2] for row in out}
            warn = [row for row in out if row[0] == "提醒"]
            return warn + [("帧率", f"{f(fps_best)} / {f(want, 0)}", colour.get("帧率", "fg")),
                           ("码率", f"{f(mbit)} Mbit/s", "fg")]
        return out

    @staticmethod
    def _link_text(n):
        if n[KIND] == "wifi":
            return f"{n[IFACE]} {n[TX_RATE]}/{n[RX_RATE]} MBit/s 信号 {n[SIGNAL]} dBm"
        return f"{n[IFACE]} {n[RX_RATE] or '?'} Mb/s 链路"

    def dead(self):
        """True once pippin is gone and no fresh stats arrived."""
        if self.updated and time.time() - self.updated < 6:
            return False
        if not self.updated:
            # Nothing has been written yet. That is normal for the first second of a
            # session, and with no pid to check there is nothing telling a starting
            # pippin apart from a dead one, so wait out a grace period from launch.
            return time.time() - self.started > 30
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
    """xdotool matches --name as a substring, and the toggle window is named
    "<token>-grip", so anchor the pattern; a loose search can hand back the toggle and
    the click-through shape would then be applied to the one window that needs clicks."""
    try:
        found = subprocess.run(["xdotool", "search", "--name", f"^{token}$"],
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


def gui_loop(hud, pos, alpha, explicit_simple=False):
    global LABEL_FONT
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    LABEL_FONT = _label_font()
    sys.stderr.write(f"hud: label font {LABEL_FONT}\n")

    css = Gtk.CssProvider()
    css.load_from_data((
        ".hud { background-color: rgba(8,9,14,%.2f); border: 1px solid rgba(255,255,255,0.16);"
        " border-radius: 6px; padding: 6px 9px; }"
        ".grip { background-color: rgba(8,9,14,%.2f); border: 1px solid rgba(255,255,255,0.30);"
        " border-radius: 6px; padding: 3px 6px; }" % (alpha, alpha)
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

    # The panel's input region is shaped away so it cannot steal clicks from the remote
    # desktop underneath, which also means nothing on it can be clicked. The toggle therefore
    # lives in its own small window that keeps its input region, and that window is draggable
    # so it can be moved off anything the user needs to reach.
    grip = Gtk.Window(type=Gtk.WindowType.POPUP)
    grip.set_title(f"{token}-grip")
    if visual is not None:
        grip.set_visual(visual)
    grip.set_decorated(False)
    grip.set_skip_taskbar_hint(True)
    grip.set_skip_pager_hint(True)
    grip.set_accept_focus(False)
    grip.set_keep_above(True)
    grip.set_type_hint(Gdk.WindowTypeHint.UTILITY)
    grip.set_size_request(26, 26)
    grip_lbl = Gtk.Label()
    grip_lbl.set_use_markup(True)
    grip_box = Gtk.EventBox()
    grip_box.get_style_context().add_class("grip")
    grip_box.add(grip_lbl)
    grip.add(grip_box)

    def paint_grip():
        # The arrow names what the click does, not what is showing: ▴ folds the extra rows
        # away while the panel is expanded, ▾ brings them back while it is compact.
        grip_lbl.set_markup(
            f'<span font_family="{LABEL_FONT}" foreground="{STATES["dim"]}">'
            f'{"▾" if hud.simple else "▴"}</span>')

    # Everything below works in GDK's logical pixels: monitor geometry, move(), get_size(),
    # get_position() and the root coordinates of pointer events all agree, even though the X
    # server reports twice those numbers on a 2x display. Mixing the two is how the panel
    # ends up off screen, so no window-manager number is ever used for arithmetic.
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        screen = win.get_screen()
        edge_l = edge_t = edge_r = edge_b = 0
        for i in range(screen.get_n_monitors()):
            # The work area, not the monitor geometry: the panel is override-redirect, so no
            # window manager keeps it out from under the dock, and a handle dragged into the
            # reserved strip cannot be reached again. Both come back in logical pixels.
            geo = screen.get_monitor_workarea(i)
            edge_l = min(edge_l, geo.x)
            edge_t = min(edge_t, geo.y)
            edge_r = max(edge_r, geo.x + geo.width)
            edge_b = max(edge_b, geo.y + geo.height)
    if not edge_r:
        edge_r, edge_b = 1280, 800

    state_dir = os.path.join(os.environ.get("XDG_STATE_HOME")
                             or os.path.expanduser("~/.local/state"), "pippin")
    pos_file = os.path.join(state_dir, "hud-pos")
    view_file = os.path.join(state_dir, "hud-view")

    def load_spot():
        # --pos names the handle now rather than the panel, so an older offset lands a few
        # pixels off. Without it, keep the spot the last drag left behind, else the corner.
        mx = re.fullmatch(r"([+-]\d+)([+-]\d+)", pos or "")
        if mx:
            return [float(mx.group(1)), float(mx.group(2))]
        if pos:
            sys.stderr.write(f"hud: ignoring PIPPIN_HUD_POS={pos!r} (expected +X+Y)\n")
        try:
            with open(pos_file, encoding="utf-8") as fh:
                parts = fh.read().split()[:2]
            return [float(parts[0]), float(parts[1])]
        except (OSError, ValueError, IndexError):
            return [edge_r - 38.0, edge_t + 10.0]

    spot = load_spot()

    if not explicit_simple:
        # Folding the panel is the compact entry point now, so the choice has to outlive the
        # session: making someone click the handle again after every reconnect is how the
        # separate compact launcher ended up written in the first place. Only an explicit
        # --simple/PIPPIN_HUD_SIMPLE overrides it.
        try:
            with open(view_file, encoding="utf-8") as fh:
                hud.simple = fh.read().strip() == "compact"
        except OSError:
            pass

    def save_spot():
        try:
            os.makedirs(state_dir, exist_ok=True)
            with open(pos_file, "w", encoding="utf-8") as fh:
                fh.write(f"{int(spot[0])} {int(spot[1])}\n")
        except OSError as exc:
            sys.stderr.write(f"hud: cannot remember the handle spot ({exc})\n")

    def save_view():
        try:
            os.makedirs(state_dir, exist_ok=True)
            with open(view_file, "w", encoding="utf-8") as fh:
                fh.write("compact\n" if hud.simple else "full\n")
        except OSError as exc:
            sys.stderr.write(f"hud: cannot remember the view ({exc})\n")

    def place(pw=None, ph=None):
        # Keep the handle inside the screens, then hang the panel to its left. The measured
        # widths matter: a fixed guess parks the panel wherever the last layout left it.
        gw, gh = grip.get_size()
        spot[0] = min(max(spot[0], edge_l + 2), edge_r - (gw or 26) - 2)
        spot[1] = min(max(spot[1], edge_t + 2), edge_b - (gh or 26) - 2)
        x, y = int(spot[0]), int(spot[1])
        if grip.get_position()[:2] != (x, y):
            grip.move(x, y)
        # Right after win.resize() the window still reports its old (or a 20x30 transient)
        # allocation, which would defeat the clamps below, so tick() hands over the size it
        # just asked for. A drag only needs the settled one and gets that.
        panel = pw if pw else win.get_size()[0] or 430
        tall = ph if ph else win.get_size()[1] or 354
        px = min(max(x - panel - 6, edge_l + 2), edge_r - panel - 2)
        # The handle may sit low enough that a panel hanging from its top runs off the screen,
        # so the panel gets its own vertical clamp. It then stops tracking the handle exactly,
        # which is the lesser of the two problems.
        py = min(y, max(edge_t, edge_b - tall))
        if win.get_position()[:2] != (int(px), int(py)):
            win.move(int(px), int(py))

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
        rows = hud.rows()
        width = max(len(k) for k, _, _ in rows)
        label.set_markup("\n".join(
            f'<span font_family="{LABEL_FONT}" foreground="{STATES["dim"]}">{k:>{width}}</span>'
            f'<span font_family="{FONT}" foreground="{STATES[s]}"> {v}</span>'
            for k, v, s in rows))
        # A GtkWindow grows to fit its child but never shrinks back on its own, so the
        # compact view would keep the full panel's box. Ask for the label's own request;
        # 20/14 are the .hud padding (9/6) plus its 1px border, doubled.
        nat = label.get_preferred_size()[1]
        win.resize(nat.width + 20, nat.height + 14)
        # Filling the label resizes the window, and GTK then drops the earlier move, so
        # re-assert the handle's spot on every refresh.
        place(nat.width + 20, nat.height + 14)
        if hud.dead():
            Gtk.main_quit()
            return False
        return True

    # The panel's input region is shaped away, which leaves the handle as the only part of the
    # overlay able to cover a click the remote desktop needs. Dragging it out of the way is
    # therefore the point of having one; a press and release without movement toggles the view.
    drag = []

    def on_press(_w, ev):
        if ev.button != 1:
            return False
        drag[:] = [ev.x_root, ev.y_root, spot[0], spot[1], False]
        return True

    def on_motion(_w, ev):
        if not drag:
            return False
        dx = ev.x_root - drag[0]
        dy = ev.y_root - drag[1]
        if abs(dx) + abs(dy) > 3:
            drag[4] = True
        if drag[4]:
            # Follow the pointer exactly, so a drag that reaches off-screen clamps at the
            # edge instead of losing the offset and jumping back when it returns.
            spot[0], spot[1] = drag[2] + dx, drag[3] + dy
            place()
        return True

    def on_release(_w, ev):
        if not drag:
            return False
        moved = drag[4]
        del drag[:]
        if moved:
            save_spot()
            sys.stderr.write(f"hud: handle at {int(spot[0])},{int(spot[1])}\n")
        else:
            hud.simple = not hud.simple
            save_view()
            paint_grip()
            tick()
            sys.stderr.write(f"hud: switched to the {'compact' if hud.simple else 'full'} view\n")
        return True

    grip.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                    | Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.BUTTON_MOTION_MASK)
    grip.connect("button-press-event", on_press)
    grip.connect("motion-notify-event", on_motion)
    grip.connect("button-release-event", on_release)
    win.show_all()
    grip.show_all()
    paint_grip()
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
    ap.add_argument("--pos", default=os.environ.get("PIPPIN_HUD_POS", ""),
                    help="handle corner offset, like +1230+10 (default: where it was dragged last)")
    ap.add_argument("--alpha", type=float, default=float(os.environ.get("PIPPIN_HUD_ALPHA", "0.72")))
    ap.add_argument("--simple", action="store_true",
                    help="only the frame rate and bitrate rows (the overlay otherwise reopens "
                         "in whichever view the last click left it, or PIPPIN_HUD_SIMPLE=1)")
    args = ap.parse_args()

    want_simple = args.simple or os.environ.get("PIPPIN_HUD_SIMPLE", "0") == "1"
    hud = Hud(args.stats, args.net or "", args.pid, want_simple)
    if args.text:
        # The fallback for a session with no display has no handle to click, so it stays
        # purely flag-driven rather than following a preference nobody can change here.
        text_loop(hud)
    else:
        gui_loop(hud, args.pos, max(0.2, min(1.0, args.alpha)), want_simple)


if __name__ == "__main__":
    main()
