"""Full-screen PySide6 3D pose view with multi-object rendering and collapsible config drawer."""

from __future__ import annotations

import hashlib
import math
import multiprocessing as mp
import os
import time
from collections import deque
from concurrent.futures import Future, ProcessPoolExecutor
from pathlib import Path
from typing import Callable

import numpy as np
from PySide6.QtCore import (
    QLineF,
    QPointF,
    QRectF,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QImage,
    QMatrix3x3,
    QMatrix4x4,
    QOffscreenSurface,
    QOpenGLContext,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QSurfaceFormat,
    QVector2D,
    QVector3D,
    QVector4D,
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
    MODE_E1,
    MODE_E3,
    MODE_M4,
    MODE_Q1,
    MODE_Q4,
    MODE_R9,
    PALETTE,
    _MODE_ALIASES,
    _config_path,
    _fnum,
    _fmt_y,
    default_ui_font_family,
    euler_ryp_to_matrix,
    quat_to_matrix,
    trail_points_at,
)
from .mesh3mf import build_mesh_cache_file, load_mesh, write_mesh_cache
from .qt_theme import (
    RightDrawerController,
    ask_open_file,
    choose_color_qt,
    is_widget_geom_animating,
    mono_font,
    paint_cached_canvas_frame,
    paint_canvas_backdrop,
    prepare_canvas_frame_pix,
)


def default_pose_obj() -> dict:
    return {
        "mode": MODE_Q1, "q": "", "qw": "", "qx": "", "qy": "", "qz": "",
        "e": "", "roll": "", "yaw": "", "pitch": "", "r9": "", "m4": "",
        "px": "", "py": "", "pz": "", "size": "0.5",
        "model": "正方体", "fill": "实心", "file": "", "max_tris": "8000",
        "color": "", "trail": "1", "trail_color": "",
    }


def norm_pose_obj(o) -> dict:
    d = default_pose_obj()
    if isinstance(o, dict):
        for k in d:
            if isinstance(o.get(k), str):
                d[k] = o[k]
    d["mode"] = _MODE_ALIASES.get(d["mode"], d["mode"])
    return d


def _shade(col: str, f: float) -> QColor:
    c = QColor(col)
    if not c.isValid():
        c = QColor("#38bdf8")
    r = max(0, min(255, int(c.red() * f)))
    g = max(0, min(255, int(c.green() * f)))
    b = max(0, min(255, int(c.blue() * f)))
    return QColor(r, g, b)


def _prepare_mesh_meta(vs: np.ndarray, tris: np.ndarray, hexc: np.ndarray | list[str] | None) -> dict:
    """Precompute bounding-box corners, unit face normals, RGB array & interleaved VBO data once."""
    vmin = vs.min(axis=0)
    vmax = vs.max(axis=0)
    bounds8 = np.array(
        [[x, y, z] for x in (vmin[0], vmax[0]) for y in (vmin[1], vmax[1]) for z in (vmin[2], vmax[2])],
        dtype=np.float64,
    )
    a = vs[tris[:, 0]]
    b = vs[tris[:, 1]]
    c = vs[tris[:, 2]]
    norms = np.cross(b - a, c - a)
    nn = np.linalg.norm(norms, axis=1)
    nn[nn < 1e-12] = 1.0
    norms = (norms / nn[:, None]).astype(np.float32)

    if hexc is not None and len(hexc) == len(tris):
        if isinstance(hexc, np.ndarray):
            rgb_u8 = np.asarray(hexc, dtype=np.uint8)
        else:
            rgb_u8 = np.array(
                [[int(h[1:3], 16), int(h[3:5], 16), int(h[5:7], 16)] for h in hexc],
                dtype=np.uint8,
            )
    else:
        rgb_u8 = np.tile(np.array([[128, 140, 165]], dtype=np.uint8), (len(tris), 1))
    rgb_f = (rgb_u8.astype(np.float32)) / 255.0

    v_tri = vs[tris].astype(np.float32)
    n_tri = np.repeat(norms[:, None, :], 3, axis=1)
    c_tri = np.repeat(rgb_f[:, None, :], 3, axis=1)
    tri_buf = np.ascontiguousarray(np.concatenate((v_tri, n_tri, c_tri), axis=2).reshape(-1, 9))
    return {
        "bounds8": bounds8,
        "norms": norms,
        "rgb_u8": rgb_u8,
        "tri_buf": tri_buf,
        "edge_buf": None,
        "n_tris": int(len(tris)),
    }


def _mesh_edge_buf(vs: np.ndarray, tris: np.ndarray, meta: dict) -> np.ndarray:
    buf = meta.get("edge_buf")
    if buf is not None:
        return buf
    e01 = tris[:, [0, 1]]
    e12 = tris[:, [1, 2]]
    e20 = tris[:, [2, 0]]
    edges = np.sort(np.vstack((e01, e12, e20)), axis=1)
    uniq = np.unique(edges, axis=0)
    buf = np.ascontiguousarray(vs[uniq].astype(np.float32).reshape(-1, 3))
    meta["edge_buf"] = buf
    return buf


class _GLMeshRenderer:
    """Offscreen 4x-MSAA OpenGL 3.3 Core VBO renderer for high-FPS 3D mesh visualization."""

    _VS = """#version 330 core
    layout(location = 0) in vec3 a_pos;
    layout(location = 1) in vec3 a_norm;
    layout(location = 2) in vec3 a_col;
    uniform mat4 u_mvp;
    uniform mat3 u_obj_rot;
    uniform vec3 u_view_ny;
    uniform vec3 u_light;
    uniform vec4 u_ovr_rgba;
    uniform vec2 u_flags;
    out vec3 v_col;
    void main() {
        gl_Position = u_mvp * vec4(a_pos, 1.0);
        if (u_flags.x > 0.5) {
            v_col = u_ovr_rgba.rgb;
        } else {
            vec3 wn = normalize(u_obj_rot * a_norm);
            float view_ny = dot(u_view_ny, a_norm);
            float sh = 0.50 + 0.44 * abs(dot(wn, u_light)) + 0.08 * max(0.0, -view_ny);
            vec3 base = (u_ovr_rgba.a > 0.5) ? u_ovr_rgba.rgb : a_col;
            v_col = clamp(base * sh, 0.0, 1.0);
        }
    }"""

    _FS = """#version 330 core
    in vec3 v_col;
    out vec4 frag;
    void main() {
        frag = vec4(v_col, 1.0);
    }"""

    def __init__(self) -> None:
        self._ready: bool | None = None
        self._ctx: QOpenGLContext | None = None
        self._surf: QOffscreenSurface | None = None
        self._prog: QOpenGLShaderProgram | None = None
        self._fbo: QOpenGLFramebufferObject | None = None
        self._fbo_w = 0
        self._fbo_h = 0
        self._vaos: dict[int, dict] = {}
        self._locs: dict[str, int] = {}
        self._light_vec = QVector3D(0.35, -0.55, 0.75).normalized()

    def _ensure_init(self) -> bool:
        if self._ready is not None:
            return self._ready
        try:
            ctx = None
            surf = None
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
                if s.isValid() and c.makeCurrent(s):
                    ctx, surf = c, s
                    break
            if ctx is None or surf is None:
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
                self._ctx = ctx
                self._surf = surf
                self._prog = prog
                self._fbo = fbo
                self._fbo_w, self._fbo_h = 256, 256
                self._locs = {
                    n: prog.uniformLocation(n)
                    for n in ("u_mvp", "u_obj_rot", "u_view_ny", "u_light", "u_ovr_rgba", "u_flags")
                }
                self._ready = True
                return True
            finally:
                ctx.doneCurrent()
        except Exception:  # noqa: BLE001
            self._ready = False
            return False

    def _make_fbo(self, w: int, h: int) -> QOpenGLFramebufferObject | None:
        fmt = QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QOpenGLFramebufferObject.Depth)
        fmt.setSamples(4)
        fbo = QOpenGLFramebufferObject(w, h, fmt)
        if not fbo.isValid():
            fmt.setSamples(0)
            fbo = QOpenGLFramebufferObject(w, h, fmt)
        return fbo

    def _get_gpu_entry(self, key: int, vs: np.ndarray, tris: np.ndarray, meta: dict, wireframe: bool) -> dict:
        entry = self._vaos.get(key)
        if entry is None:
            if len(self._vaos) > 32:
                self._clear_vaos()
            tri_buf: np.ndarray = meta["tri_buf"]
            vao = QOpenGLVertexArrayObject()
            vao.create()
            vao.bind()
            vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
            vbo.create()
            vbo.bind()
            vbo.allocate(tri_buf.tobytes(), tri_buf.nbytes)
            assert self._prog is not None
            self._prog.enableAttributeArray(0)
            self._prog.setAttributeBuffer(0, 0x1406, 0, 3, 36)
            self._prog.enableAttributeArray(1)
            self._prog.setAttributeBuffer(1, 0x1406, 12, 3, 36)
            self._prog.enableAttributeArray(2)
            self._prog.setAttributeBuffer(2, 0x1406, 24, 3, 36)
            vao.release()
            entry = {
                "tri_vao": vao,
                "tri_vbo": vbo,
                "tri_cnt": int(len(tri_buf)),
                "edge_vao": None,
                "edge_vbo": None,
                "edge_cnt": 0,
            }
            self._vaos[key] = entry
        if wireframe and entry["edge_vao"] is None:
            ebuf = _mesh_edge_buf(vs, tris, meta)
            e_vao = QOpenGLVertexArrayObject()
            e_vao.create()
            e_vao.bind()
            e_vbo = QOpenGLBuffer(QOpenGLBuffer.VertexBuffer)
            e_vbo.create()
            e_vbo.bind()
            e_vbo.allocate(ebuf.tobytes(), ebuf.nbytes)
            assert self._prog is not None
            self._prog.enableAttributeArray(0)
            self._prog.setAttributeBuffer(0, 0x1406, 0, 3, 12)
            self._prog.disableAttributeArray(1)
            self._prog.disableAttributeArray(2)
            e_vao.release()
            entry["edge_vao"] = e_vao
            entry["edge_vbo"] = e_vbo
            entry["edge_cnt"] = int(len(ebuf))
        return entry

    def _clear_vaos(self) -> None:
        for entry in self._vaos.values():
            for k in ("tri_vbo", "tri_vao", "edge_vbo", "edge_vao"):
                obj = entry.get(k)
                if obj is not None:
                    obj.destroy()
        self._vaos.clear()

    def render_batch(self, draws: list[dict], rw: int, rh: int) -> QImage | None:
        """Render multiple mesh draws into a single shared 4x-MSAA FBO with one GL readback."""
        if not draws or not self._ensure_init():
            return None
        assert self._ctx is not None and self._surf is not None and self._prog is not None
        if not self._ctx.makeCurrent(self._surf):
            return None
        try:
            need_w = max(64, ((rw + 63) // 64) * 64)
            need_h = max(64, ((rh + 63) // 64) * 64)
            if (
                self._fbo is None
                or rw > self._fbo_w
                or rh > self._fbo_h
                or self._fbo_w > need_w * 2 + 256
                or self._fbo_h > need_h * 2 + 256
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
            gl.glEnable(0x0B71)  # GL_DEPTH_TEST
            gl.glDisable(0x0B44)  # GL_CULL_FACE
            gl.glClearColor(0.0, 0.0, 0.0, 0.0)
            gl.glClear(0x4000 | 0x0100)  # COLOR | DEPTH

            self._prog.bind()
            locs = self._locs
            self._prog.setUniformValue(locs["u_light"], self._light_vec)
            for item in draws:
                wire = bool(item["wireframe"])
                entry = self._get_gpu_entry(
                    item["mesh_key"], item["vs"], item["tris"], item["meta"], wire,
                )
                mvp = np.asarray(item["mvp"], dtype=np.float32)
                obj_rot = np.asarray(item["obj_rot"], dtype=np.float32)
                vny = item["view_ny_row"]
                ovr = item["override_rgb"]
                self._prog.setUniformValue(locs["u_mvp"], QMatrix4x4(mvp.ravel().tolist()))
                self._prog.setUniformValue(locs["u_obj_rot"], QMatrix3x3(obj_rot.ravel().tolist()))
                self._prog.setUniformValue(locs["u_view_ny"], QVector3D(float(vny[0]), float(vny[1]), float(vny[2])))
                self._prog.setUniformValue(
                    locs["u_ovr_rgba"],
                    QVector4D(ovr[0], ovr[1], ovr[2], 1.0 if item["use_override"] else 0.0),
                )
                self._prog.setUniformValue(locs["u_flags"], QVector2D(1.0 if wire else 0.0, 0.0))

                if wire and entry["edge_vao"] is not None:
                    entry["edge_vao"].bind()
                    gl.glDrawArrays(0x0001, 0, entry["edge_cnt"])  # GL_LINES
                    entry["edge_vao"].release()
                else:
                    entry["tri_vao"].bind()
                    gl.glDrawArrays(0x0004, 0, entry["tri_cnt"])  # GL_TRIANGLES
                    entry["tri_vao"].release()

            self._prog.release()
            gl.glDisable(0x0C11)
            img = self._fbo.toImage(False)
            self._fbo.release()
            return img
        except Exception:  # noqa: BLE001
            return None
        finally:
            self._ctx.doneCurrent()

    def render_mesh(
        self,
        mesh_key: int,
        vs: np.ndarray,
        tris: np.ndarray,
        meta: dict,
        mvp_mat: np.ndarray,
        obj_rot: np.ndarray,
        view_ny_row: np.ndarray,
        rw: int,
        rh: int,
        wireframe: bool,
        use_override: bool,
        override_rgb: tuple[float, float, float],
    ) -> QImage | None:
        return self.render_batch([{
            "mesh_key": mesh_key,
            "vs": vs,
            "tris": tris,
            "meta": meta,
            "mvp": mvp_mat,
            "obj_rot": obj_rot,
            "view_ny_row": view_ny_row,
            "wireframe": wireframe,
            "use_override": use_override,
            "override_rgb": override_rgb,
        }], rw, rh)

    def cleanup(self) -> None:
        if self._ctx is not None and self._surf is not None and self._ctx.makeCurrent(self._surf):
            try:
                self._clear_vaos()
                self._fbo = None
                self._prog = None
            finally:
                self._ctx.doneCurrent()
        self._ready = False


class PoseCanvasWidget(QWidget):
    """QPainter 3D orthographic projection canvas (left-drag rotate, right-drag pan, wheel zoom)."""

    def __init__(self, pose_view: "PoseView", on_fps: Callable[[int], None] | None = None) -> None:
        super().__init__()
        self.setAttribute(Qt.WA_OpaquePaintEvent, int(pose_view.get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.setFocusPolicy(Qt.ClickFocus)
        self._pv = pose_view
        self._on_fps = on_fps
        self.az = -60.0
        self.el = 25.0
        self.panx = 0.0
        self.pany = 0.0
        self._drag_rot: tuple[float, float] | None = None
        self._drag_pan: tuple[float, float] | None = None
        self._drag_trail_pick: bool = False
        self._trail_pick_pts: list[tuple[int, float, float, float, QColor]] = []
        self._hover_trail_pt: tuple[int, float, float, float, QColor] | None = None
        self.setMouseTracking(True)
        self.pose_cost = 0.0
        self._frame_pix: QPixmap | None = None
        self._frame_key: tuple[int, int, float] = (0, 0, 1.0)
        self._paint_gen: int = 0
        self._fps_t0 = time.monotonic()
        self._fps_n = 0
        self._gl = _GLMeshRenderer()
        self._sphere_geom_cache: dict[int, tuple] = {}
        self._font_axis = mono_font(9, QFont.Bold)
        self._font_tick = mono_font(7)
        self._font_info: tuple[str, QFont] | None = None

    def _get_sphere_geom(self, img_sz: int):
        cached = self._sphere_geom_cache.get(img_sz)
        if cached is not None:
            return cached
        coords = np.linspace(-1.0, 1.0, img_sz, dtype=np.float32)
        ug, vg = np.meshgrid(coords, -coords)
        d2 = ug * ug + vg * vg
        inside = d2 <= 1.0
        nz_cam_y = -np.sqrt(np.maximum(0.0, 1.0 - d2))
        dist_px = (1.0 - np.sqrt(np.maximum(0.0, d2))) * (img_sz * 0.5)
        alpha_u8 = np.where(inside | (dist_px > -0.7), np.clip(dist_px + 0.65, 0.0, 1.0) * 255.0, 0.0)
        alpha_u8 = np.clip(alpha_u8, 0.0, 255.0).astype(np.uint8)
        if len(self._sphere_geom_cache) >= 16:
            self._sphere_geom_cache.clear()
        geom = (ug, vg, nz_cam_y, alpha_u8)
        self._sphere_geom_cache[img_sz] = geom
        return geom

    def cleanup(self) -> None:
        self._gl.cleanup()

    def _tick_fps(self) -> None:
        self._fps_n += 1
        t2 = time.monotonic()
        if t2 - self._fps_t0 >= 0.5:
            fps = int(self._fps_n / (t2 - self._fps_t0))
            self._fps_n = 0
            self._fps_t0 = t2
            if self._on_fps is not None:
                self._on_fps(fps)

    def _pick_trail_near(self, x: float, y: float, max_r: float = 11.0):
        best = None
        best_d2 = max_r * max_r
        for pt in self._trail_pick_pts:
            dx = pt[2] - x
            dy = pt[3] - y
            d2 = dx * dx + dy * dy
            if d2 <= best_d2:
                best_d2 = d2
                best = pt
        return best

    def mousePressEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        if event.button() == Qt.LeftButton:
            replay_on, _ = self._pv.replay_state()
            alt = bool(event.modifiers() & Qt.AltModifier)
            if replay_on or alt:
                hit = self._pick_trail_near(pos.x(), pos.y(), 24.0 if alt else 10.0)
                if hit is not None:
                    self._drag_trail_pick = True
                    self._hover_trail_pt = hit
                    self.setCursor(Qt.PointingHandCursor)
                    self._pv.seek_replay_time(hit[1])
                    return
            self._drag_rot = (pos.x(), pos.y())
            self.setCursor(Qt.ClosedHandCursor)
        elif event.button() == Qt.RightButton:
            self._drag_pan = (pos.x(), pos.y())
            self.setCursor(Qt.SizeAllCursor)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._drag_rot = None
            self._drag_trail_pick = False
        elif event.button() == Qt.RightButton:
            self._drag_pan = None
        self.unsetCursor()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position()
        if self._drag_trail_pick:
            hit = self._pick_trail_near(pos.x(), pos.y(), 120.0)
            if hit is not None:
                self._hover_trail_pt = hit
                self._pv.seek_replay_time(hit[1])
            return
        if self._drag_rot is not None:
            x0, y0 = self._drag_rot
            self.az = (self.az + (pos.x() - x0) * 0.6) % 360.0
            self.el = max(-89.0, min(89.0, self.el + (pos.y() - y0) * 0.6))
            self._drag_rot = (pos.x(), pos.y())
            self.update()
        elif self._drag_pan is not None:
            x0, y0 = self._drag_pan
            self.panx += pos.x() - x0
            self.pany += pos.y() - y0
            self._drag_pan = (pos.x(), pos.y())
            self.update()
        else:
            replay_on, _ = self._pv.replay_state()
            hit = self._pick_trail_near(pos.x(), pos.y(), 10.0) if (replay_on or (event.modifiers() & Qt.AltModifier)) else None
            if hit != self._hover_trail_pt:
                self._hover_trail_pt = hit
                if hit is not None:
                    self.setCursor(Qt.PointingHandCursor)
                else:
                    self.unsetCursor()
                self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        if self._hover_trail_pt is not None:
            self._hover_trail_pt = None
            self.unsetCursor()
            self.update()

    def wheelEvent(self, event) -> None:  # noqa: N802
        dy = event.angleDelta().y()
        if dy == 0:
            return
        self._pv.zoom_world(0.85 if dy > 0 else 1.15)

    def paintEvent(self, _event) -> None:  # noqa: N802
        w, h = self.width(), self.height()
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        pw, ph = max(1, int(round(w * dpr))), max(1, int(round(h * dpr)))
        if paint_cached_canvas_frame(self, pw, ph, dpr):
            return

        t0 = time.monotonic()
        cfg = self._pv.get_cfg()
        anim_fast = is_widget_geom_animating(self, for_backdrop=True)
        prepare_canvas_frame_pix(self, cfg, pw, ph, dpr)
        p = QPainter(self._frame_pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        paint_canvas_backdrop(p, QRectF(0.0, 0.0, float(w), float(h)), cfg, fast=anim_fast)
        if w < 60 or h < 60:
            p.end()
            sp = QPainter(self)
            sp.drawPixmap(0, 0, self._frame_pix)
            return

        fg = QColor(cfg.get("plot_fg", "#ededf0"))
        muted = QColor(cfg.get("muted", "#8a8a98"))
        gridc = QColor(cfg.get("grid", "#20202a"))

        self._pv.store_current()
        items = self._pv.solve_all_objects()
        sel = max(0, min(self._pv.pose_sel, len(items) - 1)) if items else -1

        lim_x, lim_y, lim_z = self._pv.axis_limits()
        bounds_mid = np.array([
            (lim_x[0] + lim_x[1]) / 2.0,
            (lim_y[0] + lim_y[1]) / 2.0,
            (lim_z[0] + lim_z[1]) / 2.0,
        ])
        span = max(lim_x[1] - lim_x[0], lim_y[1] - lim_y[0], lim_z[1] - lim_z[0]) or 1.0
        scale = 0.36 * min(w, h) / span

        fidx = self._pv.follow_idx
        following = (0 <= fidx < len(items))
        cam_center = np.asarray(items[fidx][2], dtype=float) if following else bounds_mid
        rot_follow = bool(following and self._pv.follow_rot and items[fidx][3] is not None)
        R_cam = items[fidx][3] if rot_follow else np.eye(3)
        R_view = R_cam.T
        tick_step = span / 5.0
        # Main world coordinate axes stay fixed at bounds_mid (do not translate with followed object)
        ax_mid = bounds_mid

        az, el = math.radians(self.az), math.radians(self.el)
        ca, sa = math.cos(az), math.sin(az)
        ce, se = math.cos(el), math.sin(el)
        R_ae = np.array([
            [ca, -sa, 0.0],
            [ce * sa, ce * ca, -se],
            [se * sa, se * ca, ce],
        ], dtype=np.float64)
        R_ae_Tcam = (R_ae @ R_view) if rot_follow else R_ae

        def proj_dir(vec):
            v = R_view @ vec if rot_follow else vec
            x1 = v[0] * ca - v[1] * sa
            y1 = v[0] * sa + v[1] * ca
            z1 = v[2]
            y2 = y1 * ce - z1 * se
            z2 = y1 * se + z1 * ce
            return x1, y2, z2

        def proj(pt):
            return proj_dir(pt - cam_center)

        cx = w / 2.0 + self.panx
        cy = h / 2.0 + self.pany

        def sx(pt) -> tuple[float, float]:
            x1, _y2, z2 = proj(pt)
            return cx + x1 * scale, cy - z2 * scale

        def line3d(a, b, col: QColor, width: float = 1.0) -> None:
            ax, ay = sx(a)
            bx, by = sx(b)
            p.setPen(QPen(col, width))
            p.drawLine(QPointF(ax, ay), QPointF(bx, by))

        axcol = (QColor("#ef4444"), QColor("#22c55e"), QColor("#38bdf8"))
        ax_ext = span * 1.2
        p.setFont(self._font_axis)
        for i in range(3):
            lo = np.array(ax_mid)
            hi = np.array(ax_mid)
            lo[i] = ax_mid[i] - ax_ext
            hi[i] = ax_mid[i] + ax_ext
            line3d(lo, hi, gridc, 1.0)
            lab = np.array(ax_mid)
            lab[i] = ax_mid[i] + ax_ext + span * 0.03
            lx, ly = sx(lab)
            p.setPen(axcol[i])
            p.drawText(QPointF(lx - 4, ly + 4), "XYZ"[i])

        # Axis ticks on fixed main world axes (screen-space perpendicular handles any camera R_cam)
        e_ax = (np.array([1.0, 0.0, 0.0]), np.array([0.0, 1.0, 0.0]), np.array([0.0, 0.0, 1.0]))
        p.setFont(self._font_tick)
        p0_scr = np.array(sx(ax_mid))
        for i in range(3):
            p1_scr = np.array(sx(ax_mid + e_ax[i]))
            ax_vec = p1_scr - p0_scr
            ax_len = float(np.linalg.norm(ax_vec))
            if ax_len < 1e-6:
                continue
            ps = np.array([-ax_vec[1] / ax_len, ax_vec[0] / ax_len])
            for k in range(-2, 3):
                tv = ax_mid[i] + tick_step * k
                pt = np.array(ax_mid)
                pt[i] = tv
                x0, y0 = sx(pt)
                p.setPen(QPen(gridc, 1.0))
                p.drawLine(
                    QPointF(x0 - ps[0] * 3.0, y0 - ps[1] * 3.0),
                    QPointF(x0 + ps[0] * 3.0, y0 + ps[1] * 3.0),
                )
                p.setPen(muted)
                p.drawText(QPointF(x0 + ps[0] * 7.0, y0 + ps[1] * 7.0 + 3.0), _fmt_y(tv, span))

        # Trails (live ring or exact timestamped Time Machine replay slice)
        now_t = time.monotonic()
        paused = bool(self._pv._paused)
        replay_on, replay_t = self._pv.replay_state()
        self._trail_pick_pts = []
        for idx, d, pos, _R, _wait in items:
            try:
                tsec = min(60.0, max(0.1, float(str(d.get("trail", "1")) or "1")))
            except ValueError:
                tsec = 1.0
            tc = QColor(d.get("trail_color") or PALETTE[idx % len(PALETTE)])
            if replay_on and replay_t is not None:
                pts_seq = self._pv.replay_trail_for(d, replay_t, tsec)
                if len(pts_seq) >= 2:
                    t_arr = [pt_t for pt_t, _ in pts_seq]
                    pts_w = np.array([pp for _, pp in pts_seq], dtype=np.float64)
                    pts_c = (pts_w - cam_center) @ R_ae_Tcam.T
                    sx_arr = cx + pts_c[:, 0] * scale
                    sy_arr = cy - pts_c[:, 2] * scale
                    p.setPen(QPen(tc, 1.8))
                    sxl = sx_arr.tolist()
                    syl = sy_arr.tolist()
                    p.drawPolyline(QPolygonF([QPointF(px, py) for px, py in zip(sxl, syl)]))
                    for tk, pxk, pyk in zip(t_arr, sxl, syl):
                        self._trail_pick_pts.append((idx, float(tk), float(pxk), float(pyk), tc))
            else:
                tr = self._pv.obj_trails.setdefault(idx, deque())
                if not paused:
                    tr.append((now_t, np.asarray(pos, dtype=float).copy()))
                    while tr and now_t - tr[0][0] > tsec:
                        tr.popleft()
                if len(tr) >= 2:
                    p.setPen(QPen(tc, 1.4))
                    pts_w = np.array([pp for _, pp in tr], dtype=np.float64)
                    pts_c = (pts_w - cam_center) @ R_ae_Tcam.T
                    sx_arr = cx + pts_c[:, 0] * scale
                    sy_arr = cy - pts_c[:, 2] * scale
                    p.drawPolyline(QPolygonF([QPointF(px, py) for px, py in zip(sx_arr.tolist(), sy_arr.tolist())]))
                live_t = self._pv.latest_watch_time(d)
                if live_t is not None:
                    pts_seq = self._pv.replay_trail_for(d, live_t, tsec)
                    if pts_seq:
                        t_arr = [pt_t for pt_t, _ in pts_seq]
                        pts_w = np.array([pp for _, pp in pts_seq], dtype=np.float64)
                        pts_c = (pts_w - cam_center) @ R_ae_Tcam.T
                        sxl = (cx + pts_c[:, 0] * scale).tolist()
                        syl = (cy - pts_c[:, 2] * scale).tolist()
                        for tk, pxk, pyk in zip(t_arr, sxl, syl):
                            self._trail_pick_pts.append((idx, float(tk), float(pxk), float(pyk), tc))

        light = np.array([0.35, -0.55, 0.75])
        light = light / np.linalg.norm(light)

        def _obj_size_half(d: dict) -> tuple[float, float]:
            try:
                size = abs(float(str(d.get("size", "0.5")) or "0.5"))
            except ValueError:
                size = 0.5
            size = max(0.02, min(size, span * 4.0))
            return size, size / 2.0

        def _draw_axes(pos: np.ndarray, R: np.ndarray, half: float) -> None:
            alen = max(half * 1.7, span * 0.06)
            for axis in range(3):
                line3d(pos, pos + R[:, axis] * alen, axcol[axis], 2.2)

        def _draw_mesh_cpu(m: dict) -> None:
            vs = m["vs"]
            tris = m["tris"]
            meta = m["meta"]
            M_model = m["M_model"]
            t_model = m["t_model"]
            R = m["R"]
            v_cam = vs @ M_model.T + t_model
            px_arr = cx + v_cam[:, 0] * scale
            py_arr = cy - v_cam[:, 2] * scale
            y2 = v_cam[:, 1]
            ax_, ay_ = px_arr[tris[:, 0]], py_arr[tris[:, 0]]
            bx_, by_ = px_arr[tris[:, 1]], py_arr[tris[:, 1]]
            cx_, cy_ = px_arr[tris[:, 2]], py_arr[tris[:, 2]]
            area2 = (bx_ - ax_) * (cy_ - ay_) - (by_ - ay_) * (cx_ - ax_)
            keep = area2 < 0
            if not keep.any():
                keep = np.ones_like(keep, dtype=bool)
            tri_order = np.argsort(y2[tris].mean(axis=1))[::-1]
            tri_order = tri_order[keep[tri_order]]
            wn = meta["norms"] @ R.T
            sh = 0.55 + 0.45 * np.abs(wn @ light)
            if not m["use_ovr"]:
                shaded = np.clip(meta["rgb_u8"].astype(np.float32) * sh[:, None], 0.0, 255.0).astype(np.uint8)
            else:
                ovr_q = m["ovr_q"]
                base_u8 = np.array([ovr_q.red(), ovr_q.green(), ovr_q.blue()], dtype=np.float32)
                shaded = np.clip(base_u8[None, :] * sh[:, None], 0.0, 255.0).astype(np.uint8)
            p.save()
            p.setRenderHint(QPainter.Antialiasing, False)
            p.setPen(Qt.NoPen)
            for tk in tri_order:
                i0, i1, i2 = tris[tk]
                r_, g_, b_ = int(shaded[tk, 0]), int(shaded[tk, 1]), int(shaded[tk, 2])
                p.setBrush(QColor(r_, g_, b_))
                p.drawPolygon(QPolygonF([
                    QPointF(px_arr[i0], py_arr[i0]),
                    QPointF(px_arr[i1], py_arr[i1]),
                    QPointF(px_arr[i2], py_arr[i2]),
                ]))
            p.restore()

        def draw_object(d: dict, pos: np.ndarray, R: np.ndarray, default_col: str) -> None:
            col = d.get("color") or default_col
            size, half = _obj_size_half(d)
            model = d.get("model", "正方体")
            fill = d.get("fill", "实心")

            if model == "正方体":
                cs = {
                    k: pos + R @ (np.array(k, dtype=float) * half)
                    for k in ((x, y, z) for x in (-1, 1) for y in (-1, 1) for z in (-1, 1))
                }
                if fill == "实心":
                    faces = [
                        [(-1, -1, -1), (-1, 1, -1), (-1, 1, 1), (-1, -1, 1)],
                        [(1, -1, -1), (1, -1, 1), (1, 1, 1), (1, 1, -1)],
                        [(-1, -1, -1), (-1, -1, 1), (1, -1, 1), (1, -1, -1)],
                        [(-1, 1, -1), (1, 1, -1), (1, 1, 1), (-1, 1, 1)],
                        [(-1, -1, -1), (1, -1, -1), (1, 1, -1), (-1, 1, -1)],
                        [(-1, -1, 1), (-1, 1, 1), (1, 1, 1), (1, -1, 1)],
                    ]
                    faces.sort(key=lambda f: sum(proj(cs[k])[1] for k in f) / 4.0, reverse=True)
                    for f in faces:
                        p0, p1, p2 = cs[f[0]], cs[f[1]], cs[f[2]]
                        n = np.cross(p1 - p0, p2 - p0)
                        nn = float(np.linalg.norm(n))
                        if nn > 1e-12:
                            n = n / nn
                        lf = 0.55 + 0.45 * abs(float(n @ light))
                        poly = QPolygonF([QPointF(*sx(cs[k])) for k in f])
                        p.setBrush(_shade(col, lf))
                        p.setPen(QPen(_shade(col, 0.45), 1.0))
                        p.drawPolygon(poly)
                else:
                    keys = list(cs.keys())
                    for a in keys:
                        for b in keys:
                            if a < b and sum(1 for ii in range(3) if a[ii] != b[ii]) == 1:
                                line3d(cs[a], cs[b], QColor(col), 1.3)
            elif model == "球":
                X, Y = sx(pos)
                center_cam_y = proj(pos)[1]
                r = max(3.0, scale * half)
                base_col = QColor(col)

                # Local 3D great circles transformed by body rotation R and camera proj()
                n_seg = 40
                ang = np.linspace(0.0, 2.0 * math.pi, n_seg, endpoint=False)
                ca_arr, sa_arr = np.cos(ang), np.sin(ang)

                def _draw_circle3d(local_pts: np.ndarray, front_pen: QPen, back_pen: QPen | None) -> None:
                    rel_cam = (pos - cam_center) @ R_ae_Tcam.T + (local_pts @ (R_ae_Tcam @ R).T)
                    sx_pts = cx + rel_cam[:, 0] * scale
                    sy_pts = cy - rel_cam[:, 2] * scale
                    dy_pts = rel_cam[:, 1] - center_cam_y
                    sx_l = sx_pts.tolist()
                    sy_l = sy_pts.tolist()
                    dy_l = dy_pts.tolist()
                    thresh = 0.02 * half
                    front_segs: list[QLineF] = []
                    back_segs: list[QLineF] = []
                    for i in range(n_seg):
                        j = (i + 1) % n_seg
                        seg = QLineF(sx_l[i], sy_l[i], sx_l[j], sy_l[j])
                        if 0.5 * (dy_l[i] + dy_l[j]) <= thresh:
                            front_segs.append(seg)
                        elif back_pen is not None:
                            back_segs.append(seg)
                    if back_segs and back_pen is not None:
                        p.setPen(back_pen)
                        p.drawLines(back_segs)
                    if front_segs:
                        p.setPen(front_pen)
                        p.drawLines(front_segs)

                if fill == "实心":
                    # True 3D per-pixel normal shading with symmetric fixed-world studio light
                    lx, ly, lz = proj_dir(light)
                    V = np.array([0.0, -1.0, 0.0], dtype=np.float32)
                    L1 = np.array([lx, ly, lz], dtype=np.float32)
                    L2 = -L1
                    H1 = L1 + V
                    h1n = float(np.linalg.norm(H1))
                    if h1n > 1e-6:
                        H1 /= h1n
                    H2 = L2 + V
                    h2n = float(np.linalg.norm(H2))
                    if h2n > 1e-6:
                        H2 /= h2n

                    img_sz = max(16, min(168, int(round(r * 2.0)) + 4))
                    ug, vg, nz_cam_y, alpha_u8 = self._get_sphere_geom(img_sz)

                    # Outward 3D normal in camera basis (x1 right, y2 into screen, z2 up)
                    dot1 = ug * L1[0] + nz_cam_y * L1[1] + vg * L1[2]
                    diff = (
                        0.36
                        + 0.16 * (-nz_cam_y)
                        + 0.48 * np.maximum(0.0, dot1)
                        + 0.44 * np.maximum(0.0, -dot1)
                    )
                    ndh1 = np.maximum(0.0, ug * H1[0] + nz_cam_y * H1[1] + vg * H1[2])
                    ndh2 = np.maximum(0.0, ug * H2[0] + nz_cam_y * H2[1] + vg * H2[2])
                    spec = 0.42 * (ndh1 ** 28) + 0.36 * (ndh2 ** 28)

                    rgb = np.array([base_col.red(), base_col.green(), base_col.blue()], dtype=np.float32)
                    col_img = rgb[None, None, :] * diff[:, :, None] + spec[:, :, None] * 255.0

                    rgba = np.empty((img_sz, img_sz, 4), dtype=np.uint8)
                    rgba[:, :, :3] = np.clip(col_img, 0.0, 255.0).astype(np.uint8)
                    rgba[:, :, 3] = alpha_u8
                    qimg = QImage(rgba.data, img_sz, img_sz, img_sz * 4, QImage.Format_RGBA8888)
                    p.drawImage(QRectF(X - r, Y - r, 2.0 * r, 2.0 * r), qimg)

                    # Subtle R-rotated front-hemisphere seam lines so pose rotation is clear
                    seam_col = _shade(col, 1.32)
                    seam_col.setAlpha(90)
                    seam_pen = QPen(seam_col, 1.0)
                    zeros = np.zeros_like(ang)
                    for local_pts in (
                        np.column_stack((ca_arr * half, sa_arr * half, zeros)),
                        np.column_stack((ca_arr * half, zeros, sa_arr * half)),
                        np.column_stack((zeros, ca_arr * half, sa_arr * half)),
                    ):
                        _draw_circle3d(local_pts, seam_pen, None)
                else:
                    # 3D wireframe globe: horizon silhouette + R-rotated great circles & latitudes
                    p.setBrush(Qt.NoBrush)
                    sil_col = QColor(base_col)
                    sil_col.setAlpha(115)
                    p.setPen(QPen(sil_col, 1.0))
                    p.drawEllipse(QPointF(X, Y), r, r)

                    front_main = QColor(base_col)
                    front_main.setAlpha(235)
                    back_main = QColor(base_col)
                    back_main.setAlpha(65)
                    front_pen = QPen(front_main, 1.35)
                    back_pen = QPen(back_main, 0.9)

                    zeros = np.zeros_like(ang)
                    for local_pts in (
                        np.column_stack((ca_arr * half, sa_arr * half, zeros)),
                        np.column_stack((ca_arr * half, zeros, sa_arr * half)),
                        np.column_stack((zeros, ca_arr * half, sa_arr * half)),
                    ):
                        _draw_circle3d(local_pts, front_pen, back_pen)

                    lat_front = QColor(base_col)
                    lat_front.setAlpha(155)
                    lat_back = QColor(base_col)
                    lat_back.setAlpha(45)
                    lat_fpen = QPen(lat_front, 1.0)
                    lat_bpen = QPen(lat_back, 0.75)
                    z_off = 0.55 * half
                    r_lat = math.sqrt(max(0.0, 1.0 - 0.55 * 0.55)) * half
                    for sign in (-1.0, 1.0):
                        z_arr = np.full_like(ang, sign * z_off)
                        _draw_circle3d(
                            np.column_stack((ca_arr * r_lat, sa_arr * r_lat, z_arr)),
                            lat_fpen,
                            lat_bpen,
                        )

            _draw_axes(pos, R, half)

        mesh_batch: list[dict] = []

        def flush_mesh_batch() -> None:
            if not mesh_batch:
                return
            gl_items = [m for m in mesh_batch if (m["ix1"] - m["ix0"]) >= 2 and (m["iy1"] - m["iy0"]) >= 2]
            if gl_items:
                ux0 = min(m["ix0"] for m in gl_items)
                uy0 = min(m["iy0"] for m in gl_items)
                ux1 = max(m["ix1"] for m in gl_items)
                uy1 = max(m["iy1"] for m in gl_items)
                bw, bh = ux1 - ux0, uy1 - uy0
                rw = max(2, min(4096, int(math.ceil(bw * dpr))))
                rh = max(2, min(4096, int(math.ceil(bh * dpr))))
                lw, lh = rw / dpr, rh / dpr
                y2_min = min(m["y2_min"] for m in gl_items)
                y2_max = max(m["y2_max"] for m in gl_items)
                d_mid = 0.5 * (y2_min + y2_max)
                d_half = max(1e-4, 0.55 * (y2_max - y2_min))
                sx_f = 2.0 * scale / lw
                sy_f = -2.0 * scale / lh
                inv_dh = 1.0 / d_half
                draws: list[dict] = []
                for m in gl_items:
                    Mm = m["M_model"]
                    tm = m["t_model"]
                    mvp = np.array([
                        [sx_f * Mm[0, 0], sx_f * Mm[0, 1], sx_f * Mm[0, 2], 2.0 * (cx + tm[0] * scale - ux0) / lw - 1.0],
                        [sy_f * Mm[2, 0], sy_f * Mm[2, 1], sy_f * Mm[2, 2], 2.0 * (cy - tm[2] * scale - uy0) / lh - 1.0],
                        [Mm[1, 0] * inv_dh, Mm[1, 1] * inv_dh, Mm[1, 2] * inv_dh, (tm[1] - d_mid) * inv_dh],
                        [0.0, 0.0, 0.0, 1.0],
                    ], dtype=np.float32)
                    draws.append({
                        "mesh_key": m["mesh_key"],
                        "vs": m["vs"],
                        "tris": m["tris"],
                        "meta": m["meta"],
                        "mvp": mvp,
                        "obj_rot": m["R"],
                        "view_ny_row": m["view_ny_row"],
                        "wireframe": m["wire"],
                        "use_override": m["use_ovr"],
                        "override_rgb": m["ovr_rgb"],
                    })
                img = self._gl.render_batch(draws, rw, rh)
                if img is not None:
                    p.drawImage(
                        QRectF(float(ux0), float(uy0), lw, lh),
                        img,
                        QRectF(0.0, 0.0, float(rw), float(rh)),
                    )
                else:
                    for m in gl_items:
                        _draw_mesh_cpu(m)
            for m in mesh_batch:
                _draw_axes(m["pos"], m["R"], m["half"])
            mesh_batch.clear()

        order = sorted(range(len(items)), key=lambda k: proj(items[k][2])[1], reverse=True)
        for k in order:
            idx, d, pos, R, wait = items[k]
            if R is not None:
                rm = R
            elif not wait:
                rm = np.eye(3)
            else:
                continue
            default_col = PALETTE[idx % len(PALETTE)]
            if d.get("model", "正方体") == "文件":
                try:
                    mt = int(float(str(d.get("max_tris", "8000")) or "8000"))
                except ValueError:
                    mt = 8000
                mesh = self._pv.mesh_for(str(d.get("file", "")), mt)
                size, half = _obj_size_half(d)
                if mesh is not None:
                    vs, tris, hexc = mesh
                    meta = self._pv.mesh_meta_for(tris, vs, hexc)
                    custom_col = d.get("color", "")
                    ovr_q = QColor(custom_col or default_col)
                    if not ovr_q.isValid():
                        ovr_q = QColor(default_col)
                    M_model = R_ae_Tcam @ (rm * size)
                    t_model = R_ae_Tcam @ (pos - cam_center)
                    c_cam = meta["bounds8"] @ M_model.T + t_model
                    cpx = cx + c_cam[:, 0] * scale
                    cpy = cy - c_cam[:, 2] * scale
                    margin = 8.0
                    mesh_batch.append({
                        "mesh_key": id(tris),
                        "vs": vs,
                        "tris": tris,
                        "meta": meta,
                        "M_model": M_model,
                        "t_model": t_model,
                        "R": rm,
                        "pos": pos,
                        "half": half,
                        "view_ny_row": (R_ae_Tcam @ rm)[1, :],
                        "wire": (d.get("fill", "实心") != "实心"),
                        "use_ovr": bool(custom_col) or (hexc is None),
                        "ovr_rgb": (ovr_q.redF(), ovr_q.greenF(), ovr_q.blueF()),
                        "ovr_q": ovr_q,
                        "ix0": max(0, int(math.floor(float(cpx.min()) - margin))),
                        "iy0": max(0, int(math.floor(float(cpy.min()) - margin))),
                        "ix1": min(w, int(math.ceil(float(cpx.max()) + margin))),
                        "iy1": min(h, int(math.ceil(float(cpy.max()) + margin))),
                        "y2_min": float(c_cam[:, 1].min()),
                        "y2_max": float(c_cam[:, 1].max()),
                    })
                    continue
            flush_mesh_batch()
            draw_object(d, pos, rm, default_col)
        flush_mesh_batch()

        if items and sel >= 0:
            _idx, _d, _pos, _R, _wait = items[sel]
            self._pv.pose_R = _R
            self._pv.pose_pos = _pos
            if _R is not None:
                info = f"对象 {sel + 1} · {_d.get('model', '正方体')} · {_d.get('mode', '')}"
            elif _wait:
                info = f"对象 {sel + 1} · 等待: {_wait}"
            else:
                info = f"对象 {sel + 1} · 右键变量可绑定位姿"
            if following:
                info += f" · 跟随 物体 {fidx + 1}" + (" (含朝向)" if rot_follow else "")
        else:
            self._pv.pose_R = None
            self._pv.pose_pos = None
            info = "空白 3D 坐标网格 · 右上角 ⚙ 姿态 + 添加物体，或右键变量绑定"
        if paused:
            info += " · 已暂停"
        if replay_on and replay_t is not None:
            info += f" · ⏱ 回放 {replay_t:.3f}s (点轨迹可反向定位波形)"
        if self._pv._mesh_pending:
            info += f" · 模型加载中 ({len(self._pv._mesh_pending)})…"

        if self._hover_trail_pt is not None:
            _hi_idx, ht, hx, hy, hcol = self._hover_trail_pt
            p.save()
            glow_h = QColor(hcol)
            glow_h.setAlpha(115)
            p.setPen(Qt.NoPen)
            p.setBrush(glow_h)
            p.drawEllipse(QPointF(hx, hy), 9.0, 9.0)
            p.setBrush(QColor("#C084FC" if cfg.get("theme", "dark") == "dark" else "#7C3AED"))
            p.setPen(QPen(fg, 1.4))
            p.drawEllipse(QPointF(hx, hy), 4.8, 4.8)
            tip_txt = f"⏱ t = {ht:.3f}s"
            tf = mono_font(8, QFont.Bold)
            p.setFont(tf)
            tfm = p.fontMetrics()
            tw = tfm.horizontalAdvance(tip_txt) + 12.0
            bx = max(8.0, min(float(w) - tw - 8.0, hx + 10.0))
            by = max(8.0, hy - 22.0)
            brect = QRectF(bx, by, tw, 18.0)
            cbg = QColor(cfg.get("card_bg", "#1C212E" if cfg.get("theme", "dark") == "dark" else "#EDF0F7"))
            cbg.setAlpha(235)
            p.setBrush(cbg)
            p.setPen(QPen(hcol, 1.0))
            p.drawRoundedRect(brect, 6.0, 6.0)
            p.setPen(fg)
            p.drawText(brect, Qt.AlignCenter, tip_txt)
            p.restore()
        fam = str(cfg.get("font_family") or default_ui_font_family())
        if self._font_info is None or self._font_info[0] != fam:
            self._font_info = (fam, QFont(fam, 9))
        p.setPen(muted)
        p.setFont(self._font_info[1])
        p.drawText(18, h - 18, info)
        p.end()
        self._paint_gen += 1
        sp = QPainter(self)
        sp.drawPixmap(0, 0, self._frame_pix)
        self.pose_cost = time.monotonic() - t0
        self._tick_fps()


class PoseView(QWidget):
    """Edge-to-edge 3D pose viewport with collapsible right frosted drawer."""

    def __init__(
        self,
        get_cfg: Callable[[], dict],
        get_latest_var: Callable[[str], list | None],
        get_symbol_names: Callable[[], list[str]],
        remember_dir: Callable[[str, str], None],
        last_dir: Callable[[str], str],
        log_fn: Callable[[str, str], None],
        on_fps: Callable[[int], None] | None = None,
        on_ensure_watch: Callable[[str], None] | None = None,
        on_watch_meta: Callable[[], None] | None = None,
        get_watch_item: Callable[[str], object | None] | None = None,
        get_replay_state: Callable[[], tuple[bool, float | None]] | None = None,
        on_replay_seek: Callable[[float], None] | None = None,
        state: dict | None = None,
    ) -> None:
        super().__init__()
        self.get_cfg = get_cfg
        self._get_latest_var = get_latest_var
        self._get_symbol_names = get_symbol_names
        self._remember_dir = remember_dir
        self._last_dir = last_dir
        self._log = log_fn
        self._on_ensure_watch = on_ensure_watch
        self._on_watch_meta = on_watch_meta
        self._get_watch_item = get_watch_item
        self._get_replay_state = get_replay_state
        self._on_replay_seek = on_replay_seek
        self._last_bound: tuple[str, ...] = ()

        self.pose_R = None
        self.pose_pos = None
        self.pose_sel = 0
        self._loading = False
        self._paused = False
        self._mesh_cache: dict = {}
        self._mesh_meta: dict[int, dict] = {}
        self._mesh_pending: set[tuple] = set()
        self._mesh_futures: dict[tuple, tuple[str, Path, Future]] = {}
        self._mesh_pool: ProcessPoolExecutor | None = None
        self._mesh_poll_timer = QTimer(self)
        self._mesh_poll_timer.setInterval(30)
        self._mesh_poll_timer.timeout.connect(self._drain_mesh_queue)
        self.obj_trails: dict[int, deque] = {}

        # Full-bleed 3D canvas inside 0-margin layout (drawer floats over right edge for live blur)
        self.canvas = PoseCanvasWidget(self, on_fps=on_fps)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self.canvas)

        cfg = get_cfg()
        self._has_state = isinstance(state, dict)
        if self._has_state:
            saved = state.get("pose_objects")
            if isinstance(saved, list):
                self.pose_objs = [norm_pose_obj(o) for o in saved[:10]]
            else:
                self.pose_objs = []
        else:
            saved = cfg.get("pose_objects")
            if isinstance(saved, list) and saved:
                self.pose_objs = [norm_pose_obj(o) for o in saved[:10]]
            else:
                self.pose_objs = [default_pose_obj()]
        try:
            raw_f = state.get("follow_idx", -1) if self._has_state else cfg.get("pose_follow_idx", -1)
            fidx = int(raw_f)
        except (TypeError, ValueError):
            fidx = -1
        self.follow_idx = fidx if 0 <= fidx < len(self.pose_objs) else -1
        self.follow_rot = bool(
            state.get("follow_rot", False) if self._has_state else cfg.get("pose_follow_rot", False)
        )

        # Collapsible animated right config drawer (shared RightDrawerController with width clamping)
        self._drawer_ctl = RightDrawerController(
            self, self.canvas, get_cfg, closed_label="⚙ 姿态", target_width=408,
        )
        self.drawer = self._drawer_ctl.drawer
        self.toggle_btn = self._drawer_ctl.toggle_btn
        self._build_drawer()

        self._refresh_obj_cb()
        if self.pose_objs:
            self._obj_load(0)
        else:
            self._obj_clear_ui()
        if self._has_state:
            self.load_state(state)
        self._last_bound = tuple(self.watched_names())
        self.apply_theme()

    @property
    def _drawer_open(self) -> bool:
        return self._drawer_ctl.open

    @property
    def _drawer_w(self) -> int:
        return self._drawer_ctl.drawer_w

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)
        self.canvas.update()

    def shift_trails(self, dt: float) -> None:
        if dt <= 0.0:
            return
        for tr in self.obj_trails.values():
            for i in range(len(tr)):
                t_old, p_old = tr[i]
                tr[i] = (t_old + dt, p_old)

    def apply_theme(self) -> None:
        """Apply theme-matched tinted frosted glass gradient to drawer and dock handle."""
        self.canvas.setAttribute(Qt.WA_OpaquePaintEvent, int(self.get_cfg().get("bg_win_opacity", 100)) >= 100)
        self.canvas._frame_pix = None
        self.canvas._frame_key = (0, 0, 1.0)
        self.canvas._paint_gen += 1
        self._drawer_ctl.sync_theme()
        self.canvas.update()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.canvas.setGeometry(self.rect())
        self._drawer_ctl.on_resize()

    def replay_state(self) -> tuple[bool, float | None]:
        if callable(self._get_replay_state):
            return self._get_replay_state()
        return False, None

    def replay_trail_for(self, d: dict, t_end: float, trail_sec: float) -> list[tuple[float, np.ndarray]]:
        if not callable(self._get_watch_item):
            return []
        return trail_points_at(self._get_watch_item, d, t_end, trail_sec)

    def latest_watch_time(self, d: dict) -> float | None:
        if not callable(self._get_watch_item):
            return None
        for key in ("px", "py", "pz", "m4"):
            nm = str(d.get(key, "")).strip()
            if not nm:
                continue
            it = self._get_watch_item(nm)
            if it is not None and it.sample_count > 0:
                return float(it.times_view()[-1])
        return None

    def seek_replay_time(self, t: float) -> None:
        if callable(self._on_replay_seek):
            self._on_replay_seek(float(t))

    def _toggle_drawer(self) -> None:
        self._drawer_ctl.toggle()

    def _build_drawer(self) -> None:
        outer = QVBoxLayout(self.drawer)
        outer.setContentsMargins(12, 12, 12, 12)
        outer.setSpacing(8)

        hdr = QHBoxLayout()
        lbl = QLabel("3D 姿态配置")
        lbl.setObjectName("section")
        hdr.addWidget(lbl)
        hdr.addStretch(1)
        outer.addLayout(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setStyleSheet("background: transparent;")
        inner = QWidget()
        inner.setStyleSheet("background: transparent;")
        form = QFormLayout(inner)
        form.setContentsMargins(2, 4, 6, 4)
        form.setSpacing(8)

        # Object selector row
        obj_row = QHBoxLayout()
        self.obj_cb = QComboBox()
        self.obj_cb.currentIndexChanged.connect(self._on_obj_select)
        add_b = QPushButton("+")
        add_b.setFixedSize(28, 28)
        add_b.setStyleSheet("padding: 0px; border-radius: 13px;")
        add_b.clicked.connect(self._obj_add)
        del_b = QPushButton("-")
        del_b.setFixedSize(28, 28)
        del_b.setStyleSheet("padding: 0px; border-radius: 13px;")
        del_b.clicked.connect(self._obj_del)
        obj_row.addWidget(self.obj_cb, 1)
        obj_row.addWidget(add_b)
        obj_row.addWidget(del_b)
        form.addRow("对象", obj_row)

        # Camera follow target + optional axis orientation lock selector
        follow_row = QHBoxLayout()
        self.follow_cb = QComboBox()
        self.follow_cb.currentIndexChanged.connect(self._on_follow_select)
        self.follow_rot_chk = QCheckBox("跟随朝向")
        self.follow_rot_chk.setToolTip("勾选后相机视角同时跟随所选物体坐标轴旋转")
        self.follow_rot_chk.setChecked(self.follow_rot)
        self.follow_rot_chk.toggled.connect(self._on_follow_rot_toggled)
        follow_row.addWidget(self.follow_cb, 1)
        follow_row.addWidget(self.follow_rot_chk)
        form.addRow("视角跟随", follow_row)

        # Model + fill
        mod_row = QHBoxLayout()
        self.model_cb = QComboBox()
        self.model_cb.addItems(["正方体", "球", "无", "文件"])
        self.model_cb.currentTextChanged.connect(self._on_model_changed)
        self.fill_cb = QComboBox()
        self.fill_cb.addItems(["实心", "边框"])
        self.fill_cb.currentTextChanged.connect(lambda _: self.redraw_now())
        mod_row.addWidget(self.model_cb, 1)
        mod_row.addWidget(self.fill_cb)
        form.addRow("几何", mod_row)

        # Mesh file row
        self.file_widget = QWidget()
        fw_l = QHBoxLayout(self.file_widget)
        fw_l.setContentsMargins(0, 0, 0, 0)
        self.file_path = ""
        self.file_lbl = QLabel("未选")
        self.file_lbl.setObjectName("muted")
        pick_b = QPushButton("浏览…")
        pick_b.clicked.connect(self._pick_mesh_file)
        self.tris_spin = QSpinBox()
        self.tris_spin.setRange(500, 30000)
        self.tris_spin.setSingleStep(1000)
        self.tris_spin.setValue(8000)
        self.tris_spin.valueChanged.connect(lambda _: self.redraw_now())
        fw_l.addWidget(self.file_lbl, 1)
        fw_l.addWidget(pick_b)
        fw_l.addWidget(self.tris_spin)
        form.addRow("网格", self.file_widget)

        # Pose mode
        self.mode_cb = QComboBox()
        self.mode_cb.addItems([MODE_Q1, MODE_Q4, MODE_E1, MODE_E3, MODE_R9, MODE_M4])
        self.mode_cb.currentTextChanged.connect(self._on_mode_changed)
        form.addRow("姿态源", self.mode_cb)

        # Variable bindings (editable combos)
        self.q_cb = self._mk_var_cb()
        self.qw_cb = self._mk_var_cb()
        self.qx_cb = self._mk_var_cb()
        self.qy_cb = self._mk_var_cb()
        self.qz_cb = self._mk_var_cb()
        self.e_cb = self._mk_var_cb()
        self.roll_cb = self._mk_var_cb()
        self.yaw_cb = self._mk_var_cb()
        self.pitch_cb = self._mk_var_cb()
        self.r9_cb = self._mk_var_cb()
        self.m4_cb = self._mk_var_cb()
        self.px_cb = self._mk_var_cb()
        self.py_cb = self._mk_var_cb()
        self.pz_cb = self._mk_var_cb()

        self._form = form
        form.addRow("wxyz", self.q_cb)
        self._q4_w = self._wrap_grid([("W", self.qw_cb), ("X", self.qx_cb), ("Y", self.qy_cb), ("Z", self.qz_cb)])
        form.addRow("WXYZ", self._q4_w)
        form.addRow("RYP", self.e_cb)
        self._e3_w = self._wrap_grid([("R", self.roll_cb), ("Y", self.yaw_cb), ("P", self.pitch_cb)])
        form.addRow("R·Y·P", self._e3_w)
        form.addRow("R 3×3", self.r9_cb)
        form.addRow("HTM 4×4", self.m4_cb)

        pos_w = self._wrap_grid([("X", self.px_cb), ("Y", self.py_cb), ("Z", self.pz_cb)])
        form.addRow("坐标", pos_w)

        # Size + trail
        st_row = QHBoxLayout()
        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(0.02, 100.0)
        self.size_spin.setSingleStep(0.1)
        self.size_spin.setValue(0.5)
        self.size_spin.valueChanged.connect(lambda _: self.redraw_now())
        self.trail_spin = QDoubleSpinBox()
        self.trail_spin.setRange(0.1, 60.0)
        self.trail_spin.setSingleStep(0.5)
        self.trail_spin.setValue(1.0)
        self.trail_spin.setSuffix(" s")
        self.trail_spin.valueChanged.connect(lambda _: self.redraw_now())
        st_row.addWidget(QLabel("尺寸"))
        st_row.addWidget(self.size_spin, 1)
        st_row.addWidget(QLabel("轨迹"))
        st_row.addWidget(self.trail_spin, 1)
        form.addRow("比例", st_row)

        # Colors
        col_row = QHBoxLayout()
        self.obj_col_btn = QPushButton("主体")
        self.obj_col_btn.clicked.connect(self._pick_obj_color)
        self.obj_col_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.obj_col_btn.customContextMenuRequested.connect(self._clear_obj_color)
        self.trail_col_btn = QPushButton("轨迹")
        self.trail_col_btn.clicked.connect(self._pick_trail_color)
        self.trail_col_btn.setContextMenuPolicy(Qt.CustomContextMenu)
        self.trail_col_btn.customContextMenuRequested.connect(self._clear_trail_color)
        col_row.addWidget(self.obj_col_btn, 1)
        col_row.addWidget(self.trail_col_btn, 1)
        form.addRow("着色", col_row)

        # World bounds
        self.xlo = QLineEdit("-1.4")
        self.xhi = QLineEdit("1.4")
        self.ylo = QLineEdit("-0.7")
        self.yhi = QLineEdit("0.7")
        self.zlo = QLineEdit("-0.7")
        self.zhi = QLineEdit("0.7")
        for ed in (self.xlo, self.xhi, self.ylo, self.yhi, self.zlo, self.zhi):
            ed.setFixedWidth(56)
            ed.returnPressed.connect(self.canvas.update)
        form.addRow("X 域", self._pair_row(self.xlo, self.xhi))
        form.addRow("Y 域", self._pair_row(self.ylo, self.yhi))
        form.addRow("Z 域", self._pair_row(self.zlo, self.zhi))

        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)
        self._refresh_obj_cb()

    def _mk_var_cb(self) -> QComboBox:
        cb = QComboBox()
        cb.setEditable(True)
        cb.setInsertPolicy(QComboBox.NoInsert)
        cb.currentTextChanged.connect(lambda _: self.redraw_now())
        return cb

    def _wrap_grid(self, pairs: list[tuple[str, QWidget]]) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        for lbl, widget in pairs:
            r = QHBoxLayout()
            r.setSpacing(6)
            tl = QLabel(lbl)
            tl.setFixedWidth(16)
            tl.setObjectName("muted")
            r.addWidget(tl)
            r.addWidget(widget, 1)
            lay.addLayout(r)
        return w

    def _pair_row(self, a: QWidget, b: QWidget) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lay.addWidget(a)
        lay.addWidget(QLabel("~"))
        lay.addWidget(b)
        lay.addStretch(1)
        return w

    def refresh_symbol_choices(self) -> None:
        names = sorted(set(self._get_symbol_names()))
        for cb in (
            self.q_cb, self.qw_cb, self.qx_cb, self.qy_cb, self.qz_cb,
            self.e_cb, self.roll_cb, self.yaw_cb, self.pitch_cb,
            self.r9_cb, self.m4_cb, self.px_cb, self.py_cb, self.pz_cb,
        ):
            cur = cb.currentText()
            cb.blockSignals(True)
            cb.clear()
            cb.addItems(names)
            cb.setCurrentText(cur)
            cb.blockSignals(False)

    def bind_variable(self, kind: str, var_name: str) -> None:
        """Bind a symbol from right-click context menu onto the selected object (auto-adds 物体 1 when blank)."""
        if not self.pose_objs:
            self._obj_add()
        if kind.startswith("q_"):
            self.mode_cb.setCurrentText(MODE_Q4 if kind != "q_single" else MODE_Q1)
        elif kind.startswith("e_"):
            self.mode_cb.setCurrentText(MODE_E3 if kind != "e_single" else MODE_E1)
        elif kind == "r9":
            self.mode_cb.setCurrentText(MODE_R9)
        elif kind == "m4":
            self.mode_cb.setCurrentText(MODE_M4)

        slot = {
            "pos_x": self.px_cb, "pos_y": self.py_cb, "pos_z": self.pz_cb,
            "q_single": self.q_cb, "q_w": self.qw_cb, "q_x": self.qx_cb,
            "q_y": self.qy_cb, "q_z": self.qz_cb,
            "r9": self.r9_cb, "m4": self.m4_cb,
            "e_single": self.e_cb, "e_roll": self.roll_cb,
            "e_yaw": self.yaw_cb, "e_pitch": self.pitch_cb,
        }[kind]
        slot.setCurrentText(var_name)
        self._log(f"3D 位姿 ← {var_name} ({kind})", "info")
        self.redraw_now()

    def _on_mode_changed(self, mode: str) -> None:
        mapping = {
            MODE_Q1: self.q_cb,
            MODE_Q4: self._q4_w,
            MODE_E1: self.e_cb,
            MODE_E3: self._e3_w,
            MODE_R9: self.r9_cb,
            MODE_M4: self.m4_cb,
        }
        for m, w in mapping.items():
            vis = (m == mode)
            w.setVisible(vis)
            lbl = self._form.labelForField(w)
            if lbl is not None:
                lbl.setVisible(vis)
        self.redraw_now()

    def _sync_file_visibility(self) -> None:
        vis = (self.model_cb.currentText() == "文件")
        self.file_widget.setVisible(vis)
        lbl = self._form.labelForField(self.file_widget)
        if lbl is not None:
            lbl.setVisible(vis)

    def _on_model_changed(self, model: str) -> None:
        if not self._loading and model == "文件" and not self.file_path:
            self._pick_mesh_file()
        self._sync_file_visibility()
        self.redraw_now()

    def _pick_mesh_file(self) -> None:
        path = ask_open_file(
            self, "选择 3MF / STL", self._last_dir("model"),
            "3MF / STL (*.3mf *.stl);;所有文件 (*)",
        )
        if not path:
            return
        self._remember_dir(path, "model")
        self.file_path = path
        self.file_lbl.setText(Path(path).name)
        self.model_cb.setCurrentText("文件")
        self._log(f"模型文件 → {path}", "info")
        self.redraw_now()

    def _refresh_obj_cb(self) -> None:
        self.obj_cb.blockSignals(True)
        self.obj_cb.clear()
        if not self.pose_objs:
            self.obj_cb.addItem("空白 (点 + 添加物体)")
            self.pose_sel = -1
            self.obj_cb.setCurrentIndex(0)
        else:
            self.obj_cb.addItems([f"物体 {i + 1}" for i in range(len(self.pose_objs))])
            self.pose_sel = max(0, min(self.pose_sel, len(self.pose_objs) - 1))
            self.obj_cb.setCurrentIndex(self.pose_sel)
        self.obj_cb.blockSignals(False)
        self._refresh_follow_cb()

    def _refresh_follow_cb(self) -> None:
        self.follow_cb.blockSignals(True)
        self.follow_cb.clear()
        self.follow_cb.addItem("无 (固定中心)", -1)
        for i in range(len(self.pose_objs)):
            self.follow_cb.addItem(f"物体 {i + 1}", i)
        if not (0 <= self.follow_idx < len(self.pose_objs)):
            self.follow_idx = -1
        self.follow_cb.setCurrentIndex(0 if self.follow_idx < 0 else self.follow_idx + 1)
        self.follow_cb.blockSignals(False)
        self.follow_rot_chk.setEnabled(0 <= self.follow_idx < len(self.pose_objs))

    def _on_follow_select(self, combo_idx: int) -> None:
        data = self.follow_cb.itemData(combo_idx)
        fidx = int(data) if data is not None else -1
        self.follow_idx = fidx if 0 <= fidx < len(self.pose_objs) else -1
        self.follow_rot_chk.setEnabled(0 <= self.follow_idx < len(self.pose_objs))
        self.canvas.panx = 0.0
        self.canvas.pany = 0.0
        self.get_cfg()["pose_follow_idx"] = self.follow_idx
        self.canvas.update()

    def _on_follow_rot_toggled(self, checked: bool) -> None:
        self.follow_rot = bool(checked)
        self.get_cfg()["pose_follow_rot"] = self.follow_rot
        self.canvas.update()

    def _on_obj_select(self, idx: int) -> None:
        if idx < 0 or not self.pose_objs:
            return
        self.store_current()
        self.pose_sel = max(0, min(idx, len(self.pose_objs) - 1))
        self._obj_load(self.pose_sel)
        self.redraw_now()

    def _obj_add(self) -> None:
        if len(self.pose_objs) >= 10:
            self._log("最多支持 10 个 3D 物体", "warn")
            return
        self.store_current()
        self.pose_objs.append(default_pose_obj())
        self.obj_trails.clear()
        self.pose_sel = len(self.pose_objs) - 1
        self._refresh_obj_cb()
        self._obj_load(self.pose_sel)
        self.redraw_now()

    def _obj_del(self) -> None:
        if not self.pose_objs:
            return
        if len(self.pose_objs) == 1:
            self.pose_objs.clear()
            self.obj_trails.clear()
            self.pose_sel = -1
            self.follow_idx = -1
        else:
            del_idx = self.pose_sel
            self.pose_objs.pop(del_idx)
            self.obj_trails.clear()
            if self.follow_idx == del_idx:
                self.follow_idx = -1
            elif self.follow_idx > del_idx:
                self.follow_idx -= 1
            self.pose_sel = max(0, min(self.pose_sel, len(self.pose_objs) - 1))
        if not self._has_state:
            self.get_cfg()["pose_follow_idx"] = self.follow_idx
        self._refresh_obj_cb()
        if self.pose_objs:
            self._obj_load(self.pose_sel)
        else:
            self._obj_clear_ui()
        self.redraw_now()

    def _obj_clear_ui(self) -> None:
        d = default_pose_obj()
        self._loading = True
        try:
            self.file_path = ""
            self.file_lbl.setText("未选")
            self.mode_cb.setCurrentText(d["mode"])
            for cb in (
                self.q_cb, self.qw_cb, self.qx_cb, self.qy_cb, self.qz_cb,
                self.e_cb, self.roll_cb, self.yaw_cb, self.pitch_cb,
                self.r9_cb, self.m4_cb, self.px_cb, self.py_cb, self.pz_cb,
            ):
                cb.setCurrentText("")
            self.size_spin.setValue(0.5)
            self.model_cb.setCurrentText("正方体")
            self.fill_cb.setCurrentText("实心")
            self.tris_spin.setValue(8000)
            self.trail_spin.setValue(1.0)
            self._refresh_color_btns()
        finally:
            self._loading = False
        self._on_mode_changed(self.mode_cb.currentText())
        self._sync_file_visibility()

    def _current_dict(self) -> dict:
        cur = self.pose_objs[self.pose_sel] if 0 <= self.pose_sel < len(self.pose_objs) else {}
        return {
            "mode": self.mode_cb.currentText(),
            "q": self.q_cb.currentText(), "qw": self.qw_cb.currentText(),
            "qx": self.qx_cb.currentText(), "qy": self.qy_cb.currentText(),
            "qz": self.qz_cb.currentText(), "e": self.e_cb.currentText(),
            "roll": self.roll_cb.currentText(), "yaw": self.yaw_cb.currentText(),
            "pitch": self.pitch_cb.currentText(), "r9": self.r9_cb.currentText(),
            "m4": self.m4_cb.currentText(), "px": self.px_cb.currentText(),
            "py": self.py_cb.currentText(), "pz": self.pz_cb.currentText(),
            "size": f"{self.size_spin.value():g}",
            "model": self.model_cb.currentText(), "fill": self.fill_cb.currentText(),
            "file": self.file_path, "max_tris": str(self.tris_spin.value()),
            "color": cur.get("color", ""),
            "trail": f"{self.trail_spin.value():g}",
            "trail_color": cur.get("trail_color", ""),
        }

    def store_current(self) -> None:
        if 0 <= self.pose_sel < len(self.pose_objs) and not self._loading:
            self.pose_objs[self.pose_sel] = self._current_dict()

    def _obj_load(self, idx: int) -> None:
        if not (0 <= idx < len(self.pose_objs)):
            return
        o = self.pose_objs[idx]
        self._loading = True
        try:
            self.file_path = o.get("file", "")
            self.file_lbl.setText(Path(self.file_path).name if self.file_path else "未选")
            self.mode_cb.setCurrentText(o.get("mode", MODE_Q1))
            self.q_cb.setCurrentText(o.get("q", ""))
            self.qw_cb.setCurrentText(o.get("qw", ""))
            self.qx_cb.setCurrentText(o.get("qx", ""))
            self.qy_cb.setCurrentText(o.get("qy", ""))
            self.qz_cb.setCurrentText(o.get("qz", ""))
            self.e_cb.setCurrentText(o.get("e", ""))
            self.roll_cb.setCurrentText(o.get("roll", ""))
            self.yaw_cb.setCurrentText(o.get("yaw", ""))
            self.pitch_cb.setCurrentText(o.get("pitch", ""))
            self.r9_cb.setCurrentText(o.get("r9", ""))
            self.m4_cb.setCurrentText(o.get("m4", ""))
            self.px_cb.setCurrentText(o.get("px", ""))
            self.py_cb.setCurrentText(o.get("py", ""))
            self.pz_cb.setCurrentText(o.get("pz", ""))
            self.size_spin.setValue(max(0.02, _fnum(o.get("size", "0.5"), 0.5)))
            self.model_cb.setCurrentText(o.get("model", "正方体"))
            self.fill_cb.setCurrentText(o.get("fill", "实心"))
            self.tris_spin.setValue(max(500, min(30000, int(_fnum(o.get("max_tris", "8000"), 8000)))))
            self.trail_spin.setValue(min(60.0, max(0.1, _fnum(o.get("trail", "1"), 1.0))))
            self._refresh_color_btns()
        finally:
            self._loading = False
        self._on_mode_changed(self.mode_cb.currentText())
        self._sync_file_visibility()

    def _refresh_color_btns(self) -> None:
        o = self.pose_objs[self.pose_sel] if 0 <= self.pose_sel < len(self.pose_objs) else {}
        for btn, key, label in (
            (self.obj_col_btn, "color", "物体颜色"),
            (self.trail_col_btn, "trail_color", "轨迹颜色"),
        ):
            c = o.get(key, "")
            if c:
                btn.setText(f"● {c}")
                btn.setStyleSheet(f"border-left: 4px solid {c};")
            else:
                btn.setText(f"{label} (自动)")
                btn.setStyleSheet("")

    def _pick_obj_color(self) -> None:
        if not (0 <= self.pose_sel < len(self.pose_objs)):
            return
        cur = self.pose_objs[self.pose_sel].get("color") or PALETTE[self.pose_sel % len(PALETTE)]
        col = choose_color_qt(self, cur, f"物体 {self.pose_sel + 1} 颜色")
        if col and 0 <= self.pose_sel < len(self.pose_objs):
            self.pose_objs[self.pose_sel]["color"] = col
            self._refresh_color_btns()
            self.redraw_now()

    def _clear_obj_color(self) -> None:
        if 0 <= self.pose_sel < len(self.pose_objs):
            self.pose_objs[self.pose_sel]["color"] = ""
            self._refresh_color_btns()
            self.redraw_now()

    def _pick_trail_color(self) -> None:
        if not (0 <= self.pose_sel < len(self.pose_objs)):
            return
        cur = self.pose_objs[self.pose_sel].get("trail_color") or PALETTE[self.pose_sel % len(PALETTE)]
        col = choose_color_qt(self, cur, f"物体 {self.pose_sel + 1} 轨迹颜色")
        if col and 0 <= self.pose_sel < len(self.pose_objs):
            self.pose_objs[self.pose_sel]["trail_color"] = col
            self._refresh_color_btns()
            self.redraw_now()

    def _clear_trail_color(self) -> None:
        if 0 <= self.pose_sel < len(self.pose_objs):
            self.pose_objs[self.pose_sel]["trail_color"] = ""
            self._refresh_color_btns()
            self.redraw_now()

    def axis_limits(self) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]]:
        out = []
        for lo_e, hi_e in ((self.xlo, self.xhi), (self.ylo, self.yhi), (self.zlo, self.zhi)):
            lo = _fnum(lo_e.text(), -1.4)
            hi = _fnum(hi_e.text(), 1.4)
            if hi <= lo:
                hi = lo + 0.1
            out.append((lo, hi))
        return out[0], out[1], out[2]

    def zoom_world(self, factor: float) -> None:
        for lo_e, hi_e in ((self.xlo, self.xhi), (self.ylo, self.yhi), (self.zlo, self.zhi)):
            lo = _fnum(lo_e.text(), -1.4)
            hi = _fnum(hi_e.text(), 1.4)
            if hi <= lo:
                hi = lo + 0.1
            c = (lo + hi) / 2.0
            span = (hi - lo) * factor / 2.0
            lo_e.setText(f"{c - span:.4g}")
            hi_e.setText(f"{c + span:.4g}")
        self.canvas.update()

    @staticmethod
    def _mesh_cache_path(path: str, mtime_ns: int, size: int, max_tris: int) -> Path:
        digest = hashlib.sha1(
            f"v2|{os.path.abspath(path)}|{mtime_ns}|{size}|{max_tris}".encode("utf-8")
        ).hexdigest()
        return _config_path().parent / "mesh_cache" / f"{digest}.npz"

    @staticmethod
    def _read_mesh_disk_cache(cpath: Path):
        with np.load(cpath, allow_pickle=False) as data:
            v = data["v"].astype(np.float64)
            t = data["t"].astype(np.int64)
            c = data["c"].astype(np.uint8) if "c" in data else None
        return v, t, c

    @staticmethod
    def _write_mesh_disk_cache(cpath: Path, v: np.ndarray, t: np.ndarray, c: np.ndarray | None) -> None:
        write_mesh_cache(cpath, v, t, c)

    @classmethod
    def _load_and_prepare(cls, path: str, cpath: Path, max_tris: int):
        if cpath.exists():
            try:
                v, t, c = cls._read_mesh_disk_cache(cpath)
                meta = _prepare_mesh_meta(v, t, c)
                return (v, t, c), meta, True
            except Exception:  # noqa: BLE001
                pass
        v, t, c = load_mesh(path, max_tris=max_tris)
        meta = _prepare_mesh_meta(v, t, c)
        try:
            write_mesh_cache(cpath, v, t, c)
        except Exception:  # noqa: BLE001
            pass
        return (v, t, c), meta, False

    def _drain_mesh_queue(self) -> None:
        loaded_any = False
        done_keys = [k for k, (_p, _cp, fut) in self._mesh_futures.items() if fut.done()]
        for key in done_keys:
            path, cpath, fut = self._mesh_futures.pop(key)
            self._mesh_pending.discard(key)
            mesh = None
            err = None
            try:
                _cp_out, err = fut.result()
                if err is None and cpath.exists():
                    v, t, c = self._read_mesh_disk_cache(cpath)
                    meta = _prepare_mesh_meta(v, t, c)
                    mesh = (v, t, c)
                    self._mesh_meta[id(t)] = meta
                    self._log(f"加载模型 {Path(path).name}: {len(v)} 顶 / {len(t)} 面", "info")
                elif err is not None:
                    self._log(f"模型载入失败 {Path(path).name}: {err}", "error")
            except Exception as exc:  # noqa: BLE001
                self._log(f"模型载入失败 {Path(path).name}: {exc}", "error")
            self._mesh_cache[key] = mesh
            loaded_any = True
        if not self._mesh_pending:
            self._mesh_poll_timer.stop()
        if loaded_any:
            self.canvas.update()

    def cleanup(self) -> None:
        self._mesh_poll_timer.stop()
        for _p, _cp, fut in self._mesh_futures.values():
            fut.cancel()
        self._mesh_futures.clear()
        self._mesh_pending.clear()
        if self._mesh_pool is not None:
            procs = list(getattr(self._mesh_pool, "_processes", {}).values())
            self._mesh_pool.shutdown(wait=False, cancel_futures=True)
            for proc in procs:
                try:
                    proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            self._mesh_pool = None
        self.canvas.cleanup()

    def mesh_meta_for(self, tris: np.ndarray, vs: np.ndarray, hexc: np.ndarray | list[str] | None) -> dict:
        mid = id(tris)
        meta = self._mesh_meta.get(mid)
        if meta is None:
            meta = _prepare_mesh_meta(vs, tris, hexc)
            self._mesh_meta[mid] = meta
        return meta

    def mesh_for(self, path: str, max_tris: int = 8000):
        if not path:
            return None
        try:
            st = Path(path).stat()
        except OSError:
            return None
        max_tris = max(500, min(30000, int(max_tris)))
        key = (path, st.st_mtime_ns, st.st_size, max_tris)
        if key in self._mesh_cache:
            return self._mesh_cache[key]

        cpath = self._mesh_cache_path(path, st.st_mtime_ns, st.st_size, max_tris)
        # Disk cache hits (~1-2ms) and small models (<=512KB) load synchronously for instant display;
        # heavy multi-MB 3MF/STL meshes run in spawned worker processes (0 GIL impact on UI/GL).
        if cpath.exists() or st.st_size <= 512_000:
            try:
                mesh, meta, _ = self._load_and_prepare(path, cpath, max_tris)
                self._mesh_meta[id(mesh[1])] = meta
                self._log(f"载入模型 {Path(path).name}: {len(mesh[0])} 顶 / {len(mesh[1])} 面", "info")
            except Exception as exc:  # noqa: BLE001
                self._log(f"模型载入失败 {Path(path).name}: {exc}", "error")
                mesh = None
            self._mesh_cache[key] = mesh
            return mesh

        if key not in self._mesh_pending:
            self._mesh_pending.add(key)
            try:
                if self._mesh_pool is None:
                    self._mesh_pool = ProcessPoolExecutor(
                        max_workers=min(3, max(1, (os.cpu_count() or 2) // 2)),
                        mp_context=mp.get_context("spawn"),
                    )
                fut = self._mesh_pool.submit(build_mesh_cache_file, path, str(cpath), max_tris)
                self._mesh_futures[key] = (path, cpath, fut)
                if not self._mesh_poll_timer.isActive():
                    self._mesh_poll_timer.start()
            except Exception:  # noqa: BLE001
                self._mesh_pending.discard(key)
                try:
                    build_mesh_cache_file(path, str(cpath), max_tris)
                    mesh = self._load_cached_mesh_npz(cpath)
                except Exception as exc:  # noqa: BLE001
                    self._log(f"模型载入失败 {Path(path).name}: {exc}", "error")
                    mesh = None
                self._mesh_cache[key] = mesh
                return mesh
        return None

    def _solve_obj(self, d: dict):
        pos = np.zeros(3)
        for i, key in enumerate(("px", "py", "pz")):
            name = str(d.get(key, "")).strip()
            v = self._get_latest_var(name) if name else None
            if v is not None and len(v) >= 1:
                try:
                    pos[i] = float(v[0])
                except (TypeError, ValueError):
                    pass
        mode = d.get("mode", MODE_Q1)
        R = None
        wait = ""
        if mode == MODE_Q1:
            name = str(d.get("q", "")).strip()
            v = self._get_latest_var(name) if name else None
            if v is not None and len(v) >= 4 and np.linalg.norm(v[:4]) > 1e-6:
                R = quat_to_matrix(v[:4])
            elif name:
                wait = name
        elif mode == MODE_Q4:
            names = [str(d.get(k, "")).strip() for k in ("qw", "qx", "qy", "qz")]
            if any(names):
                vals = [self._get_latest_var(n) if n else [0.0] for n in names]
                if all(v is not None and len(v) >= 1 for v in vals):
                    q = [float(v[0]) for v in vals]
                    if np.linalg.norm(q) > 1e-6:
                        R = quat_to_matrix(q)
                wait = ", ".join(n for n in names if n)
        elif mode == MODE_E1:
            name = str(d.get("e", "")).strip()
            v = self._get_latest_var(name) if name else None
            if v is not None and len(v) >= 3:
                R = euler_ryp_to_matrix(v[:3])
            elif name:
                wait = name
        elif mode == MODE_E3:
            names = [str(d.get(k, "")).strip() for k in ("roll", "yaw", "pitch")]
            if any(names):
                vals = [self._get_latest_var(n) if n else [0.0] for n in names]
                if all(v is not None and len(v) >= 1 for v in vals):
                    R = euler_ryp_to_matrix([float(v[0]) for v in vals])
                wait = ", ".join(n for n in names if n)
        elif mode == MODE_R9:
            name = str(d.get("r9", "")).strip()
            v = self._get_latest_var(name) if name else None
            if v is not None and len(v) >= 9:
                R = np.array([[float(v[0]), float(v[1]), float(v[2])],
                              [float(v[3]), float(v[4]), float(v[5])],
                              [float(v[6]), float(v[7]), float(v[8])]], dtype=float)
            elif name:
                wait = name
        elif mode == MODE_M4:
            name = str(d.get("m4", "")).strip()
            v = self._get_latest_var(name) if name else None
            if v is not None and len(v) >= 16:
                R = np.array([[float(v[0]), float(v[1]), float(v[2])],
                              [float(v[4]), float(v[5]), float(v[6])],
                              [float(v[8]), float(v[9]), float(v[10])]], dtype=float)
                for i, key in enumerate(("px", "py", "pz")):
                    if not str(d.get(key, "")).strip():
                        pos[i] = float(v[3 + 4 * i])
            elif name:
                wait = name
        if R is None and any(str(d.get(k, "")).strip() for k in ("px", "py", "pz")):
            R = np.eye(3)
            wait = ""
        return pos, R, wait

    def solve_all_objects(self) -> list:
        items = []
        for idx, o in enumerate(self.pose_objs[:10]):
            d = self._current_dict() if idx == self.pose_sel else o
            pos, R, wait = self._solve_obj(d)
            items.append((idx, d, pos, R, wait))
        return items

    def watched_names(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for idx, o in enumerate(self.pose_objs[:10]):
            d = self._current_dict() if idx == self.pose_sel else o
            mode = d.get("mode", MODE_Q1)
            keys = ["px", "py", "pz"]
            if mode == MODE_Q1:
                keys.append("q")
            elif mode == MODE_Q4:
                keys.extend(["qw", "qx", "qy", "qz"])
            elif mode == MODE_E1:
                keys.append("e")
            elif mode == MODE_E3:
                keys.extend(["roll", "yaw", "pitch"])
            elif mode == MODE_R9:
                keys.append("r9")
            elif mode == MODE_M4:
                keys.append("m4")
            for k in keys:
                nm = str(d.get(k, "")).strip()
                if nm and nm not in seen:
                    seen.add(nm)
                    out.append(nm)
        return out

    def dump_state(self) -> dict:
        self.store_current()
        return {
            "pose_objects": [norm_pose_obj(o) for o in self.pose_objs[:10]],
            "pose_sel": int(self.pose_sel),
            "follow_idx": int(self.follow_idx),
            "follow_rot": bool(self.follow_rot),
            "limits": [
                self.xlo.text(), self.xhi.text(),
                self.ylo.text(), self.yhi.text(),
                self.zlo.text(), self.zhi.text(),
            ],
            "az": float(self.canvas.az),
            "el": float(self.canvas.el),
            "panx": float(self.canvas.panx),
            "pany": float(self.canvas.pany),
        }

    def load_state(self, st: dict) -> None:
        self._loading = True
        try:
            objs = st.get("pose_objects")
            if isinstance(objs, list):
                self.pose_objs = [norm_pose_obj(o) for o in objs[:10]]
            self.pose_sel = max(0, min(len(self.pose_objs) - 1, int(st.get("pose_sel", 0)))) if self.pose_objs else -1
            self.follow_idx = int(st.get("follow_idx", -1))
            if not (0 <= self.follow_idx < len(self.pose_objs)):
                self.follow_idx = -1
            self.follow_rot = bool(st.get("follow_rot", False))
            self.follow_rot_chk.setChecked(self.follow_rot)
            lims = st.get("limits")
            if isinstance(lims, (list, tuple)) and len(lims) == 6:
                for e, val in zip((self.xlo, self.xhi, self.ylo, self.yhi, self.zlo, self.zhi), lims):
                    e.setText(str(val))
            if "az" in st:
                self.canvas.az = float(st["az"])
            if "el" in st:
                self.canvas.el = float(st["el"])
            if "panx" in st:
                self.canvas.panx = float(st["panx"])
            if "pany" in st:
                self.canvas.pany = float(st["pany"])
            self._refresh_obj_cb()
        finally:
            self._loading = False
        if self.pose_objs:
            self._obj_load(self.pose_sel)
        else:
            self._obj_clear_ui()
        self._last_bound = tuple(self.watched_names())
        self.canvas.update()

    def _sync_watched_bindings(self) -> None:
        if self._loading:
            return
        cur = tuple(self.watched_names())
        if cur == self._last_bound:
            return
        prev = set(self._last_bound)
        if self._on_ensure_watch is not None:
            resolved_names: list[str] = []
            for nm in cur:
                if nm in prev:
                    resolved_names.append(nm)
                elif self._on_ensure_watch(nm) is not False:
                    resolved_names.append(nm)
            self._last_bound = tuple(resolved_names)
        else:
            self._last_bound = cur
        if self._on_watch_meta is not None:
            self._on_watch_meta()

    def redraw_now(self) -> None:
        self.store_current()
        self._sync_watched_bindings()
        self.canvas.update()
