"""Full-screen PySide6 QPainter waveform canvas with peak envelope, smooth lines & crosshair."""

from __future__ import annotations

import math
import time
from typing import Callable

import numpy as np
from PySide6.QtCore import QLineF, QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetricsF,
    QImage,
    QOffscreenSurface,
    QOpenGLContext,
    QPainter,
    QPen,
    QPixmap,
    QSurfaceFormat,
    QVector2D,
)
from PySide6.QtOpenGL import (
    QOpenGLBuffer,
    QOpenGLFramebufferObject,
    QOpenGLFramebufferObjectFormat,
    QOpenGLShader,
    QOpenGLShaderProgram,
    QOpenGLVertexArrayObject,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .core import (
    FIT_METHODS,
    WatchItem,
    _fmt_probe_val,
    _fmt_y,
    compute_interval_stats,
    decimate_watch_item,
    default_ui_font_family,
    fmt_dt_interval,
    sample_at,
)
from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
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


class _GLWaveRenderer:
    """Offscreen 4x-MSAA OpenGL 3.3 Core instanced renderer for multi-channel waveforms."""

    _VS = """#version 330 core
    layout(location = 0) in vec4 a_seg;
    layout(location = 1) in vec4 a_col_type;
    uniform vec2 u_size;
    out vec3 v_col;
    out vec2 v_uv;
    void main() {
        const vec2 QUAD[6] = vec2[6](
            vec2(-1.0, -1.0),
            vec2( 1.0, -1.0),
            vec2( 1.0,  1.0),
            vec2(-1.0, -1.0),
            vec2( 1.0,  1.0),
            vec2(-1.0,  1.0)
        );
        vec2 c = QUAD[gl_VertexID];
        vec2 pos;
        if (a_col_type.w < 0.0) {
            float rd = -a_col_type.w;
            pos = a_seg.xy + c * rd;
            v_uv = c;
        } else {
            float hw = a_col_type.w;
            vec2 d = a_seg.zw - a_seg.xy;
            float len = length(d);
            vec2 dir = (len > 1e-6) ? (d / len) : vec2(1.0, 0.0);
            vec2 nrm = vec2(-dir.y, dir.x);
            vec2 end_p = (c.x < 0.0) ? a_seg.xy : a_seg.zw;
            pos = end_p + dir * (c.x * hw) + nrm * (c.y * hw);
            v_uv = vec2(0.0);
        }
        vec2 ndc = (pos / u_size) * 2.0 - 1.0;
        gl_Position = vec4(ndc, 0.0, 1.0);
        v_col = a_col_type.rgb;
    }"""

    _FS = """#version 330 core
    in vec3 v_col;
    in vec2 v_uv;
    out vec4 frag;
    void main() {
        float d2 = dot(v_uv, v_uv);
        float a = (d2 > 0.0001) ? clamp((1.0 - sqrt(d2)) * 4.0, 0.0, 1.0) : 1.0;
        if (a <= 0.0) discard;
        frag = vec4(v_col * a, a);
    }"""

    def __init__(self) -> None:
        self._ready: bool | None = None
        self._ctx: QOpenGLContext | None = None
        self._ef = None
        self._surf: QOffscreenSurface | None = None
        self._prog: QOpenGLShaderProgram | None = None
        self._fbo: QOpenGLFramebufferObject | None = None
        self._fbo_w = 0
        self._fbo_h = 0
        self._vao: QOpenGLVertexArrayObject | None = None
        self._vbo: QOpenGLBuffer | None = None
        self._vbo_cap = 0
        self._u_size_loc = -1
        self._col_cache: dict[str, tuple[float, float, float]] = {}

    def _make_fbo(self, w: int, h: int) -> QOpenGLFramebufferObject | None:
        fmt = QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QOpenGLFramebufferObject.NoAttachment)
        fmt.setSamples(4)
        fbo = QOpenGLFramebufferObject(w, h, fmt)
        if not fbo.isValid():
            fmt.setSamples(0)
            fbo = QOpenGLFramebufferObject(w, h, fmt)
        return fbo

    def _ensure_init(self) -> bool:
        if self._ready is not None:
            return self._ready
        try:
            ctx = None
            surf = None
            ef = None
            for prof in (QSurfaceFormat.CoreProfile, QSurfaceFormat.CompatibilityProfile):
                fmt = QSurfaceFormat()
                fmt.setVersion(3, 3)
                fmt.setProfile(prof)
                c = QOpenGLContext()
                c.setFormat(fmt)
                if not c.create():
                    continue
                s = QOffscreenSurface()
                s.setFormat(c.format())
                s.create()
                if not s.isValid() or not c.makeCurrent(s):
                    continue
                extra = c.extraFunctions()
                if extra is not None and hasattr(extra, "glDrawArraysInstanced") and hasattr(extra, "glVertexAttribDivisor"):
                    ctx, surf, ef = c, s, extra
                    break
            if ctx is None or surf is None or ef is None:
                self._ready = False
                return False
            try:
                prog = QOpenGLShaderProgram()
                if (
                    not prog.addShaderFromSourceCode(QOpenGLShader.Vertex, self._VS)
                    or not prog.addShaderFromSourceCode(QOpenGLShader.Fragment, self._FS)
                    or not prog.link()
                ):
                    self._ready = False
                    return False
                fbo = self._make_fbo(256, 256)
                if fbo is None or not fbo.isValid():
                    self._ready = False
                    return False
                vao = QOpenGLVertexArrayObject()
                vao.create()
                vao.bind()
                vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
                vbo.create()
                vbo.bind()
                prog.enableAttributeArray(0)
                prog.setAttributeBuffer(0, 0x1406, 0, 4, 32)
                ef.glVertexAttribDivisor(0, 1)
                prog.enableAttributeArray(1)
                prog.setAttributeBuffer(1, 0x1406, 16, 4, 32)
                ef.glVertexAttribDivisor(1, 1)
                vao.release()

                self._ctx = ctx
                self._ef = ef
                self._surf = surf
                self._prog = prog
                self._fbo = fbo
                self._fbo_w, self._fbo_h = 256, 256
                self._vao = vao
                self._vbo = vbo
                self._vbo_cap = 0
                self._u_size_loc = prog.uniformLocation("u_size")
                self._ready = True
                return True
            finally:
                ctx.doneCurrent()
        except Exception:  # noqa: BLE001
            self._ready = False
            return False

    def _color_rgb(self, color: str) -> tuple[float, float, float]:
        rgb = self._col_cache.get(color)
        if rgb is None:
            qc = QColor(color)
            rgb = (float(qc.redF()), float(qc.greenF()), float(qc.blueF()))
            self._col_cache[color] = rgb
        return rgb

    def build_instances(
        self,
        series: list[tuple[str, str, str, np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
        render_style: str,
        lo: float,
        inv_t: float,
        ymax: float,
        inv_y: float,
        xw: float,
        line_w: float,
        y_off: float = 0.0,
    ) -> np.ndarray | None:
        x_max = max(0.0, xw - 1.0)
        chunks: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, tuple[float, float, float], float]] = []
        hw_base = max(0.5, 0.5 * float(line_w))
        hw_dense_v = min(hw_base, 0.5)

        if render_style == "散点":
            w_scatter = -(float(max(1.5, line_w)) + 0.5)
            for _key, _label, color, t_arr, _mn, _mx, ls_arr in series:
                if len(t_arr) == 0:
                    continue
                px = np.clip((t_arr - lo) * inv_t, 0.0, x_max)
                py = y_off + (ymax - ls_arr) * inv_y
                chunks.append((px, py, px, py, self._color_rgb(color), w_scatter))
        else:
            for _key, _label, color, t_arr, mn_arr, mx_arr, ls_arr in series:
                n_pts = len(t_arr)
                if n_pts == 0:
                    continue
                crgb = self._color_rgb(color)
                px = np.clip((t_arr - lo) * inv_t, 0.0, x_max)
                yl = y_off + (ymax - ls_arr) * inv_y
                if n_pts == 1:
                    chunks.append((px[:1] - 2.0, yl[:1], px[:1] + 2.0, yl[:1], crgb, hw_base))
                    continue
                if render_style == "折线":
                    chunks.append((px[:-1], yl[:-1], px[1:], yl[1:], crgb, hw_base))
                else:
                    ymn = y_off + (ymax - mn_arr) * inv_y
                    ymx = y_off + (ymax - mx_arr) * inv_y
                    dense_step = n_pts >= 400 and float(px[-1] - px[0]) <= float(n_pts) * 2.2
                    hw_v = hw_dense_v if dense_step else hw_base
                    if abs(float(ymx[0] - ymn[0])) > 0.5:
                        chunks.append((px[:1], ymn[:1], px[:1], ymx[:1], crgb, hw_v))
                    dx_mask = (px[1:] - px[:-1]) > 0.2
                    if dx_mask.any():
                        hx0 = px[:-1][dx_mask]
                        hy0 = yl[:-1][dx_mask]
                        hx1 = px[1:][dx_mask]
                        chunks.append((hx0, hy0, hx1, hy0, crgb, hw_base))
                    lo_y = np.minimum(np.minimum(ymn[1:], ymx[1:]), np.minimum(yl[:-1], yl[1:]))
                    hi_y = np.maximum(np.maximum(ymn[1:], ymx[1:]), np.maximum(yl[:-1], yl[1:]))
                    vy_mask = (hi_y - lo_y) > 0.2
                    if vy_mask.any():
                        vx = px[1:][vy_mask]
                        chunks.append((vx, lo_y[vy_mask], vx, hi_y[vy_mask], crgb, hw_v))

        total = sum(len(ax) for ax, *_ in chunks)
        if total == 0:
            return None
        out = np.empty((total, 8), dtype=np.float32)
        pos = 0
        for ax, ay, bx, by, (r, g, b), hw_c in chunks:
            n = len(ax)
            end = pos + n
            out[pos:end, 0] = ax
            out[pos:end, 1] = ay
            out[pos:end, 2] = bx
            out[pos:end, 3] = by
            out[pos:end, 4] = r
            out[pos:end, 5] = g
            out[pos:end, 6] = b
            out[pos:end, 7] = hw_c
            pos = end
        finite = np.isfinite(out[:, :4])
        if not finite.all():
            out = np.ascontiguousarray(out[finite.all(axis=1)])
        return out if len(out) > 0 else None

    def render_subplot_batches(
        self,
        batches: list[tuple[int, int, list, float, float, float]],
        render_style: str,
        lo: float,
        inv_t: float,
        xw: float,
        rw: int,
        rh: int,
        lw: float,
        lh: float,
        line_w: float,
    ) -> QImage | None:
        """Render 1-4 scissored subplot batches inside a single 4x-MSAA FBO readback."""
        if not batches or not self._ensure_init():
            return None
        built: list[tuple[int, int, np.ndarray]] = []
        for sy0, sy1, series, ymax, inv_y, y_off in batches:
            if not series or sy1 <= sy0:
                continue
            inst = self.build_instances(
                series, render_style, lo, inv_t, ymax, inv_y, xw, line_w, y_off=y_off,
            )
            if inst is not None and len(inst) > 0:
                built.append((sy0, sy1 - sy0, inst))
        if not built:
            return None
        assert (
            self._ctx is not None
            and self._ef is not None
            and self._surf is not None
            and self._prog is not None
            and self._vao is not None
            and self._vbo is not None
        )
        if not self._ctx.makeCurrent(self._surf):
            return None
        try:
            need_w = max(64, ((rw + 15) // 16) * 16)
            need_h = max(64, ((rh + 15) // 16) * 16)
            if (
                self._fbo is None
                or rw > self._fbo_w
                or rh > self._fbo_h
                or self._fbo_w > need_w + 128
                or self._fbo_h > need_h + 128
            ):
                self._fbo = self._make_fbo(need_w, need_h)
                if self._fbo is None or not self._fbo.isValid():
                    return None
                self._fbo_w, self._fbo_h = need_w, need_h

            self._fbo.bind()
            gl = self._ctx.functions()
            gl.glViewport(0, 0, rw, rh)
            gl.glEnable(0x0C11)  # GL_SCISSOR_TEST
            gl.glScissor(0, 0, rw, rh)
            gl.glDisable(0x0B71)  # GL_DEPTH_TEST
            gl.glDisable(0x0B44)  # GL_CULL_FACE
            gl.glEnable(0x0BE2)  # GL_BLEND
            gl.glBlendFunc(0x0001, 0x0303)  # GL_ONE, GL_ONE_MINUS_SRC_ALPHA
            gl.glClearColor(0.0, 0.0, 0.0, 0.0)
            gl.glClear(0x4000)  # GL_COLOR_BUFFER_BIT

            self._prog.bind()
            self._prog.setUniformValue(self._u_size_loc, QVector2D(float(lw), float(lh)))
            self._vao.bind()
            self._vbo.bind()
            for sy0, sh_px, inst in built:
                gl.glScissor(0, sy0, rw, sh_px)
                raw = inst.tobytes()
                nbytes = len(raw)
                if nbytes > self._vbo_cap:
                    alloc_bytes = max(nbytes, self._vbo_cap * 2, 65536)
                    self._vbo.allocate(alloc_bytes)
                    self._vbo_cap = alloc_bytes
                self._vbo.write(0, raw, nbytes)
                self._ef.glDrawArraysInstanced(0x0004, 0, 6, int(len(inst)))
            self._vbo.release()
            self._vao.release()
            self._prog.release()

            gl.glDisable(0x0BE2)
            gl.glDisable(0x0C11)
            img = self._fbo.toImage(False)
            self._fbo.release()
            return img
        except Exception:  # noqa: BLE001
            return None
        finally:
            self._ctx.doneCurrent()

    def render_series(
        self,
        series: list[tuple[str, str, str, np.ndarray, np.ndarray, np.ndarray, np.ndarray]],
        render_style: str,
        lo: float,
        inv_t: float,
        ymax: float,
        inv_y: float,
        xw: float,
        rw: int,
        rh: int,
        lw: float,
        lh: float,
        line_w: float,
    ) -> QImage | None:
        return self.render_subplot_batches(
            [(0, rh, series, ymax, inv_y, 0.0)],
            render_style, lo, inv_t, xw, rw, rh, lw, lh, line_w,
        )

    def cleanup(self) -> None:
        if self._ctx is not None and self._surf is not None and self._ctx.makeCurrent(self._surf):
            try:
                if self._vbo is not None:
                    self._vbo.destroy()
                if self._vao is not None:
                    self._vao.destroy()
                self._vbo = None
                self._vao = None
                self._vbo_cap = 0
                self._fbo = None
                self._prog = None
            finally:
                self._ctx.doneCurrent()
        self._ready = False


def _normalize_decimated(
    it: WatchItem,
    mn_arr: np.ndarray,
    mx_arr: np.ndarray,
    ls_arr: np.ndarray,
    wlo: float,
    whi: float,
    yscale_mode: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, tuple[float, float]]:
    """Map one decimated channel into [0.0, 1.0] while returning its raw bounds."""
    if yscale_mode == "全局Y" and it._yinit:
        c_lo, c_hi = float(it._ylo), float(it._yhi)
    else:
        c_lo, c_hi = float(wlo), float(whi)
    span = c_hi - c_lo
    if not np.isfinite(span) or span <= 1e-12:
        flat = np.full_like(ls_arr, 0.5)
        return flat, flat, flat, (c_lo, c_hi)
    inv_s = 1.0 / span
    return (mn_arr - c_lo) * inv_s, (mx_arr - c_lo) * inv_s, (ls_arr - c_lo) * inv_s, (c_lo, c_hi)


class WaveCanvasWidget(QWidget):
    """High-FPS anti-aliased multi-subplot waveform canvas with 0-1 normalization & crosshair."""

    def __init__(self, get_watch: Callable[[], list[WatchItem]], get_cfg: Callable[[], dict],
                 on_fps: Callable[[int], None] | None = None,
                 on_watch_meta: Callable[[], None] | None = None) -> None:
        super().__init__()
        self._get_watch = get_watch
        self._get_cfg = get_cfg
        self._on_fps = on_fps
        self._on_watch_meta = on_watch_meta
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.setFocusPolicy(Qt.ClickFocus)
        self.setMouseTracking(True)

        cfg = get_cfg()
        self.display_hz = float(cfg.get("default_wave_hz", 200))
        self.win_secs = 2.0
        self.fit_width = False
        self.render_style = str(cfg.get("wave_style", "阶跃"))  # 阶跃 / 折线 / 散点
        self.yscale_mode = "当前Y"  # 当前Y / 全局Y / 锁定Y
        self.ymin_custom = -1.0
        self.ymax_custom = 1.0
        self.subplot_count = max(1, min(4, int(cfg.get("wave_subplots", 1))))
        self.force_normalize = bool(cfg.get("wave_normalize", False))
        self.selected_vars: list[str] | None = None
        self.channel_subplot: dict[str, int] = {}
        self.channel_norm: dict[str, bool] = {}
        self.on_subplot_count_changed: Callable[[int], None] | None = None
        self.on_channel_meta_changed: Callable[[], None] | None = None
        self.on_cursor_stats: Callable[[dict | None], None] | None = None
        self.on_replay_seek: Callable[[float], None] | None = None

        self._pan_off = 0.0
        self._hover_x: float | None = None
        self._markers: list[float] = []
        self._cursor_a: float | None = None
        self._cursor_b: float | None = None
        self._drag_marker_role: str | None = None
        self._marker_badges: list[tuple[int, QRectF, float, str]] = []
        self._replay_active: bool = False
        self._replay_t: float | None = None
        self._replay_hit_x: float | None = None
        self._replay_badge_rect: QRectF | None = None
        self._dragging_replay: bool = False
        self._fit_overlays: dict[str, dict] = {}
        self._last_stats_emit_t: float = 0.0
        self._drag: tuple[float, float] | None = None
        self._view: tuple[float, float, float, int, int, int, int] | None = None
        self._panes: list[tuple[int, float, float, float, float]] = []
        self._frame_pix: QPixmap | None = None
        self._frame_key: tuple[int, int, float] = (0, 0, 1.0)
        self._explicit_dirty: bool = True
        self._grid_base_pix: QPixmap | None = None
        self._grid_base_key: tuple | None = None
        self._font_axis = mono_font(8)
        self._fm_axis = QFontMetricsF(self._font_axis)
        self._font_badge: tuple[str, QFont] | None = None
        self._font_cal = mono_font(8, QFont.Bold)
        self._fm_cal = QFontMetricsF(self._font_cal)
        self._font_fit = mono_font(8, QFont.Bold)
        self._fm_fit = QFontMetricsF(self._font_fit)
        self._font_time = mono_font(8, QFont.Normal)
        self._font_time_bold = mono_font(8, QFont.Bold)
        self._fm_time = QFontMetricsF(self._font_time)
        self._fm_time_bold = QFontMetricsF(self._font_time_bold)
        self._font_val = mono_font(9, QFont.Bold)
        self._fm_val = QFontMetricsF(self._font_val)
        self._paint_gen: int = 0
        self._fps_t0 = time.monotonic()
        self._fps_n = 0
        self._gl = _GLWaveRenderer()

    def _filtered_items(self, visible_only: bool = True, with_data: bool = True) -> list[WatchItem]:
        all_items = [it for it in self._get_watch() if not it.var.is_struct]
        if self.selected_vars is not None:
            by_name = {it.var.name: it for it in all_items}
            ordered: list[WatchItem] = []
            seen: set[str] = set()
            for vn in self.selected_vars:
                if vn in seen or vn not in by_name:
                    continue
                seen.add(vn)
                ordered.append(by_name[vn])
            all_items = ordered
        out: list[WatchItem] = []
        for it in all_items:
            if visible_only and not it.visible:
                continue
            if with_data and not (it.sample_count > 0 or it._arch):
                continue
            out.append(it)
        return out

    def _var_subplot(self, it: WatchItem) -> int:
        k_sub = max(1, min(4, int(self.subplot_count)))
        if k_sub == 1:
            return 0
        if it.var.name in self.channel_subplot:
            sp = int(self.channel_subplot[it.var.name])
        elif self.selected_vars is not None:
            sp = 0
        else:
            sp = int(it.subplot_idx)
        return max(0, min(k_sub - 1, sp))

    def _var_norm(self, it: WatchItem) -> bool:
        if self.force_normalize:
            return True
        if it.var.name in self.channel_norm:
            return bool(self.channel_norm[it.var.name])
        return False if self.selected_vars is not None else bool(it.normalized)

    def _pane_at_y(self, y: float) -> int:
        for idx, st, sh, _lo, _hi in self._panes:
            if st <= y <= st + sh:
                return idx
        return 0

    def _emit_meta_changed(self) -> None:
        if self.on_channel_meta_changed is not None:
            self.on_channel_meta_changed()
        if self._on_watch_meta is not None:
            self._on_watch_meta()

    def set_replay_state(
        self,
        active: bool,
        t: float | None,
        ensure_visible: bool = False,
    ) -> None:
        """Update Time Machine cursor timestamp and optionally scroll viewport into view."""
        self._replay_active = bool(active and t is not None)
        self._replay_t = float(t) if (active and t is not None) else None
        if not self._replay_active:
            self._replay_hit_x = None
            self._replay_badge_rect = None
            self._dragging_replay = False
        elif ensure_visible and not self.fit_width and self._replay_t is not None:
            items = self._filtered_items(visible_only=True, with_data=True)
            if items:
                tmax = max(
                    (float(it.times_view()[-1]) if it.sample_count > 0 else float(it._arch[-1][0]))
                    for it in items
                )
                tmin = min(
                    (float(it._arch[0][0]) if it._arch else (float(it.times_view()[0]) if it.sample_count > 0 else 0.0))
                    for it in items
                )
                win = max(0.2, self.win_secs)
                maxpan = max(0.0, (tmax - tmin) - win)
                cur_hi = tmax - min(self._pan_off, maxpan)
                cur_lo = cur_hi - win
                rt = self._replay_t
                if rt < cur_lo + 0.04 * win or rt > cur_hi - 0.04 * win:
                    target_hi = rt + 0.5 * win
                    self._pan_off = max(0.0, min(maxpan, tmax - target_hi))
        self.update()

    def _hit_replay(self, pos: QPointF) -> bool:
        if not self._replay_active:
            return False
        if self._replay_badge_rect is not None and self._replay_badge_rect.adjusted(-4.0, -3.0, 4.0, 4.0).contains(pos):
            return True
        if self._replay_hit_x is not None and abs(float(pos.x()) - self._replay_hit_x) <= 8.0:
            return True
        return False

    def _set_subplot_count_internal(self, count: int) -> None:
        c = max(1, min(4, int(count)))
        if c == self.subplot_count:
            return
        self.subplot_count = c
        self._get_cfg()["wave_subplots"] = c
        if callable(self.on_subplot_count_changed):
            self.on_subplot_count_changed(c)
        self.update()

    def add_subplot(self) -> None:
        if self.subplot_count < 4:
            self._set_subplot_count_internal(self.subplot_count + 1)

    def remove_subplot(self, pane_idx: int | None = None) -> None:
        if self.subplot_count <= 1:
            return
        old_k = self.subplot_count
        new_k = old_k - 1
        if pane_idx is not None and 0 <= pane_idx < old_k:
            for it in self._filtered_items(visible_only=False, with_data=False):
                sp = self._var_subplot(it) if old_k > 1 else 0
                if sp == pane_idx:
                    nxt = max(0, min(new_k - 1, sp - 1 if sp > 0 else 0))
                elif sp > pane_idx:
                    nxt = sp - 1
                else:
                    nxt = sp
                self.channel_subplot[it.var.name] = nxt
                if self.selected_vars is None:
                    it.subplot_idx = nxt
            self._emit_meta_changed()
        self._set_subplot_count_internal(new_k)

    def assign_var_subplot(self, var_name: str, pane_idx: int) -> None:
        it = next((w for w in self._get_watch() if w.var.name == var_name), None)
        if it is None:
            return
        sp = max(0, min(3, int(pane_idx)))
        self.channel_subplot[var_name] = sp
        if self.selected_vars is None:
            it.subplot_idx = sp
        self._emit_meta_changed()
        self.update()

    def set_var_normalized(self, var_name: str, normalized: bool) -> None:
        val = bool(normalized)
        self.channel_norm[var_name] = val
        if self.selected_vars is None:
            it = next((w for w in self._get_watch() if w.var.name == var_name), None)
            if it is not None:
                it.normalized = val
        self._emit_meta_changed()
        self.update()

    def distribute_subplots(self) -> None:
        k_sub = max(1, min(4, int(self.subplot_count)))
        items = self._filtered_items(visible_only=False, with_data=False)
        for idx, it in enumerate(items):
            sp = idx % k_sub
            self.channel_subplot[it.var.name] = sp
            if self.selected_vars is None:
                it.subplot_idx = sp
        self._emit_meta_changed()
        self.update()

    def reset_subplots(self) -> None:
        for it in self._filtered_items(visible_only=False, with_data=False):
            self.channel_subplot[it.var.name] = 0
            if self.selected_vars is None:
                it.subplot_idx = 0
        self._emit_meta_changed()
        self.update()

    def cleanup(self) -> None:
        self._gl.cleanup()

    def reset_view(self) -> None:
        self._pan_off = 0.0
        self._hover_x = None
        self._markers.clear()
        self._cursor_a = None
        self._cursor_b = None
        self._drag_marker_role = None
        self._marker_badges.clear()
        self._fit_overlays.clear()
        self._view = None
        self._emit_cursor_stats(force=True)
        self.update()

    def _sync_ab_cursors(self) -> None:
        """Keep A/B cursor timestamps valid against sorted _markers."""
        if not self._markers:
            self._cursor_a = None
            self._cursor_b = None
            return
        if len(self._markers) == 1:
            self._cursor_a = self._markers[0]
            self._cursor_b = None
            return

        def _match(target: float | None) -> float | None:
            if target is None:
                return None
            for tm in self._markers:
                if abs(tm - target) <= 1e-12:
                    return tm
            return None

        ma = _match(self._cursor_a)
        mb = _match(self._cursor_b)
        if ma is None:
            ma = next((m for m in self._markers if mb is None or abs(m - mb) > 1e-12), self._markers[0])
        if mb is None or abs(mb - ma) <= 1e-12:
            mb = next((m for m in self._markers if abs(m - ma) > 1e-12), None)
        self._cursor_a = ma
        self._cursor_b = mb

    def ab_pair(self) -> tuple[float, float] | None:
        if self._cursor_a is not None and self._cursor_b is not None:
            return self._cursor_a, self._cursor_b
        return None

    def _marker_role(self, idx: int, tm: float) -> str:
        if self._cursor_a is not None and abs(tm - self._cursor_a) <= 1e-12:
            return "A"
        if self._cursor_b is not None and abs(tm - self._cursor_b) <= 1e-12:
            return "B"
        return f"M{idx + 1}"

    def add_marker(self, tm: float) -> None:
        t_val = float(tm)
        self._markers.append(t_val)
        self._markers.sort()
        self._sync_ab_cursors()
        self._emit_cursor_stats(force=True)
        self.update()

    def remove_marker(self, idx: int) -> None:
        if 0 <= idx < len(self._markers):
            self._markers.pop(idx)
            self._sync_ab_cursors()
            self._emit_cursor_stats(force=True)
            self.update()

    def clear_markers(self) -> None:
        self._markers.clear()
        self._cursor_a = None
        self._cursor_b = None
        self._drag_marker_role = None
        self._marker_badges.clear()
        self._fit_overlays.clear()
        self._emit_cursor_stats(force=True)
        self.update()

    def set_fit_overlay(self, var_name: str, fit_res: dict) -> None:
        """Overlay a fitted time-domain curve onto the waveform canvas."""
        if not fit_res.get("ok"):
            return
        self._fit_overlays[var_name] = {
            "name": var_name,
            "t_grid": fit_res["t_grid"],
            "y_grid": fit_res["y_grid"],
            "formula": str(fit_res.get("formula_t", "")),
            "r2": float(fit_res.get("r2", 0.0)),
            "label": str(fit_res.get("method_label", "拟合")),
        }
        self.update()

    def clear_fit_overlays(self, var_name: str | None = None) -> None:
        if var_name is None:
            self._fit_overlays.clear()
        else:
            self._fit_overlays.pop(var_name, None)
        self.update()

    def set_marker_role(self, idx: int, role: str) -> None:
        if not (0 <= idx < len(self._markers)):
            return
        tm = self._markers[idx]
        if role == "A":
            if self._cursor_b is not None and abs(tm - self._cursor_b) <= 1e-12:
                self._cursor_b = self._cursor_a
            self._cursor_a = tm
        elif role == "B":
            if self._cursor_a is not None and abs(tm - self._cursor_a) <= 1e-12:
                self._cursor_a = self._cursor_b
            self._cursor_b = tm
        self._sync_ab_cursors()
        self._emit_cursor_stats(force=True)
        self.update()

    def swap_ab_cursors(self) -> None:
        if self._cursor_a is not None and self._cursor_b is not None:
            self._cursor_a, self._cursor_b = self._cursor_b, self._cursor_a
            self._emit_cursor_stats(force=True)
            self.update()

    def place_default_ab(self) -> None:
        """Place A and B cursors at 25% and 75% of visible signal span inside the current window."""
        items = self._filtered_items(visible_only=True, with_data=True)
        d_lo = d_hi = None
        if items:
            d_hi = max((float(it.times_view()[-1]) if it.sample_count > 0 else float(it._arch[-1][0])) for it in items)
            d_lo = min(
                (float(it._arch[0][0]) if it._arch else (float(it.times_view()[0]) if it.sample_count > 0 else 0.0))
                for it in items
            )
        if self._view is not None:
            v_lo, v_hi = float(self._view[0]), float(self._view[1])
            if d_lo is not None and d_hi is not None:
                eff_lo = max(v_lo, d_lo)
                eff_hi = min(v_hi, d_hi)
                if eff_hi > eff_lo + 1e-4:
                    lo, hi = eff_lo, eff_hi
                else:
                    lo, hi = v_lo, v_hi
            else:
                lo, hi = v_lo, v_hi
        elif d_lo is not None and d_hi is not None:
            hi = d_hi
            lo = max(d_lo, hi - max(0.2, self.win_secs))
        else:
            lo, hi = 0.0, max(0.2, self.win_secs)
        span = max(1e-4, hi - lo)
        self._markers = [lo + 0.25 * span, lo + 0.75 * span]
        self._cursor_a = self._markers[0]
        self._cursor_b = self._markers[1]
        self._emit_cursor_stats(force=True)
        self.update()

    def measure_ab_snapshot(self, items: list[WatchItem] | None = None) -> dict | None:
        """Compute A/B cursor header delta & per-channel interval metrics."""
        pair = self.ab_pair()
        if pair is None:
            return None
        t_a, t_b = pair
        dt_sec = t_b - t_a
        dt_str, freq_str = fmt_dt_interval(dt_sec)
        if items is None:
            items = self._filtered_items(visible_only=True, with_data=True)
        rows: list[dict] = []
        for it in items:
            st = compute_interval_stats(it, t_a, t_b, self.render_style)
            if st is None:
                continue
            rows.append({
                "name": it.var.name,
                "color": it.color,
                **st,
            })
        return {
            "t_a": t_a,
            "t_b": t_b,
            "dt": dt_sec,
            "dt_str": dt_str,
            "freq_str": freq_str,
            "rows": rows,
        }

    def _emit_cursor_stats(self, items: list[WatchItem] | None = None, force: bool = False) -> None:
        if self.on_cursor_stats is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_stats_emit_t) < 1.0 / 15.0:
            return
        self._last_stats_emit_t = now
        self.on_cursor_stats(self.measure_ab_snapshot(items))

    def _pixel_to_time(self, x: float) -> float | None:
        if self._view is None:
            return None
        lo, hi, xw, left, right, _top, _bot = self._view
        if not (left <= x <= self.width() - right) or xw <= 1.0:
            return None
        return lo + (x - left) / xw * (hi - lo)

    def _pixel_to_time_clamped(self, x: float) -> float | None:
        if self._view is None:
            return None
        lo, hi, xw, left, right, _top, _bot = self._view
        if xw <= 1.0:
            return None
        cx = max(float(left), min(float(self.width() - right), float(x)))
        return lo + (cx - left) / xw * (hi - lo)

    def _hit_marker_badge(self, pos: QPointF) -> str | None:
        for idx, rect, _tm, role in reversed(self._marker_badges):
            if rect.adjusted(-4.0, -3.0, 4.0, 4.0).contains(pos):
                return role if role in ("A", "B") else f"idx:{idx}"
        return None

    def _find_near_marker(self, x: float, tol_px: float = 9.0) -> int:
        if self._view is None or not self._markers:
            return -1
        lo, hi, xw, left, right, _top, _bot = self._view
        span = hi - lo
        if span <= 1e-12 or xw <= 1.0:
            return -1
        best_i = -1
        best_d = tol_px + 1.0
        for i, tm in enumerate(self._markers):
            mx = left + (tm - lo) / span * xw
            d = abs(mx - x)
            if d < best_d and d <= tol_px:
                best_d = d
                best_i = i
        return best_i

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            pos = event.position()
            if (event.modifiers() & Qt.AltModifier) or self._hit_replay(pos):
                tm = self._pixel_to_time_clamped(float(pos.x()))
                if tm is not None and self.on_replay_seek is not None:
                    self._dragging_replay = True
                    self.setCursor(Qt.SizeHorCursor)
                    self.on_replay_seek(tm)
                    return
            role = self._hit_marker_badge(pos)
            if role is None and (event.modifiers() & Qt.ShiftModifier):
                hit = self._find_near_marker(float(pos.x()), tol_px=8.0)
                if hit >= 0:
                    r = self._marker_role(hit, self._markers[hit])
                    role = r if r in ("A", "B") else f"idx:{hit}"
            if role is not None:
                self._drag_marker_role = role
                self.setCursor(Qt.SizeHorCursor)
                return
            self._drag = (event.position().x(), self._pan_off)
            self.setCursor(Qt.ClosedHandCursor)
        elif event.button() == Qt.MiddleButton:
            x = float(event.position().x())
            hit = self._find_near_marker(x)
            if hit >= 0:
                self.remove_marker(hit)
            else:
                tm = self._pixel_to_time(x)
                if tm is not None:
                    self.add_marker(tm)

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        cfg = self._get_cfg()
        menu = make_themed_menu(self, cfg)
        x = float(event.position().x())
        y = float(event.position().y())
        pane_idx = self._pane_at_y(y)
        hit = self._find_near_marker(x)
        if hit >= 0:
            if len(self._markers) >= 2:
                menu.addAction("设为标尺 A", lambda _chk=False, idx=hit: self.set_marker_role(idx, "A"))
                menu.addAction("设为标尺 B", lambda _chk=False, idx=hit: self.set_marker_role(idx, "B"))
            if self.on_replay_seek is not None:
                menu.addAction(
                    "⏱ 从此标记开始时光机回放",
                    lambda _chk=False, tm=self._markers[hit]: self.on_replay_seek(tm),
                )
            menu.addAction("删除此时间标记", lambda _chk=False, idx=hit: self.remove_marker(idx))
        else:
            tm = self._pixel_to_time(x)
            if tm is not None:
                menu.addAction("标记此处时间点 (中键)", lambda _chk=False, t=tm: self.add_marker(t))
                if self.on_replay_seek is not None:
                    menu.addAction(
                        "⏱ 从此时刻打开时光机回放",
                        lambda _chk=False, t=tm: self.on_replay_seek(t),
                    )
        menu.addAction("放置 A/B 双标尺（测量区间）", self.place_default_ab)
        if self.ab_pair() is not None:
            menu.addAction("交换标尺 A / B", self.swap_ab_cursors)
        if self._markers:
            menu.addAction(f"清除全部标记 ({len(self._markers)})", self.clear_markers)
        menu.addSeparator()
        add_act = menu.addAction(f"添加子图 ({self.subplot_count}/4)", self.add_subplot)
        add_act.setEnabled(self.subplot_count < 4)
        if self.subplot_count > 1:
            menu.addAction(f"移除当前子图 (图 {pane_idx + 1})", lambda _chk=False, idx=pane_idx: self.remove_subplot(idx))
            watches = self._filtered_items(visible_only=False, with_data=False)
            if watches:
                from .qt_theme import add_themed_submenu
                asgn = add_themed_submenu(menu, f"分配变量到 图 {pane_idx + 1}", cfg)
                for w in watches:
                    sp = self._var_subplot(w)
                    act = asgn.addAction(
                        w.var.name,
                        lambda _chk=False, vn=w.var.name, target=pane_idx: self.assign_var_subplot(vn, target),
                    )
                    act.setCheckable(True)
                    act.setChecked(sp == pane_idx)
            menu.addAction(f"将通道均分到 {self.subplot_count} 个子图", self.distribute_subplots)
            menu.addAction("全部归并到子图 1", self.reset_subplots)
        menu.addSeparator()
        norm_act = menu.addAction(
            "✓ 取消全通道归一化 (0–1)" if self.force_normalize else "全通道归一化对比 (0–1)",
            self._toggle_force_normalize,
        )
        _ = norm_act
        menu.addAction("重置视角", self.reset_view)
        menu.exec(event.globalPos())

    def _toggle_force_normalize(self) -> None:
        self.force_normalize = not self.force_normalize
        self._get_cfg()["wave_normalize"] = self.force_normalize
        if hasattr(self, "on_norm_changed") and callable(self.on_norm_changed):
            self.on_norm_changed(self.force_normalize)
        self.update()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._dragging_replay = False
            if self._drag_marker_role is not None:
                self._drag_marker_role = None
                self._emit_cursor_stats(force=True)
            self._drag = None
            self.unsetCursor()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        x = pos.x()
        self._hover_x = x
        if self._dragging_replay:
            new_t = self._pixel_to_time_clamped(x)
            if new_t is not None and self.on_replay_seek is not None:
                self.on_replay_seek(new_t)
            return
        if self._drag_marker_role is not None:
            new_t = self._pixel_to_time_clamped(x)
            if new_t is not None and self._markers:
                role = self._drag_marker_role
                old_idx = -1
                if role == "A" and self._cursor_a is not None:
                    old_idx = next((i for i, m in enumerate(self._markers) if abs(m - self._cursor_a) <= 1e-12), -1)
                elif role == "B" and self._cursor_b is not None:
                    old_idx = next((i for i, m in enumerate(self._markers) if abs(m - self._cursor_b) <= 1e-12), -1)
                elif role.startswith("idx:"):
                    old_idx = int(role.split(":", 1)[1])
                if 0 <= old_idx < len(self._markers):
                    self._markers[old_idx] = new_t
                    self._markers.sort()
                    if role == "A":
                        self._cursor_a = new_t
                    elif role == "B":
                        self._cursor_b = new_t
                    else:
                        new_i = next((i for i, m in enumerate(self._markers) if abs(m - new_t) <= 1e-12), old_idx)
                        self._drag_marker_role = f"idx:{new_i}"
                    self._sync_ab_cursors()
                    self._emit_cursor_stats(force=False)
            self.update()
            return
        if self._drag is not None and self._view is not None:
            x0, p0 = self._drag
            lo, hi, xw, *_ = self._view
            dt = (x - x0) / max(1.0, xw) * (hi - lo)
            self._pan_off = max(0.0, p0 + dt)
        elif self._drag is None:
            if self._hit_replay(pos) or self._hit_marker_badge(pos) is not None:
                self.setCursor(Qt.SizeHorCursor)
            else:
                self.unsetCursor()
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover_x = None
        self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        if self.fit_width:
            return
        dy = event.angleDelta().y()
        if dy == 0:
            return
        factor = 0.85 if dy > 0 else 1.18
        self.win_secs = max(0.2, min(600.0, self.win_secs * factor))
        if hasattr(self, "on_win_changed") and callable(self.on_win_changed):
            self.on_win_changed(self.win_secs)
        self.update()

    def update(self, *args) -> None:  # noqa: N802
        self._explicit_dirty = True
        super().update(*args)

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
        if paint_cached_canvas_frame(self, pw, ph, dpr):
            return
        fpix = self._frame_pix
        if (
            not self._explicit_dirty
            and _event is not None
            and _event.rect() != self.rect()
            and fpix is not None
            and not fpix.isNull()
            and isinstance(self._frame_key, tuple)
            and self._frame_key[:3] == (pw, ph, round(dpr, 2))
        ):
            # Sibling HUD/overlay composite expose: blit cached bitmap instead of re-running OpenGL toImage()
            sp = QPainter(self)
            sp.drawPixmap(0, 0, fpix)
            return
        self._explicit_dirty = False

        cfg = self._get_cfg()
        translucent = int(cfg.get("bg_win_opacity", 100)) < 100
        anim_fast = is_widget_geom_animating(self, for_backdrop=True)
        prepare_canvas_frame_pix(self, cfg, pw, ph, dpr)
        if w < 80 or h < 80:
            p = QPainter(self._frame_pix)
            p.setRenderHint(QPainter.Antialiasing, True)
            paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
            p.end()
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        items = self._filtered_items(visible_only=True, with_data=True)

        fg_col = QColor(cfg.get("plot_fg", "#E2E2E9"))
        muted_col = QColor(cfg.get("muted", "#C4C6D0"))
        grid_col = QColor(cfg.get("grid", "#23262F"))
        line_w = float(cfg.get("wave_line_width", 1.8))

        left, right, top, bot = 56, 18, 26, 28
        xw = max(10.0, float(w - left - right))
        yh = max(10.0, float(h - top - bot))

        if not items:
            p = QPainter(self._frame_pix)
            p.setRenderHint(QPainter.Antialiasing, True)
            paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
            self._marker_badges.clear()
            self._emit_cursor_stats(items=[], force=False)
            k_sub = max(1, min(4, int(self.subplot_count)))
            gap = 12.0 if k_sub > 1 else 0.0
            usable_h = max(16.0 * k_sub, yh - gap * (k_sub - 1))
            sub_h = usable_h / k_sub
            if self.selected_vars is not None and not self.selected_vars:
                hint = "点击右上角 ⚙ 波形 添加本窗口观测变量"
            else:
                has_watch = bool(self._filtered_items(visible_only=True, with_data=False))
                hint = "点击「运行」开始采样（右键或 ⚙ 波形分配子图）" if has_watch else "Ctrl+K 或 ⚙ 波形 添加观测变量"
            self._panes = []
            fam = str(cfg.get("font_family") or default_ui_font_family())
            if self._font_badge is None or self._font_badge[0] != fam:
                self._font_badge = (fam, QFont(fam, 8))
            badge_font = self._font_badge[1]
            for sp_idx in range(k_sub):
                st = top + sp_idx * (sub_h + gap)
                self._panes.append((sp_idx, st, sub_h, -1.0, 1.0))
                self._draw_grid_only(p, left, int(st), w - right, int(st + sub_h), grid_col)
                p.setFont(badge_font)
                p.setPen(muted_col)
                if k_sub > 1:
                    p.drawText(QPointF(float(left + 8), st + 14.0), f"图 {sp_idx + 1}")
                if sp_idx == 0:
                    p.drawText(left, int(st), int(xw), int(sub_h), Qt.AlignCenter, hint)
                elif k_sub > 1:
                    p.drawText(left, int(st), int(xw), int(sub_h), Qt.AlignCenter, "右键此处或左侧变量分配到本子图")
            p.end()
            self._paint_gen += 1
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            self._tick_fps()
            return

        tmax = max((float(it.times_view()[-1]) if it.sample_count > 0 else float(it._arch[-1][0])) for it in items)
        tmin = min(
            (float(it._arch[0][0]) if it._arch else (float(it.times_view()[0]) if it.sample_count > 0 else 0.0))
            for it in items
        )
        if self.fit_width:
            self._pan_off = 0.0
            pad = max(0.2, (tmax - tmin) * 0.02)
            lo, hi = tmin - pad, tmax + pad
        else:
            win = max(0.2, self.win_secs)
            maxpan = max(0.0, (tmax - tmin) - win)
            if self._pan_off > maxpan:
                self._pan_off = maxpan
            hi = tmax - self._pan_off
            lo = hi - win
        if abs(hi - lo) < 1e-9:
            lo, hi = hi - 0.5, hi + 0.5

        k_sub = max(1, min(4, int(self.subplot_count)))
        gap = 12.0 if k_sub > 1 else 0.0
        usable_h = max(16.0 * k_sub, yh - gap * (k_sub - 1))
        sub_h = usable_h / k_sub
        n_yticks = 5 if sub_h >= 96.0 else 3

        buckets: list[list[WatchItem]] = [[] for _ in range(k_sub)]
        for it in items:
            buckets[self._var_subplot(it)].append(it)

        cap = max(400, int(xw))
        sub_specs: list[dict] = []
        max_lbl_w = 0.0
        axis_font = self._font_axis
        fm_ax = self._fm_axis

        for sp_idx, sub_items in enumerate(buckets):
            series = []
            win_lo_y: dict[str, tuple[float, float]] = {}
            norm_bounds: dict[str, tuple[float, float]] = {}
            for it in sub_items:
                t_arr, mn_arr, mx_arr, ls_arr, wlo, whi = decimate_watch_item(
                    it, lo, hi, cap, self.render_style
                )
                use_norm = self._var_norm(it)
                if use_norm:
                    mn_arr, mx_arr, ls_arr, raw_b = _normalize_decimated(
                        it, mn_arr, mx_arr, ls_arr, wlo, whi, self.yscale_mode,
                    )
                    win_lo_y[it.var.name] = (0.0, 1.0)
                    norm_bounds[it.var.name] = raw_b
                else:
                    win_lo_y[it.var.name] = (wlo, whi)
                label = it.var.name if it.var.count == 1 else f"|{it.var.name}|"
                series.append((it.var.name, label, it.color, t_arr, mn_arr, mx_arr, ls_arr))

            ymin = ymax = None
            if self.yscale_mode == "锁定Y":
                ymin, ymax = self.ymin_custom, self.ymax_custom
                if not (np.isfinite(ymin) and np.isfinite(ymax)):
                    ymin = ymax = None
                elif ymax <= ymin:
                    ymin, ymax = ymax, ymin
            if ymin is None:
                for it in sub_items:
                    if it.var.name in norm_bounds:
                        lo_y, hi_y = 0.0, 1.0
                    elif self.yscale_mode == "全局Y" and it._yinit:
                        lo_y, hi_y = it._ylo, it._yhi
                    else:
                        lo_y, hi_y = win_lo_y[it.var.name]
                    if ymin is None or lo_y < ymin:
                        ymin = lo_y
                    if ymax is None or hi_y > ymax:
                        ymax = hi_y
            if ymin is None:
                ymin, ymax = -1.0, 1.0
            if ymax - ymin < 1e-9:
                ymin, ymax = ymin - 0.5, ymax + 0.5
            if self.yscale_mode != "锁定Y":
                all_norm = bool(sub_items) and (len(norm_bounds) == len(sub_items))
                ypad = (ymax - ymin) * (0.05 if all_norm else 0.08)
                ymin -= ypad
                ymax += ypad

            span = ymax - ymin
            y_ticks: list[str] = []
            for ti in range(n_yticks):
                yv = ymax - span * ti / max(1, n_yticks - 1)
                txt = _fmt_y(yv, span)
                y_ticks.append(txt)
                w_txt = fm_ax.horizontalAdvance(txt)
                if w_txt > max_lbl_w:
                    max_lbl_w = w_txt
            sub_top = top + sp_idx * (sub_h + gap)
            sub_specs.append({
                "idx": sp_idx,
                "items": sub_items,
                "series": series,
                "norm_bounds": norm_bounds,
                "ymin": ymin,
                "ymax": ymax,
                "sub_top": sub_top,
                "sub_h": sub_h,
                "y_ticks": y_ticks,
            })

        left = max(56, min(116, int(np.ceil(max_lbl_w)) + 14))
        xw = max(10.0, float(w - left - right))
        inv_t = xw / max(1e-12, hi - lo)
        self._view = (lo, hi, xw, left, right, top, bot)
        self._panes = [
            (sp["idx"], sp["sub_top"], sp["sub_h"], sp["ymin"], sp["ymax"])
            for sp in sub_specs
        ]

        fam = str(cfg.get("font_family") or default_ui_font_family())
        if self._font_badge is None or self._font_badge[0] != fam:
            self._font_badge = (fam, QFont(fam, 8))
        badge_font = self._font_badge[1]

        def _build_grid_tags_sig() -> tuple:
            rows = []
            for sp in sub_specs:
                nb_cnt = len(sp["norm_bounds"])
                tot_cnt = len(sp["items"])
                tag = ""
                if k_sub > 1 or sp["norm_bounds"]:
                    if k_sub > 1:
                        if tot_cnt == 0:
                            tag = f"图 {sp['idx'] + 1} · 无通道（右键变量可分配）"
                        elif nb_cnt == tot_cnt:
                            tag = f"图 {sp['idx'] + 1} · 归一化 0–1"
                        elif nb_cnt > 0:
                            tag = f"图 {sp['idx'] + 1} · 含 {nb_cnt} 路归一化"
                        else:
                            tag = f"图 {sp['idx'] + 1}"
                    else:
                        tag = "全通道归一化 0–1" if nb_cnt == tot_cnt else f"含 {nb_cnt} 路归一化 0–1"
                sp["_tag"] = tag
                rows.append((
                    sp["idx"], round(sp["sub_top"], 2), round(sp["sub_h"], 2),
                    round(sp["ymin"], 9), round(sp["ymax"], 9), tuple(sp["y_ticks"]), tag,
                ))
            return (
                pw, ph, round(dpr, 2), left, right, top, bot, k_sub,
                cfg.get("theme", "dark"), cfg.get("plot_bg", ""), cfg.get("win_bg", ""),
                cfg.get("primary_container", ""), cfg.get("accent", ""),
                grid_col.rgba(), muted_col.rgba(), fam, tuple(rows),
            )

        def _paint_grid_and_yticks(gp: QPainter) -> None:
            for sp in sub_specs:
                st = sp["sub_top"]
                sh = sp["sub_h"]
                ymin_s = sp["ymin"]
                ymax_s = sp["ymax"]
                gp.setPen(QPen(grid_col, 1))
                for ti in range(n_yticks):
                    yy = st + sh * ti / max(1, n_yticks - 1)
                    gp.drawLine(QPointF(float(left), yy), QPointF(float(w - right), yy))
                for xi in range(6):
                    xx = left + xw * xi / 5
                    gp.drawLine(QPointF(xx, st), QPointF(xx, st + sh))
                gp.drawRect(QRectF(float(left), st, xw, sh))

                if ymin_s < 0 < ymax_s:
                    gp.setPen(QPen(grid_col, 1, Qt.DashLine))
                    yz = st + (ymax_s - 0.0) * (sh / max(1e-12, ymax_s - ymin_s))
                    gp.drawLine(QPointF(float(left), yz), QPointF(float(w - right), yz))

                gp.setFont(axis_font)
                gp.setPen(muted_col)
                for ti, txt in enumerate(sp["y_ticks"]):
                    yy = st + sh * ti / max(1, n_yticks - 1)
                    gp.drawText(4, int(yy) - 7, left - 10, 14, Qt.AlignRight | Qt.AlignVCenter, txt)

                tag = sp.get("_tag", "")
                if tag:
                    gp.setFont(badge_font)
                    gp.setPen(muted_col)
                    gp.drawText(QPointF(float(left + 8), st + 14.0), tag)

        grid_sig = _build_grid_tags_sig()
        p = QPainter(self._frame_pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        if not translucent and not anim_fast:
            if self._grid_base_pix is None or self._grid_base_key != grid_sig:
                bpix = QPixmap(pw, ph)
                bpix.setDevicePixelRatio(dpr)
                gp = QPainter(bpix)
                gp.setRenderHint(QPainter.Antialiasing, True)
                paint_canvas_backdrop(gp, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=False)
                _paint_grid_and_yticks(gp)
                gp.end()
                self._grid_base_pix = bpix
                self._grid_base_key = grid_sig
            p.setCompositionMode(QPainter.CompositionMode_Source)
            p.drawPixmap(QPoint(0, 0), self._grid_base_pix)
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        else:
            if not anim_fast:
                self._grid_base_pix = None
                self._grid_base_key = None
            paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
            _paint_grid_and_yticks(p)

        p.setFont(axis_font)
        p.setPen(muted_col)
        t_fmt = "{:.3f}" if (hi - lo) < 1.0 else "{:.2f}"
        for i in range(6):
            tv = lo + (hi - lo) * i / 5
            xx = left + xw * i / 5
            p.drawText(int(xx) - 32, h - bot + 4, 64, 18, Qt.AlignCenter, t_fmt.format(tv))

        p.save()
        p.setClipRect(left, top, int(xw), int(yh))
        ab_now = self.ab_pair()
        if ab_now is not None and (hi - lo) > 1e-12:
            t_a, t_b = ab_now
            ax0 = left + (min(t_a, t_b) - lo) / (hi - lo) * xw
            ax1 = left + (max(t_a, t_b) - lo) / (hi - lo) * xw
            sx0 = max(float(left), ax0)
            sx1 = min(float(w - right), ax1)
            if sx1 - sx0 >= 1.0:
                is_dark = cfg.get("theme", "dark") == "dark"
                band_col = QColor(cfg.get("accent", "#6EA8FE" if is_dark else "#2B5FD9"))
                band_col.setAlpha(20 if is_dark else 26)
                p.setPen(Qt.NoPen)
                p.setBrush(band_col)
                for sp in sub_specs:
                    p.drawRect(QRectF(sx0, float(sp["sub_top"]), sx1 - sx0, float(sp["sub_h"])))

        rw = max(2, min(4096, int(math.ceil(xw * dpr))))
        rh = max(2, min(4096, int(math.ceil(yh * dpr))))
        lw = rw / dpr
        lh = rh / dpr

        gl_batches: list[tuple[int, int, list, float, float, float]] = []
        for sp in sub_specs:
            if not sp["series"]:
                continue
            y_off = sp["sub_top"] - float(top)
            inv_y_s = sp["sub_h"] / max(1e-12, sp["ymax"] - sp["ymin"])
            sy0 = max(0, min(rh - 1, int(math.floor(y_off * dpr))))
            sy1 = max(sy0 + 1, min(rh, int(math.ceil((y_off + sp["sub_h"]) * dpr))))
            gl_batches.append((sy0, sy1, sp["series"], sp["ymax"], inv_y_s, y_off))

        gl_img = self._gl.render_subplot_batches(
            gl_batches, self.render_style, lo, inv_t, xw, rw, rh, lw, lh, line_w,
        )
        if gl_img is not None:
            p.drawImage(
                QRectF(float(left), float(top), lw, lh),
                gl_img,
                QRectF(0.0, 0.0, float(rw), float(rh)),
            )
        else:
            x_lim_r = float(w - right - 1)
            for sp in sub_specs:
                if not sp["series"]:
                    continue
                st = sp["sub_top"]
                sh = sp["sub_h"]
                ymax_s = sp["ymax"]
                inv_y_s = sh / max(1e-12, ymax_s - sp["ymin"])
                p.save()
                p.setClipRect(QRectF(float(left), st, xw, sh))
                for _key, _label, color, t_arr, mn_arr, mx_arr, ls_arr in sp["series"]:
                    if len(t_arr) == 0:
                        continue
                    p.setPen(QPen(QColor(color), line_w, Qt.SolidLine, Qt.SquareCap))
                    px_arr = np.clip(left + (t_arr - lo) * inv_t, float(left), x_lim_r)
                    y_ls_arr = st + (ymax_s - ls_arr) * inv_y_s
                    n_pts = len(px_arr)
                    if self.render_style == "散点":
                        r = max(1.5, line_w)
                        d = int(r * 2)
                        for px, yy in zip(px_arr.tolist(), y_ls_arr.tolist()):
                            if np.isfinite(yy):
                                p.drawEllipse(int(px - r), int(yy - r), d, d)
                    elif self.render_style == "折线":
                        if n_pts == 1:
                            px, y0 = px_arr[0], y_ls_arr[0]
                            p.drawLine(int(px) - 2, int(y0), int(px) + 2, int(y0))
                        else:
                            px_l = px_arr.tolist()
                            yl_l = y_ls_arr.tolist()
                            segs = [QLineF(px_l[i], yl_l[i], px_l[i + 1], yl_l[i + 1]) for i in range(n_pts - 1)]
                            if segs:
                                p.drawLines(segs)
                    else:  # 阶跃
                        if n_pts == 1:
                            px, y0 = px_arr[0], y_ls_arr[0]
                            p.drawLine(int(px) - 2, int(y0), int(px) + 2, int(y0))
                        else:
                            y_mn_arr = st + (ymax_s - mn_arr) * inv_y_s
                            y_mx_arr = st + (ymax_s - mx_arr) * inv_y_s
                            px_l = px_arr.tolist()
                            ymn_l = y_mn_arr.tolist()
                            ymx_l = y_mx_arr.tolist()
                            yl_l = y_ls_arr.tolist()
                            segs = []
                            v_segs = []
                            x0 = px_l[0]
                            if abs(ymx_l[0] - ymn_l[0]) > 0.5:
                                v_segs.append(QLineF(x0, ymn_l[0], x0, ymx_l[0]))
                            prev_x = x0
                            prev_last = yl_l[0]
                            for px, ymn, ymx, yl in zip(px_l[1:], ymn_l[1:], ymx_l[1:], yl_l[1:]):
                                if px - prev_x > 0.2:
                                    segs.append(QLineF(prev_x, prev_last, px, prev_last))
                                lo_y = min(ymn, ymx, prev_last, yl)
                                hi_y = max(ymn, ymx, prev_last, yl)
                                if hi_y - lo_y > 0.2:
                                    v_segs.append(QLineF(px, lo_y, px, hi_y))
                                prev_x = px
                                prev_last = yl
                            if segs:
                                p.drawLines(segs)
                            if v_segs:
                                if n_pts >= 400 and (px_l[-1] - px_l[0]) <= float(n_pts) * 2.2:
                                    p.setPen(QPen(QColor(color), min(line_w, 1.0), Qt.SolidLine, Qt.FlatCap))
                                p.drawLines(v_segs)
                p.restore()
        p.restore()

        # Optional fitted curve overlays across active subplots
        if self._fit_overlays and (hi - lo) > 1e-12:
            fit_font = self._font_fit
            fm_fit = self._fm_fit
            is_dark_ov = cfg.get("theme", "dark") == "dark"
            ov_fallback = "#FFFFFF" if is_dark_ov else "#181C26"
            p.save()
            p.setClipRect(left, top, int(xw), int(yh))
            for sp in sub_specs:
                sp_items = {it.var.name: it for it in sp["items"]}
                st_ov = float(sp["sub_top"])
                sh_ov = float(sp["sub_h"])
                ymax_ov = float(sp["ymax"])
                inv_y_ov = sh_ov / max(1e-12, ymax_ov - float(sp["ymin"]))
                norm_b = sp["norm_bounds"]
                tag_y_cursor = st_ov + (42.0 if sp["idx"] == 0 else 18.0)
                right_margin = 104.0 if sp["idx"] == 0 else 8.0
                for ov_name, ov in self._fit_overlays.items():
                    if ov_name not in sp_items:
                        continue
                    tg = ov["t_grid"]
                    yg = ov["y_grid"]
                    ok_m = np.isfinite(tg) & np.isfinite(yg)
                    if not ok_m.any():
                        continue
                    t_vis = tg[ok_m]
                    y_vis = yg[ok_m]
                    if ov_name in norm_b:
                        c_lo, c_hi = norm_b[ov_name]
                        c_sp = c_hi - c_lo
                        y_vis = (y_vis - c_lo) / c_sp if c_sp > 1e-12 else np.full_like(y_vis, 0.5)
                    px_f = left + (t_vis - lo) * inv_t
                    py_f = st_ov + (ymax_ov - y_vis) * inv_y_ov
                    vis_seg = (px_f >= left - 4.0) & (px_f <= w - right + 4.0)
                    if int(np.sum(vis_seg)) < 2:
                        continue
                    px_l = px_f[vis_seg].tolist()
                    py_l = py_f[vis_seg].tolist()
                    ov_col = QColor(ov_fallback)
                    ov_col.setAlpha(225)
                    p.setPen(QPen(ov_col, max(2.0, line_w + 0.3), Qt.DashLine, Qt.FlatCap))
                    segs = [QLineF(px_l[k], py_l[k], px_l[k + 1], py_l[k + 1]) for k in range(len(px_l) - 1)]
                    if segs:
                        p.drawLines(segs)
                    tag_txt = f"{ov['name']} {ov['label']}: {ov['formula']} (R²={ov['r2']:.4f})"
                    p.setFont(fit_font)
                    max_tw = max(80.0, xw - right_margin - 12.0)
                    tw_f = min(max_tw, fm_fit.horizontalAdvance(tag_txt) + 14.0)
                    tx_f = max(float(left + 8), float(w - right) - tw_f - right_margin)
                    t_pill = QRectF(tx_f, tag_y_cursor - 13.0, tw_f, 18.0)
                    bg_f = QColor(cfg.get("card_bg", "#1C212E" if is_dark_ov else "#EDF0F7"))
                    bg_f.setAlpha(220)
                    p.setBrush(bg_f)
                    p.setPen(QPen(ov_col, 1.0))
                    p.drawRoundedRect(t_pill, 6.0, 6.0)
                    p.setPen(ov_col)
                    el_txt = fm_fit.elidedText(tag_txt, Qt.ElideRight, int(tw_f - 10.0))
                    p.drawText(t_pill, Qt.AlignCenter, el_txt)
                    tag_y_cursor += 21.0
            p.restore()

        # Pinned A/B & extra time markers (vertical line + role badge + intersection values)
        self._marker_badges.clear()
        pinned_xs: list[float] = []
        span_t = hi - lo
        is_dark = cfg.get("theme", "dark") == "dark"
        if span_t > 1e-12:
            last_badge_r = float(left) - 10.0
            for idx_m, t_m in enumerate(self._markers):
                if lo <= t_m <= hi:
                    mx = left + (t_m - lo) / span_t * xw
                    pinned_xs.append(mx)
                    role = self._marker_role(idx_m, t_m)
                    if role == "A":
                        r_col = QColor("#60A5FA" if is_dark else "#1D5FD6")
                    elif role == "B":
                        r_col = QColor("#F5B841" if is_dark else "#C46300")
                    else:
                        r_col = QColor(cfg.get("accent", "#8AB4F8" if is_dark else "#2B5FD9"))
                    badge_rect, last_badge_r = self._draw_time_probe(
                        p, mx, t_m, sub_specs,
                        left, right, top, bot, w, h, xw, yh,
                        cfg, fg_col, muted_col, pinned=True,
                        role_label=role, role_color=r_col, min_badge_x=last_badge_r + 4.0,
                    )
                    if badge_rect is not None:
                        self._marker_badges.append((idx_m, badge_rect, t_m, role))

            # Draw A/B top caliper span & delta-t / frequency badge
            if ab_now is not None:
                t_a, t_b = ab_now
                ax = left + (t_a - lo) / span_t * xw
                bx = left + (t_b - lo) / span_t * xw
                sx0 = max(float(left), min(ax, bx))
                sx1 = min(float(w - right), max(ax, bx))
                if sx1 - sx0 >= 14.0:
                    dt_str, freq_str = fmt_dt_interval(t_b - t_a)
                    cal_txt = f"Δt {dt_str} · {freq_str}"
                    cal_col = QColor(cfg.get("accent", "#8AB4F8" if is_dark else "#2B5FD9"))
                    cal_pen = QColor(cal_col)
                    cal_pen.setAlpha(190)
                    p.setPen(QPen(cal_pen, 1.3, Qt.SolidLine))
                    cy = float(top + 13.0)
                    p.drawLine(QPointF(sx0, cy), QPointF(sx1, cy))
                    for ex, is_left in ((sx0, True), (sx1, False)):
                        if float(left) <= ex <= float(w - right):
                            dx = 5.0 if is_left else -5.0
                            p.drawLine(QPointF(ex, cy), QPointF(ex + dx, cy - 3.2))
                            p.drawLine(QPointF(ex, cy), QPointF(ex + dx, cy + 3.2))
                    cfont = self._font_cal
                    p.setFont(cfont)
                    cfm = self._fm_cal
                    cw = cfm.horizontalAdvance(cal_txt) + 14.0
                    if sx1 - sx0 >= cw + 18.0:
                        cx = 0.5 * (sx0 + sx1) - cw * 0.5
                    else:
                        cx = max(float(left + 4), min(float(w - right) - cw - 4.0, 0.5 * (sx0 + sx1) - cw * 0.5))
                    crect = QRectF(cx, cy - 9.0, cw, 18.0)
                    cbg = QColor(cfg.get("card_bg", "#1C212E" if is_dark else "#EDF0F7"))
                    cbg.setAlpha(235)
                    p.setBrush(cbg)
                    p.setPen(QPen(cal_pen, 1.0))
                    p.drawRoundedRect(crect, 7.0, 7.0)
                    p.setPen(cal_col if is_dark else fg_col)
                    p.drawText(crect, Qt.AlignCenter, cal_txt)

        # Time Machine synchronized replay cursor ("T")
        self._replay_hit_x = None
        self._replay_badge_rect = None
        if self._replay_active and self._replay_t is not None and span_t > 1e-12:
            if lo <= self._replay_t <= hi:
                rx = left + (self._replay_t - lo) / span_t * xw
                self._replay_hit_x = rx
                tm_col = QColor("#C084FC" if is_dark else "#7C3AED")
                r_badge, _ = self._draw_time_probe(
                    p, rx, self._replay_t, sub_specs,
                    left, right, top, bot, w, h, xw, yh,
                    cfg, fg_col, muted_col, pinned=True,
                    role_label="⏱", role_color=tm_col,
                )
                self._replay_badge_rect = r_badge

        # Transient mouse hover crosshair (skipped if directly on top of a pinned marker)
        if self._hover_x is not None and left <= self._hover_x <= w - right:
            hx = float(self._hover_x)
            hit_tm = self._replay_hit_x is not None and abs(hx - self._replay_hit_x) <= 5.0
            if not hit_tm and not any(abs(hx - px0) <= 5.0 for px0 in pinned_xs):
                t_cur = lo + (hx - left) / max(1.0, xw) * (hi - lo)
                self._draw_time_probe(
                    p, hx, t_cur, sub_specs,
                    left, right, top, bot, w, h, xw, yh,
                    cfg, fg_col, muted_col, pinned=False,
                )

        p.end()
        self._paint_gen += 1
        sp = QPainter(self)
        sp.drawPixmap(0, 0, self._frame_pix)
        self._tick_fps()
        if ab_now is not None:
            self._emit_cursor_stats(items, force=False)

    def _draw_time_probe(
        self,
        p: QPainter,
        hx: float,
        t_cur: float,
        sub_specs: list[dict],
        left: int,
        right: int,
        top: int,
        bot: int,
        w: int,
        h: int,
        xw: float,
        yh: float,
        cfg: dict,
        fg_col: QColor,
        muted_col: QColor,
        pinned: bool,
        role_label: str = "",
        role_color: QColor | None = None,
        min_badge_x: float = 0.0,
    ) -> tuple[QRectF | None, float]:
        is_dark = cfg.get("theme", "dark") == "dark"
        accent_col = QColor(role_color) if role_color is not None else QColor(cfg.get("accent", "#6EA8FE" if is_dark else "#2B5FD9"))
        card_bg = QColor(cfg.get("card_bg", "#1C212E" if is_dark else "#EDF0F7"))
        badge_bg = QColor(card_bg)
        badge_bg.setAlpha(234 if pinned else 224)
        plot_bg_col = QColor(cfg.get("plot_bg", "#131722"))

        if pinned:
            line_col = QColor(accent_col)
            line_col.setAlpha(220)
            p.setPen(QPen(line_col, 1.6, Qt.SolidLine))
            p.drawLine(QPointF(hx, float(top)), QPointF(hx, float(h - bot)))
        else:
            p.setPen(QPen(muted_col, 1.0, Qt.DashLine))
            p.drawLine(QPointF(hx, float(top)), QPointF(hx, float(h - bot)))

        # Time badge anchored above (pinned) or at top inside plot
        time_font = self._font_time_bold if pinned else self._font_time
        val_font = self._font_val
        p.setFont(time_font)
        fm_t = self._fm_time_bold if pinned else self._fm_time
        prefix = f"{role_label}  " if (pinned and role_label) else ""
        t_txt = f"{prefix}t = {t_cur:.4f}s"
        tw = fm_t.horizontalAdvance(t_txt) + 12.0
        tx_pref = hx - tw / 2.0
        if pinned and min_badge_x > float(left + 2):
            tx_pref = max(tx_pref, min_badge_x)
        tx = max(float(left + 2), min(float(w - right) - tw - 2.0, tx_pref))
        ty = 3.0 if pinned else float(top + 4)
        t_rect = QRectF(tx, ty, tw, 18.0)

        p.setBrush(badge_bg)
        if pinned:
            t_edge = QColor(accent_col)
            t_edge.setAlpha(215)
            p.setPen(QPen(t_edge, 1.3))
            p.drawRoundedRect(t_rect, 7.0, 7.0)
            stem_x = max(t_rect.left() + 4.0, min(t_rect.right() - 4.0, hx))
            p.drawLine(QPointF(hx, float(top)), QPointF(stem_x, ty + 18.0))
            p.setPen(accent_col if is_dark else fg_col)
        else:
            border_m = QColor(muted_col)
            border_m.setAlpha(95)
            p.setPen(QPen(border_m, 1.0))
            p.drawRoundedRect(t_rect, 7.0, 7.0)
            p.setPen(fg_col)
        p.drawText(t_rect, Qt.AlignCenter, t_txt)

        pill_h = 18.0
        min_gap = 20.0
        p.setFont(val_font)
        fm_v = self._fm_val

        for sp in sub_specs:
            st = float(sp["sub_top"])
            sh = float(sp["sub_h"])
            ymin_s = float(sp["ymin"])
            ymax_s = float(sp["ymax"])
            yspan_s = max(1e-12, ymax_s - ymin_s)
            norm_bounds = sp["norm_bounds"]

            # (screen_y, raw_val, raw_span, color_hex)
            hits: list[tuple[float, float, float, str]] = []
            for it in sp["items"]:
                ts = it.times_view()
                t_start = float(it._arch[0][0]) if it._arch else (float(ts[0]) if len(ts) else None)
                t_end = float(ts[-1]) if len(ts) else (float(it._arch[-1][0]) if it._arch else None)
                if t_start is None or t_end is None or t_cur < t_start - 1e-6 or t_cur > t_end + 1e-6:
                    continue
                yv_raw = sample_at(it, t_cur, self.render_style)
                if yv_raw is None or not np.isfinite(yv_raw):
                    continue
                if it.var.name in norm_bounds:
                    c_lo, c_hi = norm_bounds[it.var.name]
                    c_span = c_hi - c_lo
                    yv_plot = (yv_raw - c_lo) / c_span if c_span > 1e-12 else 0.5
                    disp_span = max(1e-12, c_span)
                else:
                    yv_plot = yv_raw
                    disp_span = yspan_s
                yy = st + (ymax_s - yv_plot) / yspan_s * sh
                if st - 2.0 <= yy <= st + sh + 2.0:
                    yy_clamped = max(st + 2.0, min(st + sh - 2.0, yy))
                    hits.append((yy_clamped, yv_raw, disp_span, it.color))

            if not hits:
                continue
            hits.sort(key=lambda h_it: h_it[0])
            top_pad = 28.0 if sp["idx"] == 0 else 10.0
            y_min_lbl = st + top_pad
            y_max_lbl = st + sh - 11.0
            if y_max_lbl < y_min_lbl:
                y_min_lbl = st + 10.0
                y_max_lbl = st + sh - 10.0
            lbl_ys = [max(y_min_lbl, min(y_max_lbl, hy)) for hy, _, _, _ in hits]
            for idx_h in range(1, len(lbl_ys)):
                if lbl_ys[idx_h] < lbl_ys[idx_h - 1] + min_gap:
                    lbl_ys[idx_h] = lbl_ys[idx_h - 1] + min_gap
            if lbl_ys[-1] > y_max_lbl:
                lbl_ys[-1] = y_max_lbl
                for idx_h in range(len(lbl_ys) - 2, -1, -1):
                    if lbl_ys[idx_h] > lbl_ys[idx_h + 1] - min_gap:
                        lbl_ys[idx_h] = max(y_min_lbl, lbl_ys[idx_h + 1] - min_gap)

            for (yy, yv_raw, disp_span, col_hex), ly in zip(hits, lbl_ys):
                wcol = QColor(col_hex)
                halo = QColor(wcol)
                halo.setAlpha(95 if pinned else 75)
                p.setBrush(halo)
                p.setPen(Qt.NoPen)
                p.drawEllipse(QPointF(hx, yy), 7.0 if pinned else 6.5, 7.0 if pinned else 6.5)

                p.setBrush(wcol)
                p.setPen(QPen(plot_bg_col, 1.8))
                p.drawEllipse(QPointF(hx, yy), 4.2 if pinned else 4.0, 4.2 if pinned else 4.0)

                val_txt = _fmt_probe_val(yv_raw, disp_span)
                pw = fm_v.horizontalAdvance(val_txt) + 12.0
                px_r = hx + 10.0
                px_l = hx - 10.0 - pw
                px = px_r if px_r + pw <= w - right - 4 else max(float(left + 4), px_l)
                pill_rect = QRectF(px, ly - pill_h / 2.0, pw, pill_h)

                if abs(ly - yy) > 4.0:
                    link_col = QColor(wcol)
                    link_col.setAlpha(165 if pinned else 150)
                    p.setPen(QPen(link_col, 1.0))
                    edge_x = px if px > hx else px + pw
                    p.drawLine(QPointF(hx, yy), QPointF(edge_x, ly))

                edge_col = QColor(wcol)
                edge_col.setAlpha(150 if pinned else 105)
                p.setBrush(badge_bg)
                p.setPen(QPen(edge_col, 1.1 if pinned else 1.0))
                p.drawRoundedRect(pill_rect, 7.0, 7.0)
                p.setPen(wcol)
                p.drawText(pill_rect, Qt.AlignCenter, val_txt)

        return (t_rect if pinned else None), t_rect.right()

    def _draw_grid_only(self, p: QPainter, x0: int, y0: int, x1: int, y1: int, grid_col: QColor) -> None:
        p.setPen(QPen(grid_col, 1))
        xw, yh = x1 - x0, y1 - y0
        for i in range(5):
            yy = y0 + yh * i / 4
            p.drawLine(x0, int(yy), x1, int(yy))
        for i in range(6):
            xx = x0 + xw * i / 5
            p.drawLine(int(xx), y0, int(xx), y1)
        p.drawRect(x0, y0, xw, yh)

    def _tick_fps(self) -> None:
        self._fps_n += 1
        t2 = time.monotonic()
        if t2 - self._fps_t0 >= 0.5:
            fps = int(self._fps_n / (t2 - self._fps_t0))
            self._fps_n = 0
            self._fps_t0 = t2
            if self._on_fps is not None:
                self._on_fps(fps)


class WaveView(QWidget):
    """Edge-to-edge waveform viewport with collapsible right frosted drawer."""

    def __init__(
        self,
        get_watch: Callable[[], list[WatchItem]],
        get_cfg: Callable[[], dict],
        on_fps: Callable[[int], None] | None = None,
        on_clear: Callable[[], None] | None = None,
        on_watch_meta: Callable[[], None] | None = None,
        on_pick_add: Callable[[Callable[[str], None]], None] | None = None,
        on_ensure_watch: Callable[[str], None] | None = None,
        on_set_color: Callable[[str, str], None] | None = None,
        on_replay_seek: Callable[[float], None] | None = None,
        state: dict | None = None,
        per_window_vars: bool = False,
    ) -> None:
        super().__init__()
        self._get_cfg = get_cfg
        self._get_watch = get_watch
        self._on_clear = on_clear
        self._on_watch_meta = on_watch_meta
        self._on_pick_add = on_pick_add
        self._on_ensure_watch = on_ensure_watch
        self._on_set_color = on_set_color

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self.canvas = WaveCanvasWidget(get_watch, get_cfg, on_fps=on_fps, on_watch_meta=on_watch_meta)
        self.canvas.on_replay_seek = on_replay_seek
        if isinstance(state, dict) or per_window_vars:
            vlist = state.get("vars") if isinstance(state, dict) else None
            self.canvas.selected_vars = [str(v) for v in vlist if v] if isinstance(vlist, list) else []
        root.addWidget(self.canvas, 1)

        self._last_cursor_snap: dict | None = None
        self._last_ab_key: tuple[float, float] | None = None
        self._last_ab_vars: tuple[str, ...] = ()
        self._cursor_folded = False
        self._stat_rows: dict[str, dict] = {}
        self._stat_rows_order: list[str] = []
        self._fit_dlg = None
        self._spec_dlg = None
        self.cursor_bar = self._build_cursor_bar()
        self.cursor_bar.setVisible(False)
        root.addWidget(self.cursor_bar, 0)

        self._drawer_ctl = RightDrawerController(
            self, self.canvas, get_cfg, closed_label="⚙ 波形", target_width=344,
        )
        self.drawer = self._drawer_ctl.drawer
        self.toggle_btn = self._drawer_ctl.toggle_btn
        self._build_drawer()

        self.canvas.on_win_changed = self._sync_win_spin
        self.canvas.on_norm_changed = self._sync_norm_chk
        self.canvas.on_subplot_count_changed = self._sync_subplot_controls
        self.canvas.on_channel_meta_changed = self.refresh_var_list
        self.canvas.on_cursor_stats = self._on_cursor_stats
        self._sync_subplot_controls(self.canvas.subplot_count)
        if isinstance(state, dict):
            self.load_state(state)
        self.apply_theme()

    def set_replay_state(
        self, active: bool, t: float | None, ensure_visible: bool = False
    ) -> None:
        self.canvas.set_replay_state(active, t, ensure_visible=ensure_visible)

    def _toggle_drawer(self) -> None:
        self._drawer_ctl.toggle()

    def watched_names(self) -> list[str]:
        if self.canvas.selected_vars is not None:
            return list(self.canvas.selected_vars)
        return []

    def dump_state(self) -> dict:
        return {
            "vars": list(self.canvas.selected_vars) if self.canvas.selected_vars is not None else [],
            "channel_subplot": dict(self.canvas.channel_subplot),
            "channel_norm": dict(self.canvas.channel_norm),
            "win_secs": float(self.canvas.win_secs),
            "fit_width": bool(self.canvas.fit_width),
            "render_style": str(self.canvas.render_style),
            "yscale_mode": str(self.canvas.yscale_mode),
            "ymin_custom": float(self.canvas.ymin_custom),
            "ymax_custom": float(self.canvas.ymax_custom),
            "subplot_count": int(self.canvas.subplot_count),
            "force_normalize": bool(self.canvas.force_normalize),
            "display_hz": int(round(self.canvas.display_hz)),
        }

    def load_state(self, st: dict) -> None:
        vlist = st.get("vars")
        if isinstance(vlist, list):
            self.canvas.selected_vars = [str(v) for v in vlist if v]
        cs = st.get("channel_subplot")
        if isinstance(cs, dict):
            self.canvas.channel_subplot = {str(k): max(0, min(3, int(v))) for k, v in cs.items()}
        cn = st.get("channel_norm")
        if isinstance(cn, dict):
            self.canvas.channel_norm = {str(k): bool(v) for k, v in cn.items()}
        if "win_secs" in st:
            self.canvas.win_secs = max(0.2, min(600.0, float(st["win_secs"])))
            self._sync_win_spin(self.canvas.win_secs)
        if "fit_width" in st:
            self.fit_chk.setChecked(bool(st["fit_width"]))
        if "render_style" in st:
            self.style_combo.setCurrentText(str(st["render_style"]))
        if "yscale_mode" in st:
            self.yscale_combo.setCurrentText(str(st["yscale_mode"]))
        if "ymin_custom" in st:
            self.canvas.ymin_custom = float(st["ymin_custom"])
            self.ymin_edit.setText(str(self.canvas.ymin_custom))
        if "ymax_custom" in st:
            self.canvas.ymax_custom = float(st["ymax_custom"])
            self.ymax_edit.setText(str(self.canvas.ymax_custom))
        if "subplot_count" in st:
            sc = max(1, min(4, int(st["subplot_count"])))
            self.canvas.subplot_count = sc
            self._sync_subplot_controls(sc)
        if "force_normalize" in st:
            fn = bool(st["force_normalize"])
            self.canvas.force_normalize = fn
            self._sync_norm_chk(fn)
        if "display_hz" in st:
            self.hz_spin.setValue(max(1, min(1000, int(st["display_hz"]))))
        self.refresh_var_list()
        self.canvas.update()

    def add_var(self, name: str) -> None:
        if not name:
            return
        if self.canvas.selected_vars is None:
            self.canvas.selected_vars = []
        added = name not in self.canvas.selected_vars
        if added:
            self.canvas.selected_vars.append(name)
            self.canvas.channel_subplot.setdefault(name, 0)
        if self._on_ensure_watch is not None:
            self._on_ensure_watch(name)
        self.refresh_var_list()
        if added and self._on_watch_meta is not None:
            self._on_watch_meta()
        if self.canvas.ab_pair() is not None:
            self.canvas._emit_cursor_stats(force=True)
        self.canvas.update()

    def remove_var(self, name: str) -> None:
        if self.canvas.selected_vars is not None and name in self.canvas.selected_vars:
            self.canvas.selected_vars.remove(name)
            self.canvas.channel_subplot.pop(name, None)
            self.canvas.channel_norm.pop(name, None)
            self.refresh_var_list()
            if self._on_watch_meta is not None:
                self._on_watch_meta()
            if self.canvas.ab_pair() is not None:
                self.canvas._emit_cursor_stats(force=True)
            self.canvas.update()

    def _build_drawer(self) -> None:
        cfg = self._get_cfg()
        outer = QVBoxLayout(self.drawer)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)

        hdr = QHBoxLayout()
        title = QLabel("波形窗口设置")
        title.setStyleSheet("font-weight: 700; font-size: 10.5pt;")
        hdr.addWidget(title)
        hdr.addStretch(1)
        close_b = QPushButton("收起 ▸")
        close_b.setObjectName("ghost")
        close_b.clicked.connect(self._drawer_ctl.toggle)
        hdr.addWidget(close_b)
        outer.addLayout(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.NoFrame)
        body = QWidget()
        bl = QVBoxLayout(body)
        bl.setContentsMargins(0, 0, 4, 0)
        bl.setSpacing(10)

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

        win_row = QHBoxLayout()
        win_row.setSpacing(6)
        self.win_spin = QDoubleSpinBox()
        self.win_spin.setRange(0.2, 600.0)
        self.win_spin.setSingleStep(0.5)
        self.win_spin.setValue(2.0)
        self.win_spin.setSuffix(" s")
        self.win_spin.valueChanged.connect(self._on_win_spin)
        win_row.addWidget(self.win_spin, 1)
        self.fit_chk = QCheckBox("自动")
        self.fit_chk.toggled.connect(self._on_fit)
        win_row.addWidget(self.fit_chk)
        form.addRow("时间窗", win_row)

        self.style_combo = QComboBox()
        self.style_combo.addItems(["阶跃", "折线", "散点"])
        self.style_combo.setCurrentText(str(cfg.get("wave_style", "阶跃")))
        self.style_combo.currentTextChanged.connect(self._on_style)
        form.addRow("样式", self.style_combo)

        self.yscale_combo = QComboBox()
        self.yscale_combo.addItems(["当前Y", "全局Y", "锁定Y"])
        self.yscale_combo.currentTextChanged.connect(self._on_yscale)
        form.addRow("纵轴", self.yscale_combo)

        y_row = QHBoxLayout()
        y_row.setSpacing(6)
        self.ymin_edit = QLineEdit()
        self.ymin_edit.setPlaceholderText("min")
        self.ymax_edit = QLineEdit()
        self.ymax_edit.setPlaceholderText("max")
        self.ymin_edit.returnPressed.connect(self._on_custom_y)
        self.ymax_edit.returnPressed.connect(self._on_custom_y)
        self.ymin_edit.setVisible(False)
        self.ymax_edit.setVisible(False)
        y_row.addWidget(self.ymin_edit)
        y_row.addWidget(self.ymax_edit)
        form.addRow("", y_row)

        sp_row = QHBoxLayout()
        sp_row.setSpacing(6)
        self.subplot_combo = QComboBox()
        self.subplot_combo.addItems(["1 图", "2 图", "3 图", "4 图"])
        self.subplot_combo.setCurrentIndex(max(0, min(3, int(cfg.get("wave_subplots", 1)) - 1)))
        self.subplot_combo.setToolTip("时间轴联动多子图分栏（1–4 图）")
        self.subplot_combo.currentIndexChanged.connect(self._on_subplot_count)
        sp_row.addWidget(self.subplot_combo, 1)
        self.add_subplot_btn = QPushButton("+")
        self.add_subplot_btn.setObjectName("ghost")
        self.add_subplot_btn.setFixedSize(26, 26)
        self.add_subplot_btn.setStyleSheet("padding: 0px; font-size: 11pt; font-weight: 700; border-radius: 8px;")
        self.add_subplot_btn.setToolTip("添加子图（最多 4 个）")
        self.add_subplot_btn.clicked.connect(self._add_subplot_clicked)
        sp_row.addWidget(self.add_subplot_btn)
        self.rem_subplot_btn = QPushButton("−")
        self.rem_subplot_btn.setObjectName("ghost")
        self.rem_subplot_btn.setFixedSize(26, 26)
        self.rem_subplot_btn.setStyleSheet("padding: 0px; font-size: 11pt; font-weight: 700; border-radius: 8px;")
        self.rem_subplot_btn.setToolTip("减少 1 个子图")
        self.rem_subplot_btn.clicked.connect(self._rem_subplot_clicked)
        sp_row.addWidget(self.rem_subplot_btn)
        form.addRow("子图", sp_row)

        self.norm_chk = QCheckBox("全通道 0–1 归一化")
        self.norm_chk.setChecked(bool(cfg.get("wave_normalize", False)))
        self.norm_chk.setToolTip("将本窗口通道独立缩放到 0–1 同屏对比波动")
        self.norm_chk.toggled.connect(self._on_norm_toggled)
        form.addRow("对比", self.norm_chk)

        self.hz_spin = QSpinBox()
        self.hz_spin.setRange(1, 1000)
        self.hz_spin.setSingleStep(10)
        self.hz_spin.setValue(int(cfg.get("default_wave_hz", 200)))
        self.hz_spin.setSuffix(" Hz")
        self.hz_spin.setToolTip("仅控制屏幕重绘帧率（建议 60~120 Hz，内置 125 FPS 上限）；不影响后台采样频率")
        self.hz_spin.valueChanged.connect(self._on_hz)
        form.addRow("刷新率", self.hz_spin)
        bl.addLayout(form)

        act_row = QHBoxLayout()
        act_row.setSpacing(6)
        if self._on_clear is not None:
            clr_btn = QPushButton("清空数据")
            clr_btn.setObjectName("ghost")
            clr_btn.clicked.connect(self._on_clear)
            act_row.addWidget(clr_btn)
        rst_btn = QPushButton("重置视角")
        rst_btn.setObjectName("ghost")
        rst_btn.clicked.connect(self.canvas.reset_view)
        act_row.addWidget(rst_btn)
        self.ab_btn = QPushButton("A/B 标尺")
        self.ab_btn.setObjectName("ghost")
        self.ab_btn.setToolTip("放置或清除 A/B 双标尺测量区间（也可在画布中键点击两次放置）")
        self.ab_btn.clicked.connect(self._on_ab_btn)
        act_row.addWidget(self.ab_btn)
        act_row.addStretch(1)
        bl.addLayout(act_row)
        bl.addStretch(1)

        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        self.refresh_var_list()

    def _on_ab_btn(self) -> None:
        if self.canvas.ab_pair() is not None:
            self.canvas.clear_markers()
        else:
            self.canvas.place_default_ab()

    _COL_STRETCHES = (18, 11, 11, 12, 11, 11, 12)

    def _build_cursor_bar(self) -> QFrame:
        bar = QFrame(self)
        bar.setObjectName("cursorStatsBar")
        lay = QVBoxLayout(bar)
        lay.setContentsMargins(10, 6, 10, 6)
        lay.setSpacing(4)

        hdr = QHBoxLayout()
        hdr.setContentsMargins(0, 0, 0, 0)
        hdr.setSpacing(8)
        self._ab_a_lbl = QLabel("A  —")
        self._ab_b_lbl = QLabel("B  —")
        self._ab_dt_lbl = QLabel("Δt  —")
        self._ab_freq_lbl = QLabel("1/Δt  —")
        for lbl in (self._ab_a_lbl, self._ab_b_lbl, self._ab_dt_lbl, self._ab_freq_lbl):
            hdr.addWidget(lbl)
        hdr.addStretch(1)

        self._ab_fit_btn = QPushButton("📈 拟合")
        self._ab_fit_btn.setObjectName("pill")
        self._ab_fit_btn.setCursor(Qt.PointingHandCursor)
        self._ab_fit_btn.setToolTip("选择拟合方式（多项式、正弦、指数等），输出关于时间 t 的函数")
        self._ab_fit_btn.clicked.connect(self._show_fit_menu)
        hdr.addWidget(self._ab_fit_btn)

        self._ab_fft_btn = QPushButton("📊 频谱分析")
        self._ab_fft_btn.setObjectName("pill")
        self._ab_fft_btn.setCursor(Qt.PointingHandCursor)
        self._ab_fft_btn.setToolTip("仅对当前 [A, B] 时间区间内的数据执行 FFT 频谱与主峰频率分析")
        self._ab_fft_btn.clicked.connect(self.open_interval_spectrum_dialog)
        hdr.addWidget(self._ab_fft_btn)

        self._ab_swap_btn = QPushButton("⇄ 交换")
        self._ab_swap_btn.setObjectName("ghost")
        self._ab_swap_btn.setToolTip("交换 A / B 标尺方向 (影响 B − A 符号)")
        self._ab_swap_btn.clicked.connect(self.canvas.swap_ab_cursors)
        hdr.addWidget(self._ab_swap_btn)

        self._ab_fold_btn = QPushButton("▾")
        self._ab_fold_btn.setObjectName("ghost")
        self._ab_fold_btn.setFixedWidth(26)
        self._ab_fold_btn.setToolTip("收起或展开区间统计表")
        self._ab_fold_btn.clicked.connect(self._toggle_cursor_fold)
        hdr.addWidget(self._ab_fold_btn)

        self._ab_clear_btn = QPushButton("✕ 清除")
        self._ab_clear_btn.setObjectName("ghost")
        self._ab_clear_btn.setToolTip("清除全部时间标尺")
        self._ab_clear_btn.clicked.connect(self.canvas.clear_markers)
        hdr.addWidget(self._ab_clear_btn)
        lay.addLayout(hdr)

        self._ab_body = QWidget(bar)
        body_lay = QVBoxLayout(self._ab_body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(2)

        col_hdr = QHBoxLayout()
        col_hdr.setContentsMargins(6, 2, 6, 2)
        col_hdr.setSpacing(6)
        headers = ("通道", "A 值", "B 值", "B − A", "均值 Mean", "RMS", "峰峰值 Pk-Pk")
        for idx, (title, st) in enumerate(zip(headers, self._COL_STRETCHES)):
            hl = QLabel(title)
            hl.setObjectName("muted")
            hl.setMinimumWidth(0)
            hl.setAlignment((Qt.AlignLeft if idx == 0 else Qt.AlignRight) | Qt.AlignVCenter)
            hl.setStyleSheet("font-size: 8pt; font-weight: 600;")
            col_hdr.addWidget(hl, st)
        body_lay.addLayout(col_hdr)

        self._ab_scroll = QScrollArea(self._ab_body)
        self._ab_scroll.setWidgetResizable(True)
        self._ab_scroll.setFrameShape(QFrame.NoFrame)
        self._ab_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._ab_scroll.setMaximumHeight(92)
        self._ab_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self._ab_scroll.viewport().setStyleSheet("background: transparent;")

        self._ab_rows_host = QWidget()
        self._ab_rows_host.setStyleSheet("background: transparent;")
        self._ab_rows_lay = QVBoxLayout(self._ab_rows_host)
        self._ab_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._ab_rows_lay.setSpacing(2)
        self._ab_rows_lay.addStretch(1)
        self._ab_scroll.setWidget(self._ab_rows_host)
        body_lay.addWidget(self._ab_scroll)
        lay.addWidget(self._ab_body)
        return bar

    def _toggle_cursor_fold(self) -> None:
        self._cursor_folded = not self._cursor_folded
        self._ab_body.setVisible(not self._cursor_folded)
        self._ab_fold_btn.setText("▸" if self._cursor_folded else "▾")
        self._raise_overlays()

    def _raise_overlays(self) -> None:
        if self._drawer_ctl.drawer.isVisible():
            self._drawer_ctl.drawer.raise_()
        self._drawer_ctl.toggle_btn.raise_()

    @staticmethod
    def _set_lbl_if_changed(lbl: QLabel, text: str) -> None:
        if lbl.text() != text:
            lbl.setText(text)

    def _sync_stat_rows_structure(self, rows: list[dict]) -> None:
        names = [r["name"] for r in rows]
        if names == self._stat_rows_order:
            return
        while self._ab_rows_lay.count() > 1:
            it = self._ab_rows_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self._stat_rows.clear()
        self._stat_rows_order = names

        cfg = self._get_cfg()
        eb = hex_to_rgba(cfg.get("entry_bg", "#23293A"), 96)
        mono_css = f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt;"
        for r in rows:
            rw = QWidget(self._ab_rows_host)
            rw.setStyleSheet(f"background-color: {eb}; border-radius: 6px;")
            rl = QHBoxLayout(rw)
            rl.setContentsMargins(6, 3, 6, 3)
            rl.setSpacing(6)

            name_box = QWidget(rw)
            name_box.setMinimumWidth(0)
            name_box.setStyleSheet("background: transparent;")
            nbl = QHBoxLayout(name_box)
            nbl.setContentsMargins(0, 0, 0, 0)
            nbl.setSpacing(5)
            dot = QLabel("●", name_box)
            dot.setFixedWidth(10)
            dot.setStyleSheet(f"color: {r['color']}; font-size: 8.5pt;")
            nlbl = QLabel(r["name"], name_box)
            nlbl.setMinimumWidth(0)
            nlbl.setToolTip(r["name"])
            nlbl.setStyleSheet("font-size: 8.5pt; font-weight: 600;")
            nbl.addWidget(dot)
            nbl.addWidget(nlbl, 1)
            rl.addWidget(name_box, self._COL_STRETCHES[0])

            val_lbls: list[QLabel] = []
            for st in self._COL_STRETCHES[1:]:
                vl = QLabel("—", rw)
                vl.setMinimumWidth(0)
                vl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
                vl.setStyleSheet(mono_css)
                rl.addWidget(vl, st)
                val_lbls.append(vl)

            self._ab_rows_lay.insertWidget(self._ab_rows_lay.count() - 1, rw)
            self._stat_rows[r["name"]] = {"dot": dot, "row": rw, "vals": val_lbls}

    def _on_cursor_stats(self, snap: dict | None) -> None:
        self._last_cursor_snap = snap
        if snap is None:
            ab_was_active = self._last_ab_key is not None
            self._last_ab_key = None
            self._last_ab_vars = ()
            if self.cursor_bar.isVisible():
                self.cursor_bar.setVisible(False)
                self._raise_overlays()
            if hasattr(self, "ab_btn"):
                self._set_lbl_if_changed(self.ab_btn, "A/B 标尺")
            if ab_was_active:
                if getattr(self, "_fit_dlg", None) is not None and self._fit_dlg.isVisible():
                    self._fit_dlg.refresh_context(auto_run=False)
                if getattr(self, "_spec_dlg", None) is not None and self._spec_dlg.isVisible():
                    self._spec_dlg.refresh_context(auto_run=True)
            return

        was_hidden = not self.cursor_bar.isVisible()
        if was_hidden:
            self.cursor_bar.setVisible(True)
            self._raise_overlays()
        if hasattr(self, "ab_btn"):
            self._set_lbl_if_changed(self.ab_btn, "清除 A/B")

        self._set_lbl_if_changed(self._ab_a_lbl, f"A  {snap['t_a']:.4f}s")
        self._set_lbl_if_changed(self._ab_b_lbl, f"B  {snap['t_b']:.4f}s")
        self._set_lbl_if_changed(self._ab_dt_lbl, f"Δt  {snap['dt_str']}")
        self._set_lbl_if_changed(self._ab_freq_lbl, f"1/Δt  {snap['freq_str']}")

        rows = snap.get("rows", [])
        cur_ab_key = (round(float(snap["t_a"]), 9), round(float(snap["t_b"]), 9))
        cur_vars_key = tuple(r["name"] for r in rows)
        ab_changed = cur_ab_key != self._last_ab_key
        vars_changed = cur_vars_key != self._last_ab_vars
        self._last_ab_key = cur_ab_key
        self._last_ab_vars = cur_vars_key

        self._sync_stat_rows_structure(rows)
        for r in rows:
            entry = self._stat_rows.get(r["name"])
            if entry is None:
                continue
            entry["dot"].setStyleSheet(f"color: {r['color']}; font-size: 8.5pt;")
            p2p_v = float(r.get("p2p") or 0.0)
            span = p2p_v if p2p_v > 1e-12 else max(1.0, abs(float(r.get("mean") or 0.0)))
            fmt_cells = (
                _fmt_probe_val(r["val_a"], span) if r.get("val_a") is not None else "—",
                _fmt_probe_val(r["val_b"], span) if r.get("val_b") is not None else "—",
                (
                    ("+" if r["delta"] > 0 else "") + _fmt_probe_val(r["delta"], span)
                    if r.get("delta") is not None
                    else "—"
                ),
                _fmt_probe_val(r["mean"], span) if r.get("mean") is not None else "—",
                _fmt_probe_val(r["rms"], span) if r.get("rms") is not None else "—",
                _fmt_probe_val(r["p2p"], span) if r.get("p2p") is not None else "—",
            )
            for lbl, txt in zip(entry["vals"], fmt_cells):
                self._set_lbl_if_changed(lbl, txt)
        if ab_changed or vars_changed:
            if getattr(self, "_fit_dlg", None) is not None and self._fit_dlg.isVisible():
                self._fit_dlg.refresh_context(auto_run=False)
                if ab_changed:
                    self._fit_dlg._schedule_auto_fit()
            if getattr(self, "_spec_dlg", None) is not None and self._spec_dlg.isVisible():
                self._spec_dlg.refresh_context(auto_run=True)

    def _apply_cursor_bar_theme(self) -> None:
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        bg = cfg.get("head_bg", "#191E2B" if is_dark else "#D5DBE8")
        border = cfg.get("border", "#3E4761" if is_dark else "#9EA8BE")
        accent = cfg.get("accent", "#6EA8FE" if is_dark else "#2B5FD9")
        fg = cfg.get("fg", "#E2E6F2" if is_dark else "#181C26")
        self.cursor_bar.setStyleSheet(
            f"QFrame#cursorStatsBar {{ background-color: {bg}; border-top: 1px solid {border}; }}"
        )
        col_a = "#60A5FA" if is_dark else "#1D5FD6"
        col_b = "#F5B841" if is_dark else "#C46300"
        mono = f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 8.5pt; font-weight: 700; padding: 2px 8px; border-radius: 7px;"
        self._ab_a_lbl.setStyleSheet(
            f"{mono} color: {col_a}; background-color: {hex_to_rgba(col_a, 34)};"
        )
        self._ab_b_lbl.setStyleSheet(
            f"{mono} color: {col_b}; background-color: {hex_to_rgba(col_b, 34)};"
        )
        self._ab_dt_lbl.setStyleSheet(
            f"{mono} color: {fg}; background-color: {hex_to_rgba(accent, 42)};"
        )
        self._ab_freq_lbl.setStyleSheet(
            f"{mono} color: {accent}; background-color: {hex_to_rgba(accent, 26)};"
        )
        pill_css = (
            f"QPushButton {{ background-color: {hex_to_rgba(accent, 42)}; border: 1px solid {hex_to_rgba(accent, 145)}; "
            f"border-radius: 10px; padding: 2px 10px; color: {fg}; font-weight: 600; font-size: 8.5pt; }}"
            f"QPushButton:hover {{ background-color: {hex_to_rgba(accent, 78)}; }}"
        )
        for btn_attr in ("_ab_fit_btn", "_ab_fft_btn"):
            if hasattr(self, btn_attr):
                getattr(self, btn_attr).setStyleSheet(pill_css)
        self._stat_rows_order = []
        if self._last_cursor_snap is not None:
            self._on_cursor_stats(self._last_cursor_snap)

    def _show_fit_menu(self) -> None:
        menu = make_themed_menu(self._ab_fit_btn, self._get_cfg())
        for key, lbl, tpl in FIT_METHODS:
            menu.addAction(
                f"{lbl}   {tpl}",
                lambda _chk=False, m=key: self.open_fit_dialog(m),
            )
        if self.canvas._fit_overlays:
            menu.addSeparator()
            menu.addAction("清除画布拟合曲线", lambda: self.canvas.clear_fit_overlays(None))
        gpos = self._ab_fit_btn.mapToGlobal(self._ab_fit_btn.rect().topLeft())
        sh = menu.sizeHint()
        menu.exec(gpos - QPointF(0.0, float(sh.height() + 4)).toPoint())

    def _apply_fit_overlay(self, var_name: str, fit_res: dict) -> None:
        self.canvas.set_fit_overlay(var_name, fit_res)

    def open_fit_dialog(self, method: str = "poly") -> object:
        """Open (or update) the interactive A/B curve fitting dialog for the selected method."""
        from .qt_dialogs import CurveFitDialog

        if self._fit_dlg is None:
            self._fit_dlg = CurveFitDialog(
                self,
                get_items=lambda: self.canvas._filtered_items(visible_only=True, with_data=True),
                get_ab_pair=self.canvas.ab_pair,
                get_cfg=self._get_cfg,
                init_method=method,
                on_apply_overlay=self._apply_fit_overlay,
                on_clear_overlay=self.canvas.clear_fit_overlays,
            )
        else:
            self._fit_dlg.sync_theme()
            self._fit_dlg.refresh_context(init_method=method, auto_run=True)
        self._fit_dlg.show()
        self._fit_dlg.raise_()
        self._fit_dlg.activateWindow()
        return self._fit_dlg

    def open_interval_spectrum_dialog(self) -> object:
        """Open (or update) the A/B interval FFT spectrum analyzer dialog."""
        from .qt_dialogs import IntervalSpectrumDialog

        if self._spec_dlg is None:
            self._spec_dlg = IntervalSpectrumDialog(
                self,
                get_items=lambda: self.canvas._filtered_items(visible_only=True, with_data=True),
                get_ab_pair=self.canvas.ab_pair,
                get_cfg=self._get_cfg,
            )
        else:
            self._spec_dlg.sync_theme()
            self._spec_dlg.refresh_context(auto_run=True)
        self._spec_dlg.show()
        self._spec_dlg.raise_()
        self._spec_dlg.activateWindow()
        return self._spec_dlg

    def _request_add_var(self) -> None:
        if self._on_pick_add is not None:
            self._on_pick_add(self.add_var)

    def _pick_var_color(self, name: str, cur: str) -> None:
        c = choose_color_qt(self.window(), cur, f"通道颜色: {name}")
        if not c:
            return
        if self._on_set_color is not None:
            self._on_set_color(name, c)
        else:
            it = next((w for w in self._get_watch() if w.var.name == name), None)
            if it is not None:
                it.color = c
        self.refresh_var_list()
        self.canvas.update()

    def refresh_var_list(self) -> None:
        while self.var_list_lay.count() > 1:
            it = self.var_list_lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        by_name = {w.var.name: w for w in self._get_watch() if not w.var.is_struct}
        if self.canvas.selected_vars is not None:
            names = list(self.canvas.selected_vars)
        else:
            names = [w.var.name for w in by_name.values()]
        if not names:
            hint = QLabel("点击「+ 添加变量」选择本窗口观测信号")
            hint.setObjectName("muted")
            hint.setWordWrap(True)
            self.var_list_lay.insertWidget(0, hint)
            return
        cfg = self._get_cfg()
        eb = hex_to_rgba(cfg.get("entry_bg", "#23293A"), 120)
        k_sub = max(1, min(4, int(self.canvas.subplot_count)))
        for name in names:
            w_item = by_name.get(name)
            row = QWidget()
            row.setStyleSheet(f"background-color: {eb}; border-radius: 8px;")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(8, 4, 6, 4)
            rl.setSpacing(6)

            col = w_item.color if w_item is not None else "#8AB4F8"
            cbtn = QPushButton()
            cbtn.setFixedSize(12, 12)
            cbtn.setStyleSheet(f"background-color: {col}; border: none; border-radius: 6px; padding: 0px;")
            cbtn.setToolTip("点击修改曲线颜色")
            cbtn.clicked.connect(lambda _=False, n=name, cur=col: self._pick_var_color(n, cur))
            rl.addWidget(cbtn)

            nlbl = QLabel(name)
            nlbl.setToolTip(name)
            nlbl.setMinimumWidth(0)
            rl.addWidget(nlbl, 1)

            if k_sub > 1:
                sp_cb = QComboBox()
                sp_cb.setFixedWidth(74)
                sp_cb.setStyleSheet("QComboBox { padding: 2px 6px; border-radius: 8px; }")
                for idx in range(k_sub):
                    sp_cb.addItem(f"图{idx + 1}", idx)
                cur_sp = (
                    max(0, min(k_sub - 1, int(self.canvas.channel_subplot.get(name, 0 if self.canvas.selected_vars is not None else (w_item.subplot_idx if w_item else 0)))))
                )
                sp_cb.setCurrentIndex(cur_sp)
                sp_cb.currentIndexChanged.connect(
                    lambda idx, n=name: self.canvas.assign_var_subplot(n, int(idx))
                )
                rl.addWidget(sp_cb)

            norm_on = bool(
                self.canvas.channel_norm.get(
                    name, False if self.canvas.selected_vars is not None else (w_item.normalized if w_item else False)
                )
            )
            nb = QPushButton("归")
            nb.setCheckable(True)
            nb.setChecked(norm_on)
            nb.setFixedSize(22, 20)
            nb.setToolTip("该通道独立 0–1 归一化")
            nb.setStyleSheet(
                "QPushButton { padding: 0px; font-size: 8.5pt; border-radius: 6px; }"
            )
            nb.toggled.connect(lambda chk, n=name: self.canvas.set_var_normalized(n, chk))
            rl.addWidget(nb)

            if self.canvas.selected_vars is not None:
                rm = QPushButton("✕")
                rm.setObjectName("ghost")
                rm.setFixedSize(20, 20)
                rm.setToolTip("仅从本波形窗口移除（保留全局变量胶囊）")
                rm.setStyleSheet("padding: 0px;")
                rm.clicked.connect(lambda _=False, n=name: self.remove_var(n))
                rl.addWidget(rm)

            self.var_list_lay.insertWidget(self.var_list_lay.count() - 1, row)

    def _sync_subplot_controls(self, count: int) -> None:
        c = max(1, min(4, int(count)))
        self.subplot_combo.blockSignals(True)
        self.subplot_combo.setCurrentIndex(c - 1)
        self.subplot_combo.blockSignals(False)
        self.add_subplot_btn.setEnabled(c < 4)
        self.rem_subplot_btn.setEnabled(c > 1)
        self.refresh_var_list()

    def _add_subplot_clicked(self) -> None:
        cur = self.canvas.subplot_count
        if cur < 4:
            self.set_subplot_count(cur + 1)

    def _rem_subplot_clicked(self) -> None:
        cur = self.canvas.subplot_count
        if cur > 1:
            self.canvas.remove_subplot(cur - 1)

    def set_subplot_count(self, count: int) -> None:
        c = max(1, min(4, int(count)))
        if self.subplot_combo.currentIndex() != c - 1:
            self.subplot_combo.setCurrentIndex(c - 1)
        else:
            self.canvas.subplot_count = c
            self._get_cfg()["wave_subplots"] = c
            self._sync_subplot_controls(c)
            self.canvas.update()

    def apply_defaults_from_cfg(self) -> None:
        cfg = self._get_cfg()
        self.style_combo.setCurrentText(str(cfg.get("wave_style", "阶跃")))
        self.hz_spin.setValue(int(cfg.get("default_wave_hz", 200)))
        sc = max(1, min(4, int(cfg.get("wave_subplots", 1))))
        self.canvas.subplot_count = sc
        self._sync_subplot_controls(sc)
        self.norm_chk.blockSignals(True)
        nc = bool(cfg.get("wave_normalize", False))
        self.norm_chk.setChecked(nc)
        self.norm_chk.blockSignals(False)
        self.canvas.force_normalize = nc
        self.refresh_var_list()
        self.canvas.update()

    def apply_theme(self) -> None:
        self.canvas.setAttribute(Qt.WA_OpaquePaintEvent, int(self._get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.canvas._frame_pix = None
        self.canvas._frame_key = (0, 0, 1.0)
        self.canvas._paint_gen += 1
        self._drawer_ctl.sync_theme()
        self._apply_cursor_bar_theme()
        if getattr(self, "_fit_dlg", None) is not None:
            self._fit_dlg.sync_theme()
        if getattr(self, "_spec_dlg", None) is not None:
            self._spec_dlg.sync_theme()
        self.refresh_var_list()
        self.canvas.update()

    def cleanup(self) -> None:
        if getattr(self, "_fit_dlg", None) is not None:
            self._fit_dlg.close()
            self._fit_dlg = None
        if getattr(self, "_spec_dlg", None) is not None:
            self._spec_dlg.close()
            self._spec_dlg = None
        self.canvas.cleanup()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._drawer_ctl.on_resize()

    def _sync_norm_chk(self, checked: bool) -> None:
        self.norm_chk.blockSignals(True)
        self.norm_chk.setChecked(bool(checked))
        self.norm_chk.blockSignals(False)

    def _on_subplot_count(self, idx: int) -> None:
        count = max(1, min(4, int(idx) + 1))
        self.canvas.subplot_count = count
        self._get_cfg()["wave_subplots"] = count
        items = self.canvas._filtered_items(visible_only=False, with_data=False)
        if count > 1 and len(items) >= 2 and all(self.canvas._var_subplot(it) == 0 for it in items):
            for i, it in enumerate(items):
                sp = i % count
                self.canvas.channel_subplot[it.var.name] = sp
                if self.canvas.selected_vars is None:
                    it.subplot_idx = sp
            if self._on_watch_meta is not None:
                self._on_watch_meta()
        self._sync_subplot_controls(count)
        self.canvas.update()

    def _on_norm_toggled(self, checked: bool) -> None:
        self.canvas.force_normalize = bool(checked)
        self._get_cfg()["wave_normalize"] = bool(checked)
        self.canvas.update()

    def _sync_win_spin(self, secs: float) -> None:
        self.win_spin.blockSignals(True)
        self.win_spin.setValue(secs)
        self.win_spin.blockSignals(False)

    def _on_win_spin(self, val: float) -> None:
        self.canvas.win_secs = float(val)
        self.canvas.update()

    def _on_fit(self, checked: bool) -> None:
        self.canvas.fit_width = checked
        self.win_spin.setEnabled(not checked)
        self.canvas.update()

    def _on_style(self, text: str) -> None:
        self.canvas.render_style = text
        self.canvas.update()

    def _on_yscale(self, text: str) -> None:
        self.canvas.yscale_mode = text
        custom = (text == "锁定Y")
        self.ymin_edit.setVisible(custom)
        self.ymax_edit.setVisible(custom)
        self.canvas.update()

    def _on_custom_y(self) -> None:
        try:
            self.canvas.ymin_custom = float(self.ymin_edit.text())
            self.canvas.ymax_custom = float(self.ymax_edit.text())
        except ValueError:
            return
        self.canvas.update()

    def _on_hz(self, val: int) -> None:
        self.canvas.display_hz = float(val)
