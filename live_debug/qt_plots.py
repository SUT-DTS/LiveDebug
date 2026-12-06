"""XY Phase Portrait & real-time FFT Spectrum component views with collapsible frosted drawers."""

from __future__ import annotations

import math
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import QLineF, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .core import WatchItem, _fmt_probe_val, _fmt_y, sample_at
from .qt_theme import (
    RightDrawerController,
    choose_color_qt,
    hex_to_rgba,
    is_widget_geom_animating,
    make_themed_menu,
    mono_font,
    paint_cached_canvas_frame,
    paint_canvas_backdrop,
    prepare_canvas_frame_pix,
)


def align_xy_series(
    item_x: WatchItem,
    item_y: WatchItem,
    win_secs: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Interpolate Y onto X timestamps over their overlapping recent [tmax - win_secs, tmax] window."""
    tx = item_x.times_view()
    yx = item_x.disp_view()
    ty = item_y.times_view()
    yy = item_y.disp_view()
    if len(tx) < 2 or len(ty) < 2:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty

    t_end = min(float(tx[-1]), float(ty[-1]))
    t_start = max(float(tx[0]), float(ty[0]), t_end - max(0.05, float(win_secs)))
    if t_end <= t_start:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty

    i0 = int(np.searchsorted(tx, t_start, side="left"))
    i1 = int(np.searchsorted(tx, t_end, side="right"))
    tx_w = tx[i0:i1]
    yx_w = yx[i0:i1]
    if len(tx_w) < 2:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty

    j0 = max(0, int(np.searchsorted(ty, t_start, side="left")) - 1)
    j1 = min(len(ty), int(np.searchsorted(ty, t_end, side="right")) + 1)
    ty_w = ty[j0:j1]
    yy_w = yy[j0:j1]
    if len(ty_w) < 2:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, empty

    yy_interp = np.interp(tx_w, ty_w, yy_w)
    ok = np.isfinite(yx_w) & np.isfinite(yy_interp)
    return tx_w[ok], yx_w[ok], yy_interp[ok]


def _decimate_xy_pixels(
    px: np.ndarray,
    py: np.ndarray,
    min_step: float = 1.35,
    max_pts: int = 650,
) -> tuple[np.ndarray, np.ndarray]:
    """Collapse sub-pixel micro-steps and cap trail length while keeping the active head sharp."""
    n = len(px)
    if n <= 4:
        return px, py
    dx = np.diff(px)
    dy = np.diff(py)
    arc = np.empty(n, dtype=np.float64)
    arc[0] = 0.0
    np.cumsum(np.hypot(dx, dy), out=arc[1:])
    q = np.floor(arc * (1.0 / max(0.1, min_step)))
    keep = np.empty(n, dtype=bool)
    keep[0] = True
    keep[-1] = True
    keep[1:-1] = q[1:-1] != q[:-2]
    px_k = px[keep]
    py_k = py[keep]
    m = len(px_k)
    if m > max_pts:
        head_n = max(120, max_pts // 2)
        tail_len = m - head_n
        budget_tail = max(60, max_pts - head_n)
        step = max(2, int(np.ceil(tail_len / float(budget_tail))))
        px_k = np.concatenate((px_k[:tail_len:step], px_k[tail_len:]))
        py_k = np.concatenate((py_k[:tail_len:step], py_k[tail_len:]))
    return px_k, py_k


def _downsample_fft_bins(
    freqs: np.ndarray,
    mags: np.ndarray,
    f_lo: float,
    f_hi: float,
    target_bins: int = 800,
) -> tuple[np.ndarray, np.ndarray]:
    """Slice FFT bins to visible range [f_lo, f_hi] and max-envelope decimate to screen bins."""
    n = len(freqs)
    if n < 2:
        return freqs, mags
    i0 = max(0, int(np.searchsorted(freqs, f_lo, side="left")) - 1)
    i1 = min(n, int(np.searchsorted(freqs, f_hi, side="right")) + 1)
    if i1 - i0 < 2:
        return freqs[i0:i1], mags[i0:i1]
    sf = freqs[i0:i1]
    sm = mags[i0:i1]
    m = len(sf)
    if m <= target_bins or target_bins < 8:
        return sf, sm
    stride = max(2, int(np.ceil(m / float(target_bins))))
    usable = (m // stride) * stride
    blk_f = sf[:usable].reshape(-1, stride)
    blk_m = sm[:usable].reshape(-1, stride)
    idx = np.argmax(blk_m, axis=1)
    rows = np.arange(len(idx))
    out_f = blk_f[rows, idx]
    out_m = blk_m[rows, idx]
    if usable < m:
        rem_idx = int(np.argmax(sm[usable:]))
        out_f = np.append(out_f, sf[usable + rem_idx])
        out_m = np.append(out_m, sm[usable + rem_idx])
    return out_f, out_m


def compute_fft_spectrum(
    t_arr: np.ndarray,
    y_arr: np.ndarray,
    window_fn: str = "Hann",
    remove_dc: bool = True,
    db_scale: bool = False,
    zero_pad: int = 1,
    min_points: int = 16,
) -> tuple[np.ndarray, np.ndarray, float, float]:
    """Compute uniformly resampled single-sided FFT magnitude spectrum & dominant peak."""
    req_n = max(8, int(min_points))
    if len(t_arr) < req_n or len(t_arr) != len(y_arr):
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, 0.0, 0.0
    ok = np.isfinite(t_arr) & np.isfinite(y_arr)
    t_v = t_arr[ok]
    y_v = y_arr[ok]
    n = len(t_v)
    if n < req_n:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, 0.0, 0.0
    span = float(t_v[-1] - t_v[0])
    if span <= 1e-6:
        empty = np.empty(0, dtype=np.float64)
        return empty, empty, 0.0, 0.0

    n_grid = min(16384, max(32, n))
    t_uni = np.linspace(float(t_v[0]), float(t_v[-1]), n_grid)
    sig = np.interp(t_uni, t_v, y_v)
    if remove_dc:
        sig = sig - np.mean(sig)

    if window_fn == "Hamming":
        win = np.hamming(n_grid)
    elif window_fn == "Blackman":
        win = np.blackman(n_grid)
    elif window_fn == "矩形":
        win = np.ones(n_grid, dtype=np.float64)
    else:
        win = np.hanning(n_grid)
    w_sum = max(1e-9, float(np.sum(win)))
    pad_k = max(1, int(zero_pad))
    n_fft = max(n_grid, min(65536, n_grid * pad_k))
    spec = np.fft.rfft(sig * win, n=n_fft)
    mags = np.abs(spec) * (2.0 / w_sum)
    if len(mags) > 0:
        mags[0] *= 0.5  # DC bin has no conjugate mirror
    freqs = np.fft.rfftfreq(n_fft, d=span / max(1, n_grid - 1))

    if db_scale:
        mags = 20.0 * np.log10(np.maximum(mags, 1e-9))

    if len(freqs) > 1:
        start_k = 1 if remove_dc and len(freqs) > 1 else 0
        pk_rel = int(np.argmax(mags[start_k:])) + start_k
        pk_f = float(freqs[pk_rel])
        pk_val = float(mags[pk_rel])
    else:
        pk_f, pk_val = 0.0, 0.0
    return freqs, mags, pk_f, pk_val


def extract_significant_peaks(
    freqs: np.ndarray,
    mags: np.ndarray,
    db_scale: bool = False,
    remove_dc: bool = True,
    rel_ratio: float = 0.15,
    max_peaks: int = 6,
    min_bin_sep: int = 2,
) -> list[tuple[float, float]]:
    """Return prominent local-maximum spectral peaks sorted descending by amplitude."""
    n = len(freqs)
    if n < 3 or len(mags) != n:
        return []
    start_k = 1 if remove_dc else 0
    sub = mags[start_k:]
    if len(sub) == 0:
        return []
    g_max = float(np.max(sub))
    if not math.isfinite(g_max):
        return []
    if not db_scale and g_max <= 1e-8:
        return []
    thr = (g_max - 16.0) if db_scale else (g_max * rel_ratio)
    sep = max(2, int(min_bin_sep))

    candidates: list[tuple[int, float, float]] = []
    for idx in range(start_k, n):
        v = float(mags[idx])
        if v < thr or not math.isfinite(v):
            continue
        left_ok = (idx == start_k) or (v >= float(mags[idx - 1]))
        right_ok = (idx == n - 1) or (v > float(mags[idx + 1]))
        if left_ok and right_ok and freqs[idx] > 0.0:
            candidates.append((idx, float(freqs[idx]), v))

    candidates.sort(key=lambda item: item[2], reverse=True)
    chosen: list[tuple[int, float, float]] = []
    for idx, f, v in candidates:
        if all(abs(idx - ci) >= sep for ci, _, _ in chosen):
            chosen.append((idx, f, v))
            if len(chosen) >= max_peaks:
                break
    return [(f, v) for _, f, v in chosen]


def compute_fft_auto_range(
    peak_groups: list[list[tuple[float, float]]],
    nyq_max: float,
    db_scale: bool = False,
) -> tuple[float, float]:
    """Center prominent frequency peak(s) cleanly inside [f_lo, f_hi] within [0, nyq_max]."""
    nyq = max(1e-3, float(nyq_max))
    all_pks = [(f, v) for grp in peak_groups for f, v in grp if f > 0.0]
    if not all_pks:
        return 0.0, nyq
    g_max = max(v for _, v in all_pks)
    thr = (g_max - 16.0) if db_scale else (g_max * 0.15)
    sig_freqs = sorted(f for f, v in all_pks if v >= thr)
    if not sig_freqs:
        return 0.0, nyq

    f_lo_pk, f_hi_pk = sig_freqs[0], sig_freqs[-1]
    center = 0.5 * (f_lo_pk + f_hi_pk)
    span_pk = max(0.0, f_hi_pk - f_lo_pk)
    if span_pk > 1e-3:
        half = max(span_pk * 0.85, center * 0.25, 4.0)
    else:
        half = max(center * 0.45, 5.0)

    lo = center - half
    hi = center + half
    if lo < 0.0:
        lo = 0.0
        # Keep peak centroid nicely centered at 2*center while ensuring rightmost peak label margin
        hi = min(nyq, max(f_hi_pk + max(6.0, span_pk * 0.32), 2.0 * center))
    elif hi > nyq:
        hi = nyq
        lo = max(0.0, min(f_lo_pk - max(6.0, span_pk * 0.32), 2.0 * center - nyq))
    if hi - lo < 1e-3:
        return 0.0, nyq
    return lo, hi


class XYPlotCanvasWidget(QWidget):
    """Anti-aliased 2D XY phase-trajectory canvas."""

    def __init__(
        self,
        get_watch: Callable[[], list[WatchItem]],
        get_cfg: Callable[[], dict],
        on_fps: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__()
        self._get_watch = get_watch
        self._get_cfg = get_cfg
        self._on_fps = on_fps
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setMouseTracking(True)

        self.x_var = ""
        self.y_var = ""
        self.win_secs = 4.0
        self.equal_aspect = False
        self.lock_bounds = False
        self.xmin_c, self.xmax_c = -1.0, 1.0
        self.ymin_c, self.ymax_c = -1.0, 1.0
        self.color = "#8AB4F8"
        self.line_width = 2.0

        self._replay_active: bool = False
        self._replay_t: float | None = None
        self._frame_pix: QPixmap | None = None
        self._frame_key: tuple[int, int, float] = (0, 0, 1.0)
        self._paint_gen = 0
        self._fps_t0 = time.monotonic()
        self._fps_n = 0

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
        if paint_cached_canvas_frame(self, pw, ph, dpr):
            return
        cfg = self._get_cfg()
        anim_fast = is_widget_geom_animating(self, for_backdrop=True)
        prepare_canvas_frame_pix(self, cfg, pw, ph, dpr)
        p = QPainter(self._frame_pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
        if w < 80 or h < 80:
            p.end()
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        fg_col = QColor(cfg.get("plot_fg", "#E2E2E9"))
        muted_col = QColor(cfg.get("muted", "#C4C6D0"))
        grid_col = QColor(cfg.get("grid", "#23262F"))

        left, right, top, bot = 58, 18, 22, 30
        xw = max(10.0, float(w - left - right))
        yh = max(10.0, float(h - top - bot))

        by_name = {it.var.name: it for it in self._get_watch() if not it.var.is_struct}
        ix = by_name.get(self.x_var)
        iy = by_name.get(self.y_var)
        if ix is None or iy is None:
            p.setPen(QPen(grid_col, 1))
            p.drawRect(left, top, int(xw), int(yh))
            p.setPen(muted_col)
            p.drawText(left, top, int(xw), int(yh), Qt.AlignCenter, "右上角 ⚙ XY 从变量索引选择 X / Y 轴变量")
            p.end()
            self._paint_gen += 1
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        _t, xs, ys = align_xy_series(ix, iy, self.win_secs)
        if len(xs) < 2:
            p.setPen(QPen(grid_col, 1))
            p.drawRect(left, top, int(xw), int(yh))
            p.setPen(muted_col)
            p.drawText(left, top, int(xw), int(yh), Qt.AlignCenter, f"等待同步采样: {self.x_var} vs {self.y_var}")
            p.end()
            self._paint_gen += 1
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        if self.lock_bounds:
            xlo, xhi = self.xmin_c, self.xmax_c
            ylo, yhi = self.ymin_c, self.ymax_c
            if xhi <= xlo:
                xhi = xlo + 1.0
            if yhi <= ylo:
                yhi = ylo + 1.0
        else:
            xlo, xhi = float(xs.min()), float(xs.max())
            ylo, yhi = float(ys.min()), float(ys.max())
            if xhi - xlo < 1e-9:
                xlo, xhi = xlo - 0.5, xhi + 0.5
            if yhi - ylo < 1e-9:
                ylo, yhi = ylo - 0.5, yhi + 0.5
            xpad = (xhi - xlo) * 0.08
            ypad = (yhi - ylo) * 0.08
            xlo -= xpad; xhi += xpad
            ylo -= ypad; yhi += ypad

        if self.equal_aspect:
            xmid = 0.5 * (xlo + xhi)
            ymid = 0.5 * (ylo + yhi)
            ratio = (xhi - xlo) / max(1e-12, yhi - ylo)
            box_r = xw / max(1.0, yh)
            if ratio < box_r:
                half_x = 0.5 * (yhi - ylo) * box_r
                xlo, xhi = xmid - half_x, xmid + half_x
            else:
                half_y = 0.5 * (xhi - xlo) / box_r
                ylo, yhi = ymid - half_y, ymid + half_y

        p.setPen(QPen(grid_col, 1))
        for i in range(5):
            yy = top + yh * i / 4
            p.drawLine(QPointF(left, yy), QPointF(w - right, yy))
            xx = left + xw * i / 4
            p.drawLine(QPointF(xx, top), QPointF(xx, h - bot))
        p.drawRect(left, top, int(xw), int(yh))

        if xlo < 0 < xhi:
            xz = left + (0.0 - xlo) / (xhi - xlo) * xw
            p.setPen(QPen(grid_col, 1, Qt.DashLine))
            p.drawLine(QPointF(xz, top), QPointF(xz, h - bot))
        if ylo < 0 < yhi:
            yz = top + (yhi - 0.0) / (yhi - ylo) * yh
            p.setPen(QPen(grid_col, 1, Qt.DashLine))
            p.drawLine(QPointF(left, yz), QPointF(w - right, yz))

        axis_font = mono_font(8)
        p.setFont(axis_font)
        p.setPen(muted_col)
        yspan = yhi - ylo
        xspan = xhi - xlo
        for i in range(5):
            yv = yhi - yspan * i / 4
            p.drawText(2, int(top + yh * i / 4) - 7, left - 6, 14, Qt.AlignRight | Qt.AlignVCenter, _fmt_y(yv, yspan))
            xv = xlo + xspan * i / 4
            p.drawText(int(left + xw * i / 4) - 28, h - bot + 4, 56, 18, Qt.AlignCenter, _fmt_y(xv, xspan))

        px = left + (xs - xlo) / max(1e-12, xspan) * xw
        py = top + (yhi - ys) / max(1e-12, yspan) * yh
        px, py = _decimate_xy_pixels(px, py)

        p.save()
        p.setClipRect(left, top, int(xw), int(yh))
        base_col = QColor(self.color)
        if not base_col.isValid():
            base_col = QColor("#8AB4F8")
        # Draw trail with 4 alpha bands for directional motion clarity while batching segments
        n = len(px)
        bands = 4 if n >= 16 else 1
        step = max(1, (n - 1) // bands)
        for bi in range(bands):
            s0 = bi * step
            s1 = (bi + 1) * step + 1 if bi < bands - 1 else n
            if s1 - s0 < 2:
                continue
            bc = QColor(base_col)
            bc.setAlpha(int(65 + 190 * ((bi + 1) / bands)))
            # Cosmetic AA pen (width 0) for older fading tail avoids QStroker polygon overhead; full width on active head
            pen_w = self.line_width if bi == bands - 1 else 0.0
            p.setPen(QPen(bc, pen_w, Qt.SolidLine, Qt.FlatCap))
            xl = px[s0:s1].tolist()
            yl = py[s0:s1].tolist()
            segs = [QLineF(xl[k], yl[k], xl[k + 1], yl[k + 1]) for k in range(len(xl) - 1)]
            if segs:
                p.drawLines(segs)

        hx, hy = float(px[-1]), float(py[-1])
        glow = QColor(base_col)
        glow.setAlpha(95)
        p.setBrush(glow)
        p.setPen(Qt.NoPen)
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)
        p.setBrush(base_col)
        p.setPen(QPen(fg_col, 1.2))
        p.drawEllipse(QPointF(hx, hy), 4.0, 4.0)

        rep_txt = ""
        if self._replay_active and self._replay_t is not None:
            rxv = sample_at(ix, self._replay_t, "线性")
            ryv = sample_at(iy, self._replay_t, "线性")
            if rxv is not None and ryv is not None and math.isfinite(rxv) and math.isfinite(ryv):
                rpx = left + (rxv - xlo) / max(1e-12, xspan) * xw
                rpy = top + (yhi - ryv) / max(1e-12, yspan) * yh
                tm_col = QColor("#C084FC" if cfg.get("theme", "dark") == "dark" else "#7C3AED")
                t_glow = QColor(tm_col)
                t_glow.setAlpha(110)
                p.setBrush(t_glow)
                p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(rpx, rpy), 9.0, 9.0)
                p.setBrush(tm_col)
                p.setPen(QPen(fg_col, 1.4))
                p.drawEllipse(QPointF(rpx, rpy), 4.6, 4.6)
                rep_txt = f"⏱ T={self._replay_t:.3f}s  X={rxv:.4g}  Y={ryv:.4g}"
        p.restore()

        p.setPen(muted_col)
        hdr_txt = rep_txt or f"X: {self.x_var} ({xs[-1]:.4g})   Y: {self.y_var} ({ys[-1]:.4g})"
        p.drawText(QPointF(left + 8, top + 14), hdr_txt)
        p.end()
        self._paint_gen += 1
        sp = QPainter(self)
        sp.drawPixmap(0, 0, self._frame_pix)
        self._tick_fps()

    def _tick_fps(self) -> None:
        self._fps_n += 1
        t2 = time.monotonic()
        if t2 - self._fps_t0 >= 0.5:
            fps = int(self._fps_n / (t2 - self._fps_t0))
            self._fps_n = 0
            self._fps_t0 = t2
            if self._on_fps is not None:
                self._on_fps(fps)


class XYPlotView(QWidget):
    """XY Phase Portrait window component with collapsible right frosted drawer."""

    def __init__(
        self,
        get_watch: Callable[[], list[WatchItem]],
        get_cfg: Callable[[], dict],
        get_symbol_names: Callable[[], list[str]] | None = None,
        on_ensure_watch: Callable[[str], None] | None = None,
        on_watch_meta: Callable[[], None] | None = None,
        on_pick_var: Callable[[str, Callable[[str], None]], None] | None = None,
        on_fps: Callable[[int], None] | None = None,
        state: dict | None = None,
    ) -> None:
        super().__init__()
        self._get_watch = get_watch
        self._get_cfg = get_cfg
        self._get_symbol_names = get_symbol_names or (lambda: [])
        self._on_ensure_watch = on_ensure_watch
        self._on_watch_meta = on_watch_meta
        self._on_pick_var = on_pick_var

        self.canvas = XYPlotCanvasWidget(get_watch, get_cfg, on_fps=on_fps)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.canvas)

        self._drawer_ctl = RightDrawerController(
            self, self.canvas, get_cfg, closed_label="⚙ XY", target_width=326,
        )
        self.drawer = self._drawer_ctl.drawer
        self.toggle_btn = self._drawer_ctl.toggle_btn
        self._build_drawer()
        if isinstance(state, dict):
            self.load_state(state)
        self.apply_theme()

    def watched_names(self) -> list[str]:
        out = []
        for n in (self.canvas.x_var, self.canvas.y_var):
            if n and n not in out:
                out.append(n)
        return out

    def dump_state(self) -> dict:
        return {
            "x_var": self.canvas.x_var,
            "y_var": self.canvas.y_var,
            "win_secs": self.canvas.win_secs,
            "equal_aspect": self.canvas.equal_aspect,
            "lock_bounds": self.canvas.lock_bounds,
            "color": self.canvas.color,
            "xmin": self.canvas.xmin_c,
            "xmax": self.canvas.xmax_c,
            "ymin": self.canvas.ymin_c,
            "ymax": self.canvas.ymax_c,
        }

    def load_state(self, st: dict) -> None:
        self.canvas.x_var = str(st.get("x_var", "")).strip()
        self.canvas.y_var = str(st.get("y_var", "")).strip()
        self._sync_axis_widgets()
        self.canvas.win_secs = float(st.get("win_secs", 4.0))
        self.win_spin.setValue(self.canvas.win_secs)
        self.canvas.equal_aspect = bool(st.get("equal_aspect", False))
        self.eq_chk.setChecked(self.canvas.equal_aspect)
        self.canvas.lock_bounds = bool(st.get("lock_bounds", False))
        self.lock_chk.setChecked(self.canvas.lock_bounds)
        self.canvas.color = str(st.get("color", "#8AB4F8"))
        self.canvas.xmin_c = float(st.get("xmin", -1.0))
        self.canvas.xmax_c = float(st.get("xmax", 1.0))
        self.canvas.ymin_c = float(st.get("ymin", -1.0))
        self.canvas.ymax_c = float(st.get("ymax", 1.0))
        self._sync_col_btn()
        self.canvas.update()

    def refresh_symbol_choices(self) -> None:
        self._sync_axis_widgets()

    def set_x_var(self, name: str) -> None:
        nm = str(name or "").strip()
        self.canvas.x_var = nm
        self._sync_axis_widgets()
        if nm and self._on_ensure_watch is not None:
            self._on_ensure_watch(nm)
        if self._on_watch_meta is not None:
            self._on_watch_meta()
        self.canvas.update()

    def set_y_var(self, name: str) -> None:
        nm = str(name or "").strip()
        self.canvas.y_var = nm
        self._sync_axis_widgets()
        if nm and self._on_ensure_watch is not None:
            self._on_ensure_watch(nm)
        if self._on_watch_meta is not None:
            self._on_watch_meta()
        self.canvas.update()

    def _sync_axis_widgets(self) -> None:
        if hasattr(self, "x_edit"):
            self.x_edit.setText(self.canvas.x_var)
            self.x_edit.setToolTip(self.canvas.x_var or "未选择（点击「选择」从变量索引选取）")
            self.x_clr_btn.setEnabled(bool(self.canvas.x_var))
        if hasattr(self, "y_edit"):
            self.y_edit.setText(self.canvas.y_var)
            self.y_edit.setToolTip(self.canvas.y_var or "未选择（点击「选择」从变量索引选取）")
            self.y_clr_btn.setEnabled(bool(self.canvas.y_var))

    def _toggle_drawer(self) -> None:
        self._drawer_ctl.toggle()

    def _build_drawer(self) -> None:
        outer = QVBoxLayout(self.drawer)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)
        hdr = QHBoxLayout()
        lbl = QLabel("XY 相图配置")
        lbl.setStyleSheet("font-weight: 700; font-size: 10.5pt;")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        close_b = QPushButton("收起 ▸")
        close_b.setObjectName("ghost")
        close_b.clicked.connect(self._drawer_ctl.toggle)
        hdr.addWidget(close_b)
        outer.addLayout(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setAutoFillBackground(False)
        body = QWidget()
        body.setObjectName("fftDrawerBody")
        body.setStyleSheet("QWidget#fftDrawerBody { background: transparent; }")
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 4, 0)
        bl.setSpacing(8)

        form = QFormLayout()
        form.setSpacing(8)

        def _make_axis_row(placeholder: str, on_pick, on_clear):
            box = QWidget()
            hl = QHBoxLayout(box)
            hl.setContentsMargins(0, 0, 0, 0)
            hl.setSpacing(4)
            ed = QLineEdit()
            ed.setReadOnly(True)
            ed.setMinimumHeight(28)
            ed.setPlaceholderText(placeholder)
            pick_b = QPushButton("选择")
            pick_b.setObjectName("primary")
            pick_b.setFixedHeight(28)
            pick_b.setStyleSheet("padding: 2px 10px;")
            pick_b.setToolTip("打开变量索引搜索并选择该轴变量")
            pick_b.clicked.connect(on_pick)
            clr_b = QPushButton("✕")
            clr_b.setObjectName("ghost")
            clr_b.setFixedSize(24, 24)
            clr_b.setStyleSheet("padding: 0px;")
            clr_b.setToolTip("清除该轴变量")
            clr_b.clicked.connect(on_clear)
            hl.addWidget(ed, 1)
            hl.addWidget(pick_b)
            hl.addWidget(clr_b)
            return box, ed, pick_b, clr_b

        x_box, self.x_edit, self.x_pick_btn, self.x_clr_btn = _make_axis_row(
            "未选择（点选择）",
            lambda: self._request_pick_axis("X", self.set_x_var),
            lambda: self.set_x_var(""),
        )
        y_box, self.y_edit, self.y_pick_btn, self.y_clr_btn = _make_axis_row(
            "未选择（点选择）",
            lambda: self._request_pick_axis("Y", self.set_y_var),
            lambda: self.set_y_var(""),
        )
        form.addRow("X 轴变量", x_box)
        form.addRow("Y 轴变量", y_box)

        self.win_spin = QDoubleSpinBox()
        self.win_spin.setRange(0.2, 600.0)
        self.win_spin.setValue(4.0)
        self.win_spin.setSuffix(" s")
        self.win_spin.valueChanged.connect(self._on_cfg_changed)
        form.addRow("轨迹时长", self.win_spin)

        self.eq_chk = QCheckBox("等比例 (1:1)")
        self.eq_chk.toggled.connect(self._on_cfg_changed)
        form.addRow("比例", self.eq_chk)

        self.lock_chk = QCheckBox("锁定坐标范围")
        self.lock_chk.toggled.connect(self._on_cfg_changed)
        form.addRow("范围", self.lock_chk)

        self.xlo_e, self.xhi_e = QLineEdit("-1"), QLineEdit("1")
        self.ylo_e, self.yhi_e = QLineEdit("-1"), QLineEdit("1")
        for ed in (self.xlo_e, self.xhi_e, self.ylo_e, self.yhi_e):
            ed.setFixedWidth(56)
            ed.returnPressed.connect(self._on_bounds_edited)
        xr = QHBoxLayout(); xr.addWidget(self.xlo_e); xr.addWidget(QLabel("~")); xr.addWidget(self.xhi_e); xr.addStretch(1)
        yr = QHBoxLayout(); yr.addWidget(self.ylo_e); yr.addWidget(QLabel("~")); yr.addWidget(self.yhi_e); yr.addStretch(1)
        xw_box, yw_box = QWidget(), QWidget()
        xw_box.setLayout(xr); yw_box.setLayout(yr)
        form.addRow("X 范围", xw_box)
        form.addRow("Y 范围", yw_box)

        self.col_btn = QPushButton("轨迹颜色")
        self.col_btn.clicked.connect(self._pick_color)
        form.addRow("颜色", self.col_btn)

        bl.addLayout(form)
        bl.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.refresh_symbol_choices()
        self._sync_col_btn()

    def _sync_col_btn(self) -> None:
        self.col_btn.setStyleSheet(f"border-left: 6px solid {self.canvas.color};")

    def _pick_color(self) -> None:
        c = choose_color_qt(self.window(), self.canvas.color, "XY 相图轨迹颜色")
        if c:
            self.canvas.color = c
            self._sync_col_btn()
            self.canvas.update()

    def _request_pick_axis(self, axis: str, cb: Callable[[str], None]) -> None:
        if self._on_pick_var is not None:
            self._on_pick_var(axis, cb)

    def _on_cfg_changed(self) -> None:
        self.canvas.win_secs = float(self.win_spin.value())
        self.canvas.equal_aspect = self.eq_chk.isChecked()
        self.canvas.lock_bounds = self.lock_chk.isChecked()
        self.canvas.update()

    def _on_bounds_edited(self) -> None:
        try:
            self.canvas.xmin_c = float(self.xlo_e.text())
            self.canvas.xmax_c = float(self.xhi_e.text())
            self.canvas.ymin_c = float(self.ylo_e.text())
            self.canvas.ymax_c = float(self.yhi_e.text())
        except ValueError:
            return
        self.canvas.lock_bounds = True
        self.lock_chk.setChecked(True)
        self.canvas.update()

    def set_replay_state(self, active: bool, t: float | None) -> None:
        self.canvas._replay_active = bool(active and t is not None)
        self.canvas._replay_t = float(t) if (active and t is not None) else None
        self.canvas.update()

    def apply_theme(self) -> None:
        self.canvas.setAttribute(Qt.WA_OpaquePaintEvent, int(self._get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.canvas._frame_pix = None
        self.canvas._frame_key = (0, 0, 1.0)
        self.canvas._paint_gen += 1
        self._drawer_ctl.sync_theme()
        self.canvas.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._drawer_ctl.on_resize()


class FFTCanvasWidget(QWidget):
    """Real-time multi-channel FFT magnitude spectrum canvas."""

    def __init__(
        self,
        get_watch: Callable[[], list[WatchItem]],
        get_cfg: Callable[[], dict],
        on_fps: Callable[[int], None] | None = None,
    ) -> None:
        super().__init__()
        self._get_watch = get_watch
        self._get_cfg = get_cfg
        self._on_fps = on_fps
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setMouseTracking(True)

        self.selected_vars: list[str] = []
        self.win_secs = 2.0
        self.window_fn = "Hann"
        self.db_scale = False
        self.remove_dc = True
        self.show_peaks = True
        self.freq_mode = "自动居中"  # 自动居中 / 全频段 / 手动范围
        self.fmin_custom = 0.0
        self.fmax_custom = 125.0
        self.on_freq_range_changed: Callable[[str, float, float], None] | None = None

        self._hover_x: float | None = None
        self._drag: tuple[float, float, float] | None = None
        self._last_nyq: float = 125.0
        self._view_freq: tuple[float, float, int, int, int, int, float, float] | None = None
        self._frame_pix: QPixmap | None = None
        self._frame_key: tuple[int, int, float] = (0, 0, 1.0)
        self._fft_cache: dict[str, tuple[tuple, np.ndarray, np.ndarray, list[tuple[float, float]]]] = {}
        self._paint_gen = 0
        self._fps_t0 = time.monotonic()
        self._fps_n = 0

    def reset_view(self) -> None:
        """Clear cached spectra and transient interaction state on rerun or clear."""
        self._fft_cache.clear()
        self._view_freq = None
        self._drag = None
        self._hover_x = None
        self.update()

    def reset_freq_range(self) -> None:
        self.freq_mode = "全频段"
        self.fmin_custom = 0.0
        self.fmax_custom = self._last_nyq
        if self.on_freq_range_changed is not None:
            self.on_freq_range_changed(self.freq_mode, self.fmin_custom, self.fmax_custom)
        self.update()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._view_freq is not None:
            f_lo, f_hi, left, _top, xw, *_ = self._view_freq
            if xw > 1:
                self._drag = (float(event.position().x()), f_lo, f_hi)
                self.setCursor(Qt.ClosedHandCursor)
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._drag is not None:
            self._drag = None
            self.unsetCursor()
            return
        super().mouseReleaseEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        x = float(event.position().x())
        self._hover_x = x
        if self._drag is not None and self._view_freq is not None:
            x0, lo0, hi0 = self._drag
            span = max(0.5, hi0 - lo0)
            xw = max(1, self._view_freq[4])
            df = (x - x0) / float(xw) * span
            nyq = max(span, self._last_nyq)
            nlo = max(0.0, min(nyq - span, lo0 - df))
            nhi = nlo + span
            self.freq_mode = "手动范围"
            self.fmin_custom = nlo
            self.fmax_custom = nhi
            if self.on_freq_range_changed is not None:
                self.on_freq_range_changed(self.freq_mode, nlo, nhi)
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover_x = None
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self._view_freq is None:
            return
        f_lo, f_hi, left, _top, xw, *_ = self._view_freq
        span = max(0.5, f_hi - f_lo)
        factor = 0.8 if event.angleDelta().y() > 0 else 1.25
        nyq = max(span, self._last_nyq)
        new_span = max(1.0, min(nyq, span * factor))
        frac = max(0.0, min(1.0, (float(event.position().x()) - left) / max(1.0, float(xw))))
        f_cur = f_lo + frac * span
        nlo = max(0.0, min(nyq - new_span, f_cur - frac * new_span))
        nhi = nlo + new_span
        self.freq_mode = "手动范围"
        self.fmin_custom = nlo
        self.fmax_custom = nhi
        if self.on_freq_range_changed is not None:
            self.on_freq_range_changed(self.freq_mode, nlo, nhi)
        self.update()

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        cfg = self._get_cfg()
        menu = make_themed_menu(self, cfg)
        for m in ("自动居中", "全频段", "手动范围"):
            act = menu.addAction(
                f"频率范围: {m}",
                lambda _chk=False, mode=m: self._switch_freq_mode_from_menu(mode),
            )
            act.setCheckable(True)
            act.setChecked(self.freq_mode == m)
        menu.addSeparator()
        menu.addAction("重置全频段", self.reset_freq_range)
        menu.exec(event.globalPos())

    def _switch_freq_mode_from_menu(self, mode: str) -> None:
        self.freq_mode = mode
        if self.on_freq_range_changed is not None:
            self.on_freq_range_changed(mode, self.fmin_custom, self.fmax_custom)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
        if paint_cached_canvas_frame(self, pw, ph, dpr):
            return
        cfg = self._get_cfg()
        anim_fast = is_widget_geom_animating(self, for_backdrop=True)
        prepare_canvas_frame_pix(self, cfg, pw, ph, dpr)
        p = QPainter(self._frame_pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
        if w < 80 or h < 80:
            p.end()
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        fg_col = QColor(cfg.get("plot_fg", "#E2E2E9"))
        muted_col = QColor(cfg.get("muted", "#C4C6D0"))
        grid_col = QColor(cfg.get("grid", "#23262F"))
        left, right, top, bot = 56, 18, 24, 30
        xw = max(10.0, float(w - left - right))
        yh = max(10.0, float(h - top - bot))

        all_items = [it for it in self._get_watch() if it.visible and not it.var.is_struct]
        if self.selected_vars:
            wanted = set(self.selected_vars)
            items = [it for it in all_items if it.var.name in wanted]
        else:
            items = []

        spectra: list[tuple[WatchItem, np.ndarray, np.ndarray, list[tuple[float, float]]]] = []
        if len(self._fft_cache) > 64:
            self._fft_cache.clear()
        for it in items:
            ts = it.times_view()
            ys = it.disp_view()
            if len(ts) < 16:
                continue
            ckey = (
                len(ts),
                float(ts[-1]),
                round(self.win_secs, 4),
                self.window_fn,
                self.remove_dc,
                self.db_scale,
                bool(it.normalized),
            )
            cached = self._fft_cache.get(it.var.name)
            if cached is not None and cached[0] == ckey:
                _ck, freqs, mags, pks = cached
            else:
                t_hi = float(ts[-1])
                t_lo = t_hi - max(0.1, self.win_secs)
                i0 = int(np.searchsorted(ts, t_lo, side="left"))
                freqs, mags, _pk_f, _pk_val = compute_fft_spectrum(
                    ts[i0:], ys[i0:], self.window_fn, self.remove_dc, self.db_scale,
                )
                if len(freqs) >= 2:
                    pks = extract_significant_peaks(freqs, mags, self.db_scale, self.remove_dc)
                    self._fft_cache[it.var.name] = (ckey, freqs, mags, pks)
                else:
                    continue
            if len(freqs) >= 2:
                spectra.append((it, freqs, mags, pks))

        if not spectra:
            p.setPen(QPen(grid_col, 1))
            p.drawRect(left, top, int(xw), int(yh))
            p.setPen(muted_col)
            hint = "右上角 ⚙ 频谱 添加变量并开始采样 (≥16 点)" if items else "右上角 ⚙ 频谱 「+ 添加变量」选择分析信号"
            p.drawText(left, top, int(xw), int(yh), Qt.AlignCenter, hint)
            p.end()
            self._paint_gen += 1
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        nyq_max = max(float(sp[1][-1]) for sp in spectra)
        if nyq_max <= 1e-6:
            nyq_max = 1.0
        self._last_nyq = nyq_max

        if self.freq_mode == "手动范围":
            f_lo = max(0.0, min(self.fmin_custom, nyq_max - 0.1))
            f_hi = max(f_lo + 0.1, min(self.fmax_custom, nyq_max))
        elif self.freq_mode == "自动居中":
            f_lo, f_hi = compute_fft_auto_range([sp[3] for sp in spectra], nyq_max, self.db_scale)
        else:
            f_lo, f_hi = 0.0, nyq_max
        f_span = max(1e-4, f_hi - f_lo)

        ymin = ymax = None
        for _it, freqs, mags, _pks in spectra:
            mask = (freqs >= f_lo) & (freqs <= f_hi)
            sub_m = mags[mask] if np.any(mask) else mags
            cur_min, cur_max = float(sub_m.min()), float(sub_m.max())
            ymin = cur_min if ymin is None else min(ymin, cur_min)
            ymax = cur_max if ymax is None else max(ymax, cur_max)
        if ymin is None or ymax is None:
            ymin, ymax = 0.0, 1.0
        if not self.db_scale:
            ymin = min(0.0, ymin)
        if ymax - ymin < 1e-9:
            ymax = ymin + 1.0
        ypad = (ymax - ymin) * 0.12
        ymax += ypad
        if self.db_scale:
            ymin -= ypad * 0.5
        self._view_freq = (f_lo, f_hi, left, top, int(xw), int(yh), ymin, ymax)

        p.setPen(QPen(grid_col, 1))
        for i in range(5):
            yy = top + yh * i / 4
            p.drawLine(QPointF(left, yy), QPointF(w - right, yy))
        for i in range(6):
            xx = left + xw * i / 5
            p.drawLine(QPointF(xx, top), QPointF(xx, h - bot))
        p.drawRect(left, top, int(xw), int(yh))

        axis_font = mono_font(8)
        p.setFont(axis_font)
        p.setPen(muted_col)
        yspan = ymax - ymin
        for i in range(5):
            yv = ymax - yspan * i / 4
            p.drawText(2, int(top + yh * i / 4) - 7, left - 6, 14, Qt.AlignRight | Qt.AlignVCenter, _fmt_y(yv, yspan))
        for i in range(6):
            fv = f_lo + f_span * i / 5
            ftxt = f"{fv:.1f}Hz" if f_span < 80.0 else f"{fv:.0f}Hz"
            p.drawText(int(left + xw * i / 5) - 30, h - bot + 4, 60, 18, Qt.AlignCenter, ftxt)

        p.save()
        p.setClipRect(left, top, int(xw), int(yh))
        lw = float(cfg.get("wave_line_width", 1.8))
        placed_labels: list[tuple[float, float]] = []
        target_bins = max(240, int(xw))
        for it, freqs, mags, pks in spectra:
            col = QColor(it.color)
            p.setPen(QPen(col, lw, Qt.SolidLine, Qt.FlatCap))
            df_f, df_m = _downsample_fft_bins(freqs, mags, f_lo, f_hi, target_bins=target_bins)
            px_l = (left + (df_f - f_lo) / f_span * xw).tolist()
            py_l = (top + (ymax - df_m) / yspan * yh).tolist()
            segs = [
                QLineF(px_l[k], py_l[k], px_l[k + 1], py_l[k + 1])
                for k in range(len(px_l) - 1)
            ]
            if segs:
                p.drawLines(segs)
            if self.show_peaks and pks:
                unit = "dB" if self.db_scale else ""
                for pk_f, pk_val in pks:
                    if not (f_lo <= pk_f <= f_hi):
                        continue
                    pkx = left + (pk_f - f_lo) / f_span * xw
                    pky = top + (ymax - pk_val) / yspan * yh
                    p.setBrush(col)
                    p.setPen(Qt.NoPen)
                    p.drawEllipse(QPointF(pkx, pky), 3.4, 3.4)
                    # Simple vertical stagger when nearby peak labels collide
                    tx = min(w - right - 96, max(float(left + 4), pkx + 5))
                    ty = max(top + 14, pky - 4)
                    for ox, oy in placed_labels:
                        if abs(tx - ox) < 78 and abs(ty - oy) < 14:
                            ty = min(top + yh - 6, oy + 14)
                    placed_labels.append((tx, ty))
                    p.setPen(col)
                    p.drawText(QPointF(tx, ty), f"{pk_f:.1f}Hz ({pk_val:.2g}{unit})")
        p.restore()

        if self._hover_x is not None and left <= self._hover_x <= w - right:
            hx = float(self._hover_x)
            hf = f_lo + (hx - left) / max(1.0, xw) * f_span
            p.setPen(QPen(muted_col, 1.0, Qt.DashLine))
            p.drawLine(QPointF(hx, top), QPointF(hx, h - bot))
            p.setPen(fg_col)
            p.drawText(QPointF(min(w - right - 95, hx + 6), top + 14), f"f = {hf:.2f} Hz")

        p.end()
        self._paint_gen += 1
        sp = QPainter(self)
        sp.drawPixmap(0, 0, self._frame_pix)
        self._tick_fps()

    def _tick_fps(self) -> None:
        self._fps_n += 1
        t2 = time.monotonic()
        if t2 - self._fps_t0 >= 0.5:
            fps = int(self._fps_n / (t2 - self._fps_t0))
            self._fps_n = 0
            self._fps_t0 = t2
            if self._on_fps is not None:
                self._on_fps(fps)


class FFTView(QWidget):
    """Real-time FFT Spectrum window component with collapsible frosted drawer."""

    def __init__(
        self,
        get_watch: Callable[[], list[WatchItem]],
        get_cfg: Callable[[], dict],
        on_pick_add: Callable[[Callable[[str], None]], None] | None = None,
        on_watch_meta: Callable[[], None] | None = None,
        on_ensure_watch: Callable[[str], None] | None = None,
        on_fps: Callable[[int], None] | None = None,
        state: dict | None = None,
    ) -> None:
        super().__init__()
        self._get_watch = get_watch
        self._get_cfg = get_cfg
        self._on_pick_add = on_pick_add
        self._on_watch_meta = on_watch_meta
        self._on_ensure_watch = on_ensure_watch

        self.canvas = FFTCanvasWidget(get_watch, get_cfg, on_fps=on_fps)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.canvas)

        self._drawer_ctl = RightDrawerController(
            self, self.canvas, get_cfg, closed_label="⚙ 频谱", target_width=320,
        )
        self.drawer = self._drawer_ctl.drawer
        self.toggle_btn = self._drawer_ctl.toggle_btn
        self.canvas.on_freq_range_changed = self._sync_freq_controls
        self._build_drawer()
        if isinstance(state, dict):
            self.load_state(state)
        self.apply_theme()

    def watched_names(self) -> list[str]:
        return list(self.canvas.selected_vars)

    def dump_state(self) -> dict:
        return {
            "vars": list(self.canvas.selected_vars),
            "win_secs": self.canvas.win_secs,
            "window_fn": self.canvas.window_fn,
            "db_scale": self.canvas.db_scale,
            "remove_dc": self.canvas.remove_dc,
            "show_peaks": self.canvas.show_peaks,
            "freq_mode": self.canvas.freq_mode,
            "fmin": float(self.canvas.fmin_custom),
            "fmax": float(self.canvas.fmax_custom),
        }

    def load_state(self, st: dict) -> None:
        vlist = st.get("vars")
        if isinstance(vlist, list):
            self.canvas.selected_vars = [str(v) for v in vlist if v]
        self.canvas.win_secs = float(st.get("win_secs", 2.0))
        self.win_spin.setValue(self.canvas.win_secs)
        self.canvas.window_fn = str(st.get("window_fn", "Hann"))
        self.win_fn_cb.setCurrentText(self.canvas.window_fn)
        self.canvas.db_scale = bool(st.get("db_scale", False))
        self.db_chk.setChecked(self.canvas.db_scale)
        self.canvas.remove_dc = bool(st.get("remove_dc", True))
        self.dc_chk.setChecked(self.canvas.remove_dc)
        self.canvas.show_peaks = bool(st.get("show_peaks", True))
        self.pk_chk.setChecked(self.canvas.show_peaks)
        fm = str(st.get("freq_mode", "自动居中"))
        if fm not in ("自动居中", "全频段", "手动范围"):
            fm = "自动居中"
        self.canvas.freq_mode = fm
        self.canvas.fmin_custom = max(0.0, float(st.get("fmin", 0.0)))
        self.canvas.fmax_custom = max(self.canvas.fmin_custom + 0.5, float(st.get("fmax", 125.0)))
        self._sync_freq_controls(self.canvas.freq_mode, self.canvas.fmin_custom, self.canvas.fmax_custom)
        self.refresh_var_list()
        self.canvas.update()

    def add_var(self, name: str) -> None:
        if name and name not in self.canvas.selected_vars:
            self.canvas.selected_vars.append(name)
            if self._on_ensure_watch is not None:
                self._on_ensure_watch(name)
            self.refresh_var_list()
            if self._on_watch_meta is not None:
                self._on_watch_meta()
            self.canvas.update()

    def remove_var(self, name: str) -> None:
        if name in self.canvas.selected_vars:
            self.canvas.selected_vars.remove(name)
            self.refresh_var_list()
            if self._on_watch_meta is not None:
                self._on_watch_meta()
            self.canvas.update()

    def _toggle_drawer(self) -> None:
        self._drawer_ctl.toggle()

    def _build_drawer(self) -> None:
        outer = QVBoxLayout(self.drawer)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)
        hdr = QHBoxLayout()
        lbl = QLabel("FFT 频谱配置")
        lbl.setStyleSheet("font-weight: 700; font-size: 10.5pt;")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        close_b = QPushButton("收起 ▸")
        close_b.setObjectName("ghost")
        close_b.clicked.connect(self._drawer_ctl.toggle)
        hdr.addWidget(close_b)
        outer.addLayout(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setAutoFillBackground(False)
        body = QWidget()
        body.setObjectName("fftDrawerBody")
        body.setStyleSheet("QWidget#fftDrawerBody { background: transparent; }")
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 4, 0)
        bl.setSpacing(8)

        vh = QHBoxLayout()
        vh.addWidget(QLabel("窗口变量"))
        vh.addStretch(1)
        add_btn = QPushButton("+ 添加变量")
        add_btn.setObjectName("primary")
        add_btn.clicked.connect(self._request_add_var)
        vh.addWidget(add_btn)
        bl.addLayout(vh)

        self.var_list_host = QWidget()
        self.var_list_lay = QVBoxLayout(self.var_list_host)
        self.var_list_lay.setContentsMargins(0, 0, 0, 0)
        self.var_list_lay.setSpacing(4)
        self.var_list_lay.addStretch(1)
        bl.addWidget(self.var_list_host)

        form = QFormLayout()
        form.setSpacing(8)
        self._form = form
        self.freq_mode_cb = QComboBox()
        self.freq_mode_cb.addItems(["自动居中", "全频段", "手动范围"])
        self.freq_mode_cb.setToolTip("自动将单个或多个显著频率高点居中显示")
        self.freq_mode_cb.setMinimumHeight(28)
        self.freq_mode_cb.currentTextChanged.connect(self._on_cfg_changed)
        form.addRow("频率范围", self.freq_mode_cb)

        self.fmin_e = QLineEdit("0")
        self.fmax_e = QLineEdit("125")
        self.fmin_e.setFixedWidth(56)
        self.fmax_e.setFixedWidth(56)
        self.fmin_e.returnPressed.connect(self._on_freq_edited)
        self.fmax_e.returnPressed.connect(self._on_freq_edited)
        fr_box = QWidget()
        fr_row = QHBoxLayout(fr_box)
        fr_row.setContentsMargins(0, 0, 0, 0)
        fr_row.setSpacing(4)
        fr_row.addWidget(self.fmin_e)
        fr_row.addWidget(QLabel("~"))
        fr_row.addWidget(self.fmax_e)
        fr_row.addWidget(QLabel("Hz"))
        fr_row.addStretch(1)
        self._freq_range_box = fr_box
        form.addRow("频段起止", self._freq_range_box)

        self.win_spin = QDoubleSpinBox()
        self.win_spin.setRange(0.2, 60.0)
        self.win_spin.setValue(2.0)
        self.win_spin.setSuffix(" s")
        self.win_spin.setMinimumHeight(28)
        self.win_spin.valueChanged.connect(self._on_cfg_changed)
        form.addRow("分析窗", self.win_spin)

        self.win_fn_cb = QComboBox()
        self.win_fn_cb.addItems(["Hann", "Hamming", "矩形"])
        self.win_fn_cb.setMinimumHeight(28)
        self.win_fn_cb.currentTextChanged.connect(self._on_cfg_changed)
        form.addRow("窗函数", self.win_fn_cb)

        self.db_chk = QCheckBox("对数幅值 (dB)")
        self.db_chk.toggled.connect(self._on_cfg_changed)
        form.addRow("纵轴", self.db_chk)

        self.dc_chk = QCheckBox("去除直流偏置")
        self.dc_chk.setChecked(True)
        self.dc_chk.toggled.connect(self._on_cfg_changed)
        form.addRow("DC", self.dc_chk)

        self.pk_chk = QCheckBox("标注主频峰值")
        self.pk_chk.setChecked(True)
        self.pk_chk.toggled.connect(self._on_cfg_changed)
        form.addRow("峰值", self.pk_chk)

        rst_btn = QPushButton("重置全频段")
        rst_btn.setObjectName("ghost")
        rst_btn.clicked.connect(self.canvas.reset_freq_range)
        form.addRow("", rst_btn)

        bl.addLayout(form)
        bl.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self._sync_freq_controls(self.canvas.freq_mode, self.canvas.fmin_custom, self.canvas.fmax_custom)
        self.refresh_var_list()

    def _sync_freq_controls(self, mode: str, fmin: float, fmax: float) -> None:
        self.freq_mode_cb.blockSignals(True)
        self.freq_mode_cb.setCurrentText(mode)
        self.freq_mode_cb.blockSignals(False)
        self.fmin_e.setText(f"{fmin:.1f}".rstrip("0").rstrip("."))
        self.fmax_e.setText(f"{fmax:.1f}".rstrip("0").rstrip("."))
        is_manual = (mode == "手动范围")
        self._freq_range_box.setVisible(is_manual)
        lbl = self._form.labelForField(self._freq_range_box)
        if lbl is not None:
            lbl.setVisible(is_manual)

    def _on_freq_edited(self) -> None:
        try:
            lo = max(0.0, float(self.fmin_e.text()))
            hi = max(lo + 0.5, float(self.fmax_e.text()))
        except ValueError:
            return
        self.canvas.fmin_custom = lo
        self.canvas.fmax_custom = hi
        self.canvas.freq_mode = "手动范围"
        self._sync_freq_controls("手动范围", lo, hi)
        self.canvas.update()

    def _request_add_var(self) -> None:
        if self._on_pick_add is not None:
            self._on_pick_add(self.add_var)

    def refresh_var_list(self) -> None:
        while self.var_list_lay.count() > 1:
            it = self.var_list_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        by_name = {w.var.name: w for w in self._get_watch() if not w.var.is_struct}
        if not self.canvas.selected_vars:
            hint = QLabel("点击「+ 添加变量」选择分析信号")
            hint.setObjectName("muted")
            hint.setWordWrap(True)
            self.var_list_lay.insertWidget(0, hint)
            return
        cfg = self._get_cfg()
        eb = hex_to_rgba(cfg.get("entry_bg", "#23293A"), 120)
        for name in self.canvas.selected_vars:
            row = QWidget()
            row.setStyleSheet(f"background-color: {eb}; border-radius: 8px;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 3, 6, 3)
            rl.setSpacing(6)
            w_item = by_name.get(name)
            dot = QLabel()
            dot.setFixedSize(8, 8)
            col = w_item.color if w_item is not None else "#8AB4F8"
            dot.setStyleSheet(f"background-color: {col}; border-radius: 4px;")
            rl.addWidget(dot)
            rl.addWidget(QLabel(name), 1)
            rm = QPushButton("✕")
            rm.setObjectName("ghost")
            rm.setFixedSize(20, 20)
            rm.setStyleSheet("padding: 0px;")
            rm.clicked.connect(lambda _=False, n=name: self.remove_var(n))
            rl.addWidget(rm)
            self.var_list_lay.insertWidget(self.var_list_lay.count() - 1, row)

    def _on_cfg_changed(self) -> None:
        self.canvas.freq_mode = self.freq_mode_cb.currentText()
        is_manual = (self.canvas.freq_mode == "手动范围")
        self._freq_range_box.setVisible(is_manual)
        lbl = self._form.labelForField(self._freq_range_box)
        if lbl is not None:
            lbl.setVisible(is_manual)
        self.canvas.win_secs = float(self.win_spin.value())
        self.canvas.window_fn = self.win_fn_cb.currentText()
        self.canvas.db_scale = self.db_chk.isChecked()
        self.canvas.remove_dc = self.dc_chk.isChecked()
        self.canvas.show_peaks = self.pk_chk.isChecked()
        self.canvas.update()

    def set_replay_state(self, active: bool, t: float | None) -> None:
        self.canvas._replay_active = bool(active and t is not None)
        self.canvas._replay_t = float(t) if (active and t is not None) else None
        self.canvas.update()

    def apply_theme(self) -> None:
        self.canvas.setAttribute(Qt.WA_OpaquePaintEvent, int(self._get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.canvas._frame_pix = None
        self.canvas._frame_key = (0, 0, 1.0)
        self.canvas._paint_gen += 1
        self._drawer_ctl.sync_theme()
        self.refresh_var_list()
        self.canvas.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._drawer_ctl.on_resize()
