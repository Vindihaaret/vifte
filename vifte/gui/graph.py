"""Kurveredigering og små diagrammer (Cairo)."""
import math

import cairo
import gi

gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, Gtk  # noqa: E402

from .look import clamp_point, new_point  # noqa: E402

PAD_L, PAD_R, PAD_T, PAD_B = 40, 14, 12, 28


def _color(widget, name, fallback):
    ok, rgba = widget.get_style_context().lookup_color(name)
    return rgba if ok else Gdk.RGBA(*fallback)


def _scale(widget):
    """Tekstskalaen i skrivebordet («Stor tekst»), 1.0 som vanlig."""
    return max(1.0, widget.get_settings().get_property("gtk-xft-dpi") / 1024 / 96)


def _fade(color, top, bottom, strength=0.28):
    """Fyll som tones ut nedover."""
    grad = cairo.LinearGradient(0, top, 0, bottom)
    grad.add_color_stop_rgba(0, color.red, color.green, color.blue, strength)
    grad.add_color_stop_rgba(1, color.red, color.green, color.blue, 0)
    return grad


class CurveGraph(Gtk.DrawingArea):
    """Graf med punkter (temperatur, verdi). Kan redigeres med mus:
    venstreklikk legger til / drar punkt, høyreklikk fjerner punkt.
    Med tastatur: piltaster flytter det valgte punktet, Page Up/Down velger, Insert legger til, Delete fjerner."""

    def __init__(self, editable=True, height=260):
        super().__init__(**({"accessible_role": Gtk.AccessibleRole.GROUP, "focusable": True,
                             "css_classes": ["vifte-graph"]} if editable else {}))
        self.points = []
        self.x_range = (20.0, 100.0)
        self.y_range = (0.0, 100.0)
        self.x_unit, self.y_unit = "°C", "%"
        self.editable = editable
        self.selected = None
        self.marker = None        # (x, y) live posisjon
        self.on_changed = None    # kalles når redigering er ferdig
        self.on_select = None
        self.on_key = None        # kalles etter en endring fra tastaturet (opplesing)
        self.fahrenheit = False
        self._drag = None
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)
        if editable:
            click = Gtk.GestureClick(button=0)
            click.connect("pressed", self._pressed)
            self.add_controller(click)
            drag = Gtk.GestureDrag()
            drag.connect("drag-begin", self._drag_begin)
            drag.connect("drag-update", self._drag_update)
            drag.connect("drag-end", self._drag_end)
            self.add_controller(drag)
            keys = Gtk.EventControllerKey()
            keys.connect("key-pressed", self._key_pressed)
            self.add_controller(keys)

    # ---- koordinater
    def _area(self):
        w, h = self.get_width(), self.get_height()
        k = _scale(self)
        return PAD_L * k, PAD_T, max(1, w - PAD_L * k - PAD_R), max(1, h - PAD_T - PAD_B * k)

    def to_px(self, x, y):
        ax, ay, aw, ah = self._area()
        (x0, x1), (y0, y1) = self.x_range, self.y_range
        return ax + (x - x0) / (x1 - x0) * aw, ay + ah - (y - y0) / (y1 - y0) * ah

    def from_px(self, px, py):
        ax, ay, aw, ah = self._area()
        (x0, x1), (y0, y1) = self.x_range, self.y_range
        x = x0 + (px - ax) / aw * (x1 - x0)
        y = y0 + (ay + ah - py) / ah * (y1 - y0)
        return min(max(x, x0), x1), min(max(y, y0), y1)

    def _hit(self, px, py):
        for i, (x, y) in enumerate(self.points):
            qx, qy = self.to_px(x, y)
            if (qx - px) ** 2 + (qy - py) ** 2 < 100:
                return i
        return None

    # ---- tastatur og knapper
    def add_point(self):
        """Legger til et punkt ved det valgte. Returnerer False når det ikke er plass."""
        self.points.sort()
        point = new_point(self.points, self.selected, self.x_range, self.y_range[1])
        if point is None:
            return False
        self.points.append(point)
        self.points.sort()
        self.selected = self.points.index(point)
        self._changed()
        self.queue_draw()
        return True

    def remove_point(self, i):
        """Fjerner punkt i og velger naboen. Det siste punktet kan ikke fjernes."""
        if len(self.points) <= 1 or not 0 <= i < len(self.points):
            return False
        del self.points[i]
        self.selected = min(i, len(self.points) - 1)
        self._changed()
        self.queue_draw()
        return True

    def _key_pressed(self, _c, keyval, _code, state):
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK | Gdk.ModifierType.SHIFT_MASK):
            return False
        key = (Gdk.keyval_name(keyval) or "").replace("KP_", "")
        step = max(1, round((self.y_range[1] - self.y_range[0]) / 100))   # 1 %, eller 1/100 av maks RPM
        moves = {"Left": (-1, 0), "Right": (1, 0), "Up": (0, step), "Down": (0, -step)}
        if key == "Insert":
            self.add_point()
        elif key not in moves and key not in ("Page_Up", "Page_Down", "Delete"):
            return False
        elif self.points:
            i = self.selected if self.selected is not None and self.selected < len(self.points) else 0
            if key == "Delete":
                self.remove_point(i)
            elif key in moves:
                dx, dy = moves[key]
                x, y = self.points[i]
                x = min(max(x + dx, self.x_range[0]), self.x_range[1])
                self.selected = i
                new = clamp_point(self.points, i, x, y + dy, self.y_range[1])
                if new != tuple(self.points[i]):
                    self.points[i] = new
                    self._changed()
            else:
                if self.selected is not None:
                    i = min(max(i + (1 if key == "Page_Down" else -1), 0), len(self.points) - 1)
                self.selected = i
                if self.on_select:
                    self.on_select(i)
        self.queue_draw()
        if self.on_key:
            self.on_key()
        return True

    # ---- mus
    def _pressed(self, gesture, n, px, py):
        button = gesture.get_current_button()
        i = self._hit(px, py)
        if button == 3 and i is not None and len(self.points) > 1:
            del self.points[i]
            self.selected = None
            self._changed()
        elif button == 1 and i is None:
            x, y = self.from_px(px, py)
            self.points.append((round(x), round(y)))
            self.points.sort()
            self.selected = self.points.index((round(x), round(y)))
            self._changed()
        elif button == 1:
            self.selected = i
            if self.on_select:
                self.on_select(i)
        self.queue_draw()

    def _drag_begin(self, g, px, py):
        self._drag = self._hit(px, py)
        self._start = (px, py)

    def _drag_update(self, g, dx, dy):
        if self._drag is None:
            return
        x, y = self.from_px(self._start[0] + dx, self._start[1] + dy)
        x, y = round(x), round(y)
        # hold rekkefølgen: et punkt kan ikke passere naboene
        i = self._drag
        if i > 0:
            x = max(x, self.points[i - 1][0])
        if i < len(self.points) - 1:
            x = min(x, self.points[i + 1][0])
        self.points[i] = (x, y)
        self.selected = i
        if self.on_select:
            self.on_select(i)
        self.queue_draw()

    def _drag_end(self, g, dx, dy):
        if self._drag is not None and (abs(dx) > 1 or abs(dy) > 1):
            self._changed()
        self._drag = None

    def _changed(self):
        if self.on_changed:
            self.on_changed(self.points)
        if self.on_select:
            self.on_select(self.selected)

    # ---- tegning
    def _fmt_x(self, x):
        if self.x_unit == "°C" and self.fahrenheit:
            return f"{x * 9 / 5 + 32:.0f}°F"
        return f"{x:.0f}{self.x_unit}"

    def _draw(self, area, cr, w, h):
        fg = _color(self, "window_fg_color", (0.9, 0.9, 0.9, 1))
        accent = _color(self, "accent_bg_color", (0.2, 0.5, 0.9, 1))
        ax, ay, aw, ah = self._area()
        (x0, x1), (y0, y1) = self.x_range, self.y_range
        cr.set_line_width(1)
        cr.select_font_face("Sans")
        k = _scale(self)
        cr.set_font_size((11 if self.get_height() > 150 else 9.5) * k)
        # rutenett
        def nice(span):
            raw = span / 6
            mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
            return next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
        for val in _ticks(x0, x1, nice(x1 - x0)):
            px, _ = self.to_px(val, y0)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
            cr.move_to(px, ay)
            cr.line_to(px, ay + ah)
            cr.stroke()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
            t = self._fmt_x(val)
            ext = cr.text_extents(t)
            cr.move_to(min(px - ext.width / 2, w - ext.width - 1), ay + ah + 16 * k)
            cr.show_text(t)
        for val in _ticks(y0, y1, nice(y1 - y0)):
            _, py = self.to_px(x0, val)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
            cr.move_to(ax, py)
            cr.line_to(ax + aw, py)
            cr.stroke()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
            t = f"{val:.0f}{self.y_unit}" if self.y_unit == "%" else f"{val:.0f}"
            ext = cr.text_extents(t)
            cr.move_to(ax - ext.width - 5, py + 4)
            cr.show_text(t)
        if not self.points:
            return
        # kurve (flat før første og etter siste punkt)
        cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
        cr.set_line_width(2.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        pts = sorted(self.points)
        cr.move_to(*self.to_px(x0, pts[0][1]))
        for x, y in pts:
            cr.line_to(*self.to_px(min(max(x, x0), x1), y))
        cr.line_to(*self.to_px(x1, pts[-1][1]))
        cr.stroke_preserve()
        cr.line_to(*self.to_px(x1, y0))
        cr.line_to(*self.to_px(x0, y0))
        cr.close_path()
        cr.set_source(_fade(accent, ay, ay + ah))
        cr.fill()
        if self.editable:
            for i, (x, y) in enumerate(self.points):
                px, py = self.to_px(x, y)
                cr.arc(px, py, 6 if i == self.selected else 4.5, 0, 2 * math.pi)
                cr.set_source_rgba(1, 1, 1, 1) if i == self.selected else cr.set_source_rgba(
                    accent.red, accent.green, accent.blue, 1)
                cr.fill_preserve()
                cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
                cr.set_line_width(2)
                cr.stroke()
        if self.marker and self.marker[0] is not None:
            mx, my = self.marker
            px, _ = self.to_px(min(max(mx, x0), x1), y0)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.3)
            cr.set_line_width(1)
            cr.set_dash([4, 3])
            cr.move_to(px, ay)
            cr.line_to(px, ay + ah)
            cr.stroke()
            cr.set_dash([])
            if my is not None:
                _, py = self.to_px(x0, min(max(my, y0), y1))
                cr.arc(px, py, 5.5, 0, 2 * math.pi)
                cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
                cr.fill_preserve()
                cr.set_source_rgba(1, 1, 1, 0.9)
                cr.set_line_width(2)
                cr.stroke()


def _ticks(lo, hi, step):
    v = math.ceil(lo / step) * step
    out = []
    while v <= hi + 1e-9:
        out.append(v)
        v += step
    return out


class Sparkline(Gtk.DrawingArea):
    """Liten historikkgraf for et sensorkort. Hull (None) tegnes som brudd i linjen.
    color: identitetsfargen «cpu», «gpu» eller «neutral» (fargetokens vifte_* i look.py)."""

    def __init__(self, min_span=5.0, height=36, color="neutral", dot=False):
        super().__init__()
        self.values = []
        self.min_span = min_span
        self.color = color
        self.dot = dot   # prikk på siste verdi (temperaturkortene på Oversikt)
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def set_values(self, values):
        if values != self.values:
            self.values = list(values)
            self.queue_draw()

    def _draw(self, area, cr, w, h):
        vals = [v for v in self.values if v is not None]
        if len(self.values) < 2 or not vals:
            return
        lo, hi = min(vals), max(vals)
        if hi - lo < self.min_span:
            mid = (hi + lo) / 2
            lo, hi = mid - self.min_span / 2, mid + self.min_span / 2
        n = len(self.values)

        def xy(i, v):
            return i * (w - 1) / (n - 1), 2 + (h - 4) * (1 - (v - lo) / (hi - lo))

        accent = _color(self, f"vifte_{self.color}", (0.5, 0.5, 0.55, 1))
        # del opp i sammenhengende biter
        runs, cur = [], []
        for i, v in enumerate(self.values):
            if v is None:
                if cur:
                    runs.append(cur)
                cur = []
            else:
                cur.append(xy(i, v))
        if cur:
            runs.append(cur)
        for run in runs:
            cr.move_to(run[0][0], h)
            for x, y in run:
                cr.line_to(x, y)
            cr.line_to(run[-1][0], h)
            cr.close_path()
            cr.set_source(_fade(accent, 0, h))
            cr.fill()
            cr.move_to(*run[0])
            for x, y in run[1:]:
                cr.line_to(x, y)
            if len(run) == 1:
                cr.line_to(run[0][0] + 1, run[0][1])
            cr.set_source_rgba(accent.red, accent.green, accent.blue, 1)
            cr.set_line_width(2)
            cr.set_line_join(cairo.LINE_JOIN_ROUND)
            cr.stroke()
        if self.dot and self.values[-1] is not None:
            _end_dot(cr, *xy(n - 1, self.values[-1]), accent, 3)


def _end_dot(cr, x, y, color, r):
    cr.arc(x, y, r, 0, 2 * math.pi)
    cr.set_source_rgba(color.red, color.green, color.blue, 1)
    cr.fill()


class HistoryGraph(Gtk.DrawingArea):
    """Stor temperaturgraf på Oversikt: flere linjer over de siste minuttene, stiplet nødlinje.
    Verdiene er i °C; fmt_y lager aksetekstene (f.eks. i °F)."""

    PAD_L, PAD_R, PAD_T, PAD_B = 46, 10, 8, 26

    def __init__(self, height=180):
        super().__init__()
        self.t = []
        self.series = []          # [(fargetoken, verdier)]
        self.limit = None         # nødtemperatur, eller None
        self.minutes = 30         # hvor langt tilbake grafen viser
        self.fmt_y = lambda v: f"{v:.0f} °C"
        self.x_labels = ["−30 min", "−20 min", "−10 min", "0"]
        self.set_content_height(height)
        self.set_hexpand(True)
        self.set_draw_func(self._draw)

    def set_data(self, t, series, limit=None):
        self.t, self.series, self.limit = list(t), list(series), limit
        self.queue_draw()

    def _draw(self, area, cr, w, h):
        fg = _color(self, "window_fg_color", (0.9, 0.9, 0.9, 1))
        k = _scale(self)
        ax, ay = self.PAD_L * k, self.PAD_T
        aw, ah = max(1, w - ax - self.PAD_R), max(1, h - self.PAD_T - self.PAD_B * k)
        cr.select_font_face("Sans")
        cr.set_font_size(11 * k)
        end = self.t[-1] if self.t else 0
        start = end - self.minutes * 60
        keep = [i for i, t in enumerate(self.t) if t >= start]
        vals = [v for _c, s in self.series for i in keep if i < len(s) and (v := s[i]) is not None]
        # hele tiere med litt luft over og under, minst 30 °C høy
        lo = math.floor((min(vals) - 2) / 10) * 10 if vals else 30
        hi = math.ceil((max(vals) + 2) / 10) * 10 if vals else 60
        hi = max(hi, lo + 30)

        def px(t, v):
            return ax + (t - start) / (end - start or 1) * aw, ay + ah - (v - lo) / (hi - lo) * ah

        # rutenett og akser
        cr.set_line_width(1)
        for v in range(int(lo), int(hi) + 1, 10):
            _x, y = px(start, v)
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
            cr.move_to(ax, round(y) + 0.5)
            cr.line_to(ax + aw, round(y) + 0.5)
            cr.stroke()
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
            text = self.fmt_y(v)
            cr.move_to(ax - cr.text_extents(text).width - 8, y + 4)
            cr.show_text(text)
        for i, text in enumerate(self.x_labels):
            x = ax + i * aw / (len(self.x_labels) - 1)
            if 0 < i < len(self.x_labels) - 1:
                cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.08)
                cr.set_dash([3, 4])
                cr.move_to(round(x) + 0.5, ay)
                cr.line_to(round(x) + 0.5, ay + ah)
                cr.stroke()
                cr.set_dash([])
            ext = cr.text_extents(text)
            tx = ax if i == 0 else ax + aw - ext.width if i == len(self.x_labels) - 1 else x - ext.width / 2
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.6)
            cr.move_to(tx, ay + ah + 18 * k)
            cr.show_text(text)
        if self.limit is not None and lo <= self.limit <= hi:
            red = _color(self, "vifte_emergency_line", (0.88, 0.1, 0.14, 1))
            _x, y = px(start, self.limit)
            cr.set_source_rgba(red.red, red.green, red.blue, 0.9)
            cr.set_dash([5, 4])
            cr.move_to(ax, y)
            cr.line_to(ax + aw, y)
            cr.stroke()
            cr.set_dash([])
        # linjene, i sammenhengende biter (hull = None)
        for token, series in self.series:
            color = _color(self, f"vifte_{token}", (0.5, 0.5, 0.55, 1))
            runs, cur = [], []
            for i in keep:
                v = series[i] if i < len(series) else None
                if v is None:
                    if cur:
                        runs.append(cur)
                    cur = []
                else:
                    cur.append(px(self.t[i], v))
            if cur:
                runs.append(cur)
            for run in runs:
                cr.move_to(run[0][0], ay + ah)
                for x, y in run:
                    cr.line_to(x, y)
                cr.line_to(run[-1][0], ay + ah)
                cr.close_path()
                cr.set_source(_fade(color, ay, ay + ah, 0.22))
                cr.fill()
                cr.move_to(*run[0])
                for x, y in run[1:]:
                    cr.line_to(x, y)
                cr.set_source_rgba(color.red, color.green, color.blue, 1)
                cr.set_line_width(2)
                cr.set_line_join(cairo.LINE_JOIN_ROUND)
                cr.stroke()
            if keep and keep[-1] < len(series) and series[keep[-1]] is not None:
                _end_dot(cr, *px(self.t[keep[-1]], series[keep[-1]]), color, 3.5)


class MiniCurve(Gtk.DrawingArea):
    """Liten tegning av kurveformen i kurvelisten. points: [(temp, verdi)] eller tom (ingen tegning)."""

    def __init__(self, width=56, height=28):
        super().__init__()
        self.points = []
        self.x_range = (20.0, 100.0)
        self.y_range = (0.0, 100.0)
        self.active = False   # valgt rad: aksentfarge
        self.set_content_width(width)
        self.set_content_height(height)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)

    def _draw(self, area, cr, w, h):
        if not self.points:
            return
        (x0, x1), (y0, y1) = self.x_range, self.y_range

        def xy(x, y):
            return ((min(max(x, x0), x1) - x0) / ((x1 - x0) or 1) * (w - 2) + 1,
                    h - 2 - (min(max(y, y0), y1) - y0) / ((y1 - y0) or 1) * (h - 4))
        color = _color(self, "accent_color" if self.active else "vifte_sub", (0.6, 0.6, 0.65, 1))
        pts = sorted(self.points)
        cr.move_to(*xy(x0, pts[0][1]))
        for x, y in pts:
            cr.line_to(*xy(x, y))
        cr.line_to(*xy(x1, pts[-1][1]))
        cr.set_source_rgba(color.red, color.green, color.blue, 1)
        cr.set_line_width(2)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.stroke()
