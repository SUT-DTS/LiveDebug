"""Material Design 3 (M3) QSS theme builder, frosted-glass gradients, QPalette & menus."""

from __future__ import annotations

import math
import os
import time
import weakref
from pathlib import Path
from typing import Callable

import numpy as np
from PySide6.QtCore import QEasingCurve, QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer, QVariantAnimation
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QIcon,
    QImage,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QPixmap,
    QRadialGradient,
    QRegion,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

UI_FONT_FALLBACK_CSS = (
    '"Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", "Roboto", sans-serif'
)
MONO_FONT_FALLBACK_CSS = (
    '"JetBrains Mono", "Cascadia Mono", "Consolas", "Ubuntu Mono", "Noto Sans Mono CJK SC", monospace'
)

_MONO_FAMILY_CACHE: str | None = None


def preferred_mono_family() -> str:
    """Resolve an available monospace font family across Windows and Linux."""
    global _MONO_FAMILY_CACHE
    if _MONO_FAMILY_CACHE is not None:
        return _MONO_FAMILY_CACHE
    cands = (
        ("JetBrains Mono", "Cascadia Mono", "Consolas", "Courier New")
        if os.name == "nt"
        else ("JetBrains Mono", "Ubuntu Mono", "Noto Sans Mono CJK SC", "DejaVu Sans Mono")
    )
    try:
        fams = set(QFontDatabase.families())
        for c in cands:
            if c in fams:
                _MONO_FAMILY_CACHE = c
                return c
    except Exception:  # noqa: BLE001
        pass
    _MONO_FAMILY_CACHE = cands[0]
    return _MONO_FAMILY_CACHE


def mono_font(point_size: int, weight: int = QFont.Normal) -> QFont:
    """Create a monospace QFont with crisp Windows/Linux fallback hints."""
    f = QFont(preferred_mono_family(), point_size, weight)
    f.setStyleHint(QFont.Monospace)
    return f


def show_message_box(parent: QWidget | None, kind: str, title: str, text: str) -> int:
    """Show a non-clipping QMessageBox with word-wrap and minimum width."""
    icon_map = {
        "critical": QMessageBox.Critical,
        "warning": QMessageBox.Warning,
        "information": QMessageBox.Information,
        "question": QMessageBox.Question,
    }
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setIcon(icon_map.get(kind, QMessageBox.Information))
    box.setTextFormat(Qt.PlainText)
    box.setText(text)
    box.setMinimumWidth(460)
    lbl = box.findChild(QLabel, "qt_msgbox_label")
    if lbl is not None:
        lbl.setWordWrap(True)
        lbl.setMinimumWidth(420)
        lbl.setMaximumWidth(560)
        lbl.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.MinimumExpanding)
    box.setStyleSheet(
        box.styleSheet()
        + "\nQLabel#qt_msgbox_label { min-width: 420px; max-width: 560px; }"
    )
    box.adjustSize()
    return box.exec()

# Material Design 3 harmonic 80/40 swatches
PRESET_COLORS = [
    "#FFFFFF", "#E2E2E9", "#8E9099", "#44474F", "#1D2026", "#111318",
    "#F2B8B5", "#E46962", "#FFB787", "#FDD663", "#81C995", "#34A853",
    "#7BDFF2", "#A8C7FA", "#4D7CFE", "#2B5BB5", "#D0BCFF", "#F48FB1",
    "#FF897D", "#F9AB00", "#A8DAB5", "#4FD8EB", "#8AB4F8", "#9AA0A6",
]

_ASSETS = Path(__file__).resolve().parent.parent / "assets"
_FROSTED_GRAB_DEPTH = 0
_BACKDROP_PIX_CACHE: dict[tuple, QPixmap] = {}
_DESKTOP_PIX_CACHE: dict[tuple, QPixmap] = {}
_BG_IMG_CACHE: dict[tuple, tuple[np.ndarray, np.ndarray]] = {}
_STATIC_GLASS_PIX_CACHE: dict[tuple, QPixmap] = {}


def _lru_get(cache: dict, key: tuple):
    val = cache.get(key)
    if val is not None:
        cache[key] = cache.pop(key)
    return val


def _lru_put(cache: dict, key: tuple, val, limit: int) -> None:
    if key in cache:
        cache.pop(key)
    elif len(cache) >= limit:
        cache.pop(next(iter(cache)))
    cache[key] = val


_FROST_THROTTLE: dict[int, tuple[tuple, int, float]] = {}
_FROST_EPOCH: int = 1


def _throttled_anim_bucket(key_id: int, anim_state: tuple) -> tuple[int, int]:
    """Bump a dynamic backdrop generation at most ~12 Hz when animating, instant on wake, 0 when still."""
    now = time.monotonic()
    prev = _FROST_THROTTLE.get(key_id)
    if prev is None:
        _FROST_THROTTLE[key_id] = (anim_state, 1, now)
        return _FROST_EPOCH, 1
    last_state, bucket, last_ts = prev
    if anim_state == last_state:
        return _FROST_EPOCH, bucket
    if (now - last_ts) >= (1.0 / 12.0):
        bucket += 1
        _FROST_THROTTLE[key_id] = (anim_state, bucket, now)
    return _FROST_EPOCH, bucket


def invalidate_backdrop_caches() -> None:
    """Clear cached rendered desktop, canvas, image, and frosted-glass pixmaps."""
    global _FROST_EPOCH
    _FROST_EPOCH += 1
    _BACKDROP_PIX_CACHE.clear()
    _DESKTOP_PIX_CACHE.clear()
    _BG_IMG_CACHE.clear()
    _STATIC_GLASS_PIX_CACHE.clear()
    _FROST_THROTTLE.clear()


def clear_frosted_cache(widget: QWidget | None) -> None:
    """Clear widget-local cached frosted pixmaps and collapse snapshots on theme changes."""
    if widget is None:
        return
    for attr in ("_frosted_panel_cache", "_frosted_cache_data", "_collapse_glass_pix"):
        if hasattr(widget, attr):
            setattr(widget, attr, None)


def repolish_widget_tree(root: QWidget | None) -> None:
    """Re-polish ``root`` and descendants so application stylesheet changes take effect everywhere."""
    if root is None:
        return
    widgets = [root, *root.findChildren(QWidget)]
    for w in widgets:
        st = w.style()
        if st is not None:
            st.unpolish(w)
            st.polish(w)
        QWidget.update(w)


def is_frosted_grab() -> bool:
    """Return True while paint_frosted_glass is capturing a backdrop snapshot."""
    return _FROSTED_GRAB_DEPTH > 0


def is_widget_geom_animating(widget: QWidget | None, for_backdrop: bool = False) -> bool:
    """Return True while ``widget`` or an enclosing subwindow/stage runs geometry animation."""
    cur = widget
    for _ in range(6):
        if cur is None:
            return False
        if getattr(cur, "_geom_anim_active", False) or getattr(cur, "_bulk_anim_active", False):
            return True
        if for_backdrop and getattr(cur, "_resize_gstart", None) is not None:
            return True
        cur = cur.parentWidget()
    return False


def paint_cached_canvas_frame(widget: QWidget, pw: int, ph: int, dpr: float) -> bool:
    """Fast-blit cached ``_frame_pix`` during frosted capture or active geometry animation."""
    fpix = getattr(widget, "_frame_pix", None)
    if fpix is None or fpix.isNull():
        return False
    f_key = (pw, ph, round(dpr, 2))
    stored_key = getattr(widget, "_frame_key", ())
    if is_frosted_grab() and isinstance(stored_key, tuple) and stored_key[:3] == f_key:
        sp = QPainter(widget)
        sp.drawPixmap(0, 0, fpix)
        return True
    if is_widget_geom_animating(widget):
        sp = QPainter(widget)
        sp.setRenderHint(QPainter.SmoothPixmapTransform, True)
        sp.drawPixmap(widget.rect(), fpix)
        return True
    return False


def _backdrop_state_sig(backdrop: QWidget | None) -> tuple:
    """Return a layout-exact + ~12 Hz motion-throttled signature (zero churn when idle)."""
    if backdrop is None:
        return (0,)
    sig_fn = getattr(backdrop, "backdrop_sig", None)
    if callable(sig_fn):
        raw_sig = sig_fn(0)
        if isinstance(raw_sig, tuple) and len(raw_sig) == 2 and raw_sig[0] == "__split__":
            layout_sig, anim_sig = raw_sig[1]
            return (layout_sig, _throttled_anim_bucket(id(backdrop), anim_sig))
        return (raw_sig, _throttled_anim_bucket(id(backdrop), (raw_sig,)))
    gen = getattr(backdrop, "_paint_gen", None)
    if isinstance(gen, int):
        return (1 if gen > 0 else 0, _throttled_anim_bucket(id(backdrop), (gen,)))
    cur_fn = getattr(backdrop, "currentWidget", None)
    if callable(cur_fn):
        cur = cur_fn()
        if cur is not None:
            c = getattr(cur, "canvas", None)
            cgen = getattr(c, "_paint_gen", 0) if c is not None else 0
            drw = getattr(cur, "drawer", None)
            dx = (drw.x(), drw.width()) if (drw is not None and drw.isVisible()) else (-1, 0)
            return (id(cur), dx, _throttled_anim_bucket(id(backdrop), (id(cur), cgen)))
    stage = getattr(backdrop, "stage", None)
    if isinstance(stage, QWidget) and stage is not backdrop:
        return (_FROST_EPOCH, _backdrop_state_sig(stage))
    return (_FROST_EPOCH,)


def _fast_copy_canvas_backdrop(backdrop: QWidget, src: QRect, cfg: dict | None = None) -> QPixmap | None:
    """Copy backdrop crop directly from rendered canvas _frame_pix, stage windows, or main window."""
    stage = getattr(backdrop, "stage", None)
    if stage is not None and isinstance(stage, QWidget):
        fdpr = float(backdrop.devicePixelRatioF()) or 1.0
        out = QPixmap(max(1, int(round(src.width() * fdpr))), max(1, int(round(src.height() * fdpr))))
        out.setDevicePixelRatio(fdpr)
        is_d = (cfg.get("theme", "dark") == "dark") if cfg else True
        win_bg = QColor(cfg.get("win_bg", "#10131A" if is_d else "#DDE2EE")) if cfg else QColor("#10131A")
        head_bg = QColor(cfg.get("head_bg", "#191E2B" if is_d else "#D5DBE8")) if cfg else win_bg
        status_bg = QColor(cfg.get("status_bg", "#161B26" if is_d else "#D0D7E6")) if cfg else win_bg
        out.fill(win_bg)
        op = QPainter(out)
        stage_geo = stage.geometry()
        if src.top() < stage_geo.top():
            op.fillRect(QRect(0, 0, src.width(), min(src.height(), stage_geo.top() - src.top())), head_bg)
        if src.bottom() > stage_geo.bottom():
            bot_y = max(0, stage_geo.bottom() + 1 - src.top())
            op.fillRect(QRect(0, bot_y, src.width(), src.height() - bot_y), status_bg)
        stage_inter = src.intersected(stage_geo)
        if stage_inter.width() >= 2 and stage_inter.height() >= 2:
            stage_src = stage_inter.translated(-stage_geo.topLeft())
            st_pix = _fast_copy_canvas_backdrop(stage, stage_src, cfg=cfg)
            if (
                st_pix is None
                and stage.isVisible()
                and not getattr(stage, "_in_frosted_grab", False)
                and not stage.paintingActive()
                and not backdrop.paintingActive()
                and backdrop.window() is not stage.window()
            ):
                global _FROSTED_GRAB_DEPTH
                setattr(stage, "_in_frosted_grab", True)
                setattr(backdrop, "_in_frosted_grab", True)
                _FROSTED_GRAB_DEPTH += 1
                try:
                    st_pix = stage.grab(stage_src)
                finally:
                    _FROSTED_GRAB_DEPTH = max(0, _FROSTED_GRAB_DEPTH - 1)
                    setattr(stage, "_in_frosted_grab", False)
                    setattr(backdrop, "_in_frosted_grab", False)
            if st_pix is not None and not st_pix.isNull():
                op.drawPixmap(stage_inter.topLeft() - src.topLeft(), st_pix)
        op.end()
        return out

    canvas = backdrop if hasattr(backdrop, "_frame_pix") else None
    mapped_src = src
    top_fill = None
    if canvas is None:
        dpix_fn = getattr(backdrop, "desktop_backdrop_pixmap", None)
        cur_fn = getattr(backdrop, "currentWidget", None)
        cur = cur_fn() if callable(cur_fn) else None
        if cur is None and callable(dpix_fn):
            dpix = dpix_fn()
            if dpix is not None and not dpix.isNull():
                inter = src.intersected(backdrop.rect())
                if inter.width() >= 2 and inter.height() >= 2:
                    fdpr = float(dpix.devicePixelRatio()) or 1.0
                    psrc = QRect(
                        max(0, int(round(inter.x() * fdpr))),
                        max(0, int(round(inter.y() * fdpr))),
                        max(1, int(round(inter.width() * fdpr))),
                        max(1, int(round(inter.height() * fdpr))),
                    ).intersected(dpix.rect())
                    if psrc.width() >= 2 and psrc.height() >= 2:
                        out = dpix.copy(psrc)
                        out.setDevicePixelRatio(fdpr)
                        return out
        if not callable(cur_fn) or cur is None:
            wins = getattr(backdrop, "windows", None)
            dpix = dpix_fn() if callable(dpix_fn) else None
            if isinstance(wins, list) and wins:
                vis_fn = getattr(backdrop, "visible_windows", None)
                vis_wins = vis_fn() if callable(vis_fn) else wins
                inter = src.intersected(backdrop.rect())
                if inter.width() >= 2 and inter.height() >= 2:
                    fdpr = float(dpix.devicePixelRatio()) if (dpix is not None and not dpix.isNull()) else float(backdrop.devicePixelRatioF())
                    out = QPixmap(max(1, int(round(src.width() * fdpr))), max(1, int(round(src.height() * fdpr))))
                    out.setDevicePixelRatio(fdpr)
                    is_d = (cfg.get("theme", "dark") == "dark") if cfg else True
                    base_bg = QColor(cfg.get("win_bg", "#10131A" if is_d else "#DDE2EE")) if cfg else QColor("#10131A")
                    plot_fallback = QColor(cfg.get("plot_bg", "#131722" if is_d else "#C5CCD9")) if cfg else base_bg
                    out.fill(base_bg)
                    op = QPainter(out)
                    if dpix is not None and not dpix.isNull():
                        ddpr = float(dpix.devicePixelRatio()) or 1.0
                        dsrc = QRect(
                            max(0, int(round(inter.x() * ddpr))),
                            max(0, int(round(inter.y() * ddpr))),
                            max(1, int(round(inter.width() * ddpr))),
                            max(1, int(round(inter.height() * ddpr))),
                        ).intersected(dpix.rect())
                        if dsrc.width() >= 1 and dsrc.height() >= 1:
                            op.drawPixmap(QPoint(inter.x() - src.x(), inter.y() - src.y()), dpix, dsrc)
                    head_col = QColor(cfg.get("head_bg", "#191E2B" if is_d else "#D5DBE8")) if cfg else base_bg
                    side_col = QColor(cfg.get("side_bg", "#191E2B" if is_d else "#D5DBE8")) if cfg else plot_fallback
                    win_op = max(40, min(100, int(cfg.get("bg_win_opacity", 100)))) if cfg else 100
                    if win_op < 100:
                        av = max(40, int(round(win_op * 2.55)))
                        head_col.setAlpha(av)
                        side_col.setAlpha(av)
                    for sub in vis_wins:
                        if getattr(sub, "minimized", False) or not sub.isVisible():
                            continue
                        sub_geo = sub.geometry()
                        sub_inter = src.intersected(sub_geo)
                        if sub_inter.width() < 2 or sub_inter.height() < 2:
                            continue
                        title_h = sub.title_bar.height() if hasattr(sub, "title_bar") else 32
                        op.fillRect(
                            QRect(sub_inter.x() - src.x(), sub_inter.y() - src.y(), sub_inter.width(), sub_inter.height()),
                            side_col,
                        )
                        tb_rect = QRect(sub_geo.x(), sub_geo.y(), sub_geo.width(), title_h + 4).intersected(sub_inter)
                        if tb_rect.width() >= 1 and tb_rect.height() >= 1:
                            op.fillRect(
                                QRect(tb_rect.x() - src.x(), tb_rect.y() - src.y(), tb_rect.width(), tb_rect.height()),
                                head_col,
                            )
                        sc = getattr(sub.content, "canvas", None)
                        spix = getattr(sc, "_frame_pix", None) if sc is not None else None
                        if sc is None:
                            continue
                        c_tl = sc.mapTo(backdrop, QPoint(0, 0))
                        c_inter = sub_inter.intersected(QRect(c_tl, sc.size()))
                        if c_inter.width() >= 2 and c_inter.height() >= 2:
                            if spix is None:
                                op.fillRect(
                                    QRect(c_inter.x() - src.x(), c_inter.y() - src.y(), c_inter.width(), c_inter.height()),
                                    plot_fallback,
                                )
                            else:
                                cdpr = float(spix.devicePixelRatio()) or 1.0
                                clocal = c_inter.translated(-c_tl)
                                psrc = QRect(
                                    max(0, int(round(clocal.x() * cdpr))),
                                    max(0, int(round(clocal.y() * cdpr))),
                                    max(1, int(round(clocal.width() * cdpr))),
                                    max(1, int(round(clocal.height() * cdpr))),
                                ).intersected(spix.rect())
                                if psrc.width() >= 1 and psrc.height() >= 1:
                                    op.drawPixmap(QPoint(c_inter.x() - src.x(), c_inter.y() - src.y()), spix, psrc)
                        drw = getattr(sub.content, "drawer", None)
                        if drw is not None and drw.isVisible():
                            dr_tl = sub.content.mapTo(backdrop, drw.pos())
                            dr_inter = sub_inter.intersected(QRect(dr_tl, drw.size()))
                            if dr_inter.width() >= 1 and dr_inter.height() >= 1:
                                op.fillRect(
                                    QRect(dr_inter.x() - src.x(), dr_inter.y() - src.y(), dr_inter.width(), dr_inter.height()),
                                    side_col,
                                )
                    op.end()
                    return out
            return None
        c = getattr(cur, "canvas", None)
        if c is None or getattr(c, "_frame_pix", None) is None:
            fdpr = float(backdrop.devicePixelRatioF()) or 1.0
            out = QPixmap(max(1, int(round(src.width() * fdpr))), max(1, int(round(src.height() * fdpr))))
            out.setDevicePixelRatio(fdpr)
            is_d = (cfg.get("theme", "dark") == "dark") if cfg else True
            out.fill(QColor(cfg.get("side_bg", "#191E2B" if is_d else "#D5DBE8")) if cfg else QColor("#191E2B"))
            return out
        drw = getattr(cur, "drawer", None)
        if drw is not None and drw.isVisible() and src.intersects(drw.geometry()):
            fdpr = float(backdrop.devicePixelRatioF()) or 1.0
            out = QPixmap(max(1, int(round(src.width() * fdpr))), max(1, int(round(src.height() * fdpr))))
            out.setDevicePixelRatio(fdpr)
            is_d = (cfg.get("theme", "dark") == "dark") if cfg else True
            out.fill(QColor(cfg.get("side_bg", "#191E2B" if is_d else "#D5DBE8")) if cfg else QColor("#191E2B"))
            return out
        mapped_src = src.translated(-c.pos())
        canvas = c
        if cfg is not None:
            is_dark = cfg.get("theme", "dark") == "dark"
            top_fill = QColor(cfg.get("head_bg", "#191E2B" if is_dark else "#D5DBE8"))

    fpix = getattr(canvas, "_frame_pix", None)
    if fpix is None:
        return None
    inter = mapped_src.intersected(canvas.rect())
    if inter.width() < 2 or inter.height() < 2:
        return None

    fdpr = float(fpix.devicePixelRatio()) or 1.0
    psrc = QRect(
        max(0, int(round(inter.x() * fdpr))),
        max(0, int(round(inter.y() * fdpr))),
        max(1, int(round(inter.width() * fdpr))),
        max(1, int(round(inter.height() * fdpr))),
    ).intersected(fpix.rect())
    if psrc.width() < 2 or psrc.height() < 2:
        return None

    if mapped_src == inter:
        out = fpix.copy(psrc)
        out.setDevicePixelRatio(fdpr)
        return out

    # HUD overlaps top bar above canvas (e.g., WaveView 44px toolbar); composite cleanly without grab()
    out = QPixmap(max(1, int(round(mapped_src.width() * fdpr))), max(1, int(round(mapped_src.height() * fdpr))))
    out.setDevicePixelRatio(fdpr)
    out.fill(top_fill or QColor("#191E2B"))
    op = QPainter(out)
    dst_pt = QPoint(inter.x() - mapped_src.x(), inter.y() - mapped_src.y())
    op.drawPixmap(dst_pt, fpix, psrc)
    op.end()
    return out


def hex_to_rgba(hex_col: str, alpha: int = 232) -> str:
    """Convert #RRGGBB into CSS rgba(r, g, b, a)."""
    c = QColor(hex_col)
    if not c.isValid():
        c = QColor("#191E2B")
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha})"


def _blend_hex(c1: str, c2: str, t: float) -> QColor:
    a, b = QColor(c1), QColor(c2)
    if not a.isValid():
        a = QColor("#264170")
    if not b.isValid():
        b = QColor("#2A2E39")
    return QColor(
        int(a.red() * (1 - t) + b.red() * t),
        int(a.green() * (1 - t) + b.green() * t),
        int(a.blue() * (1 - t) + b.blue() * t),
    )


def _rgba_str(c: QColor, alpha: int) -> str:
    return f"rgba({c.red()}, {c.green()}, {c.blue()}, {alpha})"


def frosted_gradient_css(cfg: dict, radius: int = 16, alpha: int = 165) -> str:
    """Theme-tinted translucent gradient -> sheer frosted transparency CSS fill (no gray stop)."""
    is_dark = cfg.get("theme", "dark") == "dark"
    tint_src = cfg.get("primary_container") or cfg.get("accent") or "#264170"
    base_src = cfg.get("side_bg") or ("#191E2B" if is_dark else "#D6DCE9")

    c0 = _blend_hex(tint_src, base_src, 0.25 if is_dark else 0.20)
    c1 = _blend_hex(tint_src, base_src, 0.62 if is_dark else 0.55)
    c2 = QColor(base_src)
    if not c2.isValid():
        c2 = QColor("#191E2B" if is_dark else "#D6DCE9")

    a0 = max(60, min(255, alpha))
    a1 = max(35, int(a0 * 0.56))
    a2 = max(24, int(a0 * 0.24))

    hi_border = "rgba(255, 255, 255, 52)" if is_dark else "rgba(255, 255, 255, 108)"
    return (
        f"background: qlineargradient(x1:0, y1:0, x2:1, y2:1, "
        f"stop:0 {_rgba_str(c0, a0)}, "
        f"stop:0.52 {_rgba_str(c1, a1)}, "
        f"stop:1 {_rgba_str(c2, a2)}); "
        f"border: 1px solid {hi_border}; "
        f"border-radius: {radius}px;"
    )


def hud_surface_style(_cfg: dict) -> str:
    """Keep HUD shell transparent so paintEvent renders live blurred frosted glass."""
    return "QFrame#hudCard { background: transparent; border: none; }"


def drawer_surface_style(_cfg: dict) -> str:
    """Keep 3D drawer shell transparent so paintEvent renders live blurred frosted glass."""
    return "QFrame#poseDrawer { background: transparent; border: none; }"


def _frosted_blur_image(pix: QPixmap, passes: int = 2, div: int = 6) -> QImage:
    """Fast downsampled separable blur approximating Gaussian frosted glass."""
    w, h = pix.width(), pix.height()
    bw = max(10, w // div)
    bh = max(10, h // div)
    small = (
        pix.scaled(bw, bh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        .toImage()
        .convertToFormat(QImage.Format_RGBA8888)
    )
    bpl = small.bytesPerLine()
    raw = np.frombuffer(small.constBits(), dtype=np.uint8, count=bh * bpl)
    arr = raw.reshape(bh, bpl)[:, : bw * 4].reshape(bh, bw, 4).astype(np.float32)

    px = np.empty((bh, bw + 4, 4), dtype=np.float32)
    py = np.empty((bh + 4, bw, 4), dtype=np.float32)
    for _ in range(max(1, passes)):
        px[:, 2:-2] = arr
        px[:, :2] = arr[:, :1]
        px[:, -2:] = arr[:, -1:]
        arr = (px[:, :-4] + px[:, 1:-3] + px[:, 2:-2] + px[:, 3:-1] + px[:, 4:]) * 0.2

        py[2:-2, :] = arr
        py[:2, :] = arr[:1, :]
        py[-2:, :] = arr[-1:, :]
        arr = (py[:-4, :] + py[1:-3, :] + py[2:-2, :] + py[3:-1, :] + py[4:, :]) * 0.2

    out = np.ascontiguousarray(np.clip(arr, 0.0, 255.0).astype(np.uint8))
    return QImage(out.data, bw, bh, bw * 4, QImage.Format_RGBA8888).copy()


def _glass_clip_path(w: float, h: float, radius: float, round_right: bool) -> QPainterPath:
    path = QPainterPath()
    if round_right:
        path.addRoundedRect(QRectF(0.5, 0.5, max(1.0, w - 1.0), max(1.0, h - 1.0)), radius, radius)
        return path
    r = min(radius, max(2.0, min(w, h) * 0.45))
    x0, y0, x1, y1 = 0.5, 0.5, max(1.5, w - 0.5), max(1.5, h - 0.5)
    path.moveTo(x1, y0)
    path.lineTo(x0 + r, y0)
    path.quadTo(x0, y0, x0, y0 + r)
    path.lineTo(x0, y1 - r)
    path.quadTo(x0, y1, x0 + r, y1)
    path.lineTo(x1, y1)
    path.closeSubpath()
    return path


def paint_frosted_glass(
    widget: QWidget,
    painter: QPainter,
    backdrop: QWidget | None,
    cfg: dict,
    radius: float = 16.0,
    round_right: bool = True,
    popup: bool = False,
    use_cache: bool = False,
) -> None:
    """Render live blurred backdrop + theme-tinted gradient fading into blurry transparency."""
    w, h = float(widget.width()), float(widget.height())
    if w < 4.0 or h < 4.0 or getattr(widget, "_in_frosted_grab", False):
        return

    is_dark = cfg.get("theme", "dark") == "dark"
    can_grab = (
        backdrop is not None
        and backdrop.isVisible()
        and not getattr(backdrop, "_in_frosted_grab", False)
    )
    side_src = cfg.get("side_bg") or ("#191E2B" if is_dark else "#D6DCE9")
    tint_src = cfg.get("primary_container") or cfg.get("accent") or ("#264170" if is_dark else "#BACDF7")
    base_src = side_src
    theme_sig = (
        _FROST_EPOCH,
        is_dark,
        str(cfg.get("theme_id", "")),
        str(cfg.get("win_bg", "")),
        str(cfg.get("accent", "")),
        side_src,
        tint_src,
    )

    # Fast path: when there is no live backdrop capture (e.g. floating HUD over stage), cache static frosted glass pixmap
    if not can_grab:
        w_i, h_i = max(1, int(round(w))), max(1, int(round(h)))
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
        g_key = (w_i, h_i, round(dpr, 2), theme_sig, round(radius, 1), bool(round_right), bool(popup))
        g_cached = _lru_get(_STATIC_GLASS_PIX_CACHE, g_key)
        if g_cached is not None:
            painter.drawPixmap(QPoint(0, 0), g_cached)
            return

    clip = _glass_clip_path(w, h, radius, round_right)

    # Render helper so both live-backdrop and static-cached paths share identical appearance
    def _paint_glass_layers(target_p: QPainter, draw_backdrop: bool) -> None:
        target_p.save()
        target_p.setRenderHint(QPainter.Antialiasing, True)
        target_p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        target_p.setClipPath(clip)

        fallback_col = QColor(side_src)
        if not fallback_col.isValid():
            fallback_col = QColor("#191E2B" if is_dark else "#D5DBE8")
        if popup:
            fallback_col.setAlpha(212 if is_dark else 224)
        elif draw_backdrop:
            fallback_col.setAlpha(118 if is_dark else 138)
        else:
            fallback_col.setAlpha(162 if is_dark else 178)
        target_p.fillRect(QRectF(0.0, 0.0, w, h), fallback_col)

        if draw_backdrop and backdrop is not None:
            tl = backdrop.mapFromGlobal(widget.mapToGlobal(QPoint(0, 0)))
            src = QRect(tl, widget.size()).intersected(backdrop.rect())
            if src.width() > 6 and src.height() > 6:
                global _FROSTED_GRAB_DEPTH
                b_sig = _backdrop_state_sig(backdrop)
                cached = getattr(widget, "_frosted_cache_data", None) if use_cache else None
                cache_key = (
                    id(backdrop), tl.x(), tl.y(), src.x(), src.y(),
                    src.width(), src.height(), theme_sig, b_sig,
                )
                if cached is not None and cached[0] == cache_key:
                    blurred = cached[1]
                else:
                    pix = _fast_copy_canvas_backdrop(backdrop, src, cfg=cfg)
                    if (
                        pix is None
                        and widget.window() is not backdrop.window()
                        and not backdrop.paintingActive()
                        and not is_frosted_grab()
                    ):
                        setattr(backdrop, "_in_frosted_grab", True)
                        setattr(widget, "_in_frosted_grab", True)
                        _FROSTED_GRAB_DEPTH += 1
                        try:
                            pix = backdrop.grab(src)
                        finally:
                            _FROSTED_GRAB_DEPTH = max(0, _FROSTED_GRAB_DEPTH - 1)
                            setattr(widget, "_in_frosted_grab", False)
                            setattr(backdrop, "_in_frosted_grab", False)
                    if pix is not None and not pix.isNull():
                        blurred = _frosted_blur_image(
                            pix,
                            passes=4 if popup else 2,
                            div=9 if popup else 6,
                        )
                        if use_cache:
                            setattr(widget, "_frosted_cache_data", (cache_key, blurred))
                    else:
                        blurred = None
                if blurred is not None:
                    dst = QRectF(
                        float(src.x() - tl.x()),
                        float(src.y() - tl.y()),
                        float(src.width()),
                        float(src.height()),
                    )
                    target_p.drawImage(dst, blurred)

        c0 = _blend_hex(tint_src, base_src, 0.22 if is_dark else 0.16)
        c1 = _blend_hex(tint_src, base_src, 0.58 if is_dark else 0.50)
        c2 = QColor(base_src)
        if not c2.isValid():
            c2 = QColor("#191E2B" if is_dark else "#D6DCE9")

        if popup:
            c0.setAlpha(204 if is_dark else 216)
            c1.setAlpha(188 if is_dark else 202)
            c2.setAlpha(172 if is_dark else 186)
        else:
            c0.setAlpha(132 if is_dark else 148)
            c1.setAlpha(68 if is_dark else 84)
            c2.setAlpha(20 if is_dark else 30)

        grad = QLinearGradient(0.0, 0.0, w, h)
        grad.setColorAt(0.0, c0)
        grad.setColorAt(0.48, c1)
        grad.setColorAt(1.0, c2)
        target_p.fillRect(QRectF(0.0, 0.0, w, h), grad)
        target_p.restore()

        target_p.save()
        target_p.setRenderHint(QPainter.Antialiasing, True)
        b0 = QColor(255, 255, 255, (78 if popup else 62) if is_dark else (128 if popup else 108))
        b1 = QColor(255, 255, 255, (32 if popup else 20) if is_dark else (72 if popup else 55))
        bgrad = QLinearGradient(0.0, 0.0, w, h)
        bgrad.setColorAt(0.0, b0)
        bgrad.setColorAt(1.0, b1)
        target_p.setBrush(Qt.NoBrush)
        target_p.setPen(QPen(bgrad, 1.0))
        target_p.drawPath(clip)
        target_p.restore()

    if not can_grab:
        w_i, h_i = max(1, int(round(w))), max(1, int(round(h)))
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
        gpix = QPixmap(max(1, int(round(w_i * dpr))), max(1, int(round(h_i * dpr))))
        gpix.setDevicePixelRatio(dpr)
        gpix.fill(Qt.transparent)
        gp = QPainter(gpix)
        _paint_glass_layers(gp, draw_backdrop=False)
        gp.end()
        _lru_put(_STATIC_GLASS_PIX_CACHE, g_key, gpix, 48)
        painter.drawPixmap(QPoint(0, 0), gpix)
        return

    if can_grab and use_cache:
        w_i, h_i = max(1, int(round(w))), max(1, int(round(h)))
        dev = painter.device()
        dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
        tl_chk = backdrop.mapFromGlobal(widget.mapToGlobal(QPoint(0, 0)))
        b_sig_chk = _backdrop_state_sig(backdrop)
        panel_key = (
            w_i, h_i, round(dpr, 2), id(backdrop), tl_chk.x(), tl_chk.y(),
            theme_sig, round(radius, 1), bool(round_right), bool(popup), b_sig_chk,
        )
        p_cached = getattr(widget, "_frosted_panel_cache", None)
        if p_cached is not None and p_cached[0] == panel_key:
            painter.drawPixmap(QPoint(0, 0), p_cached[1])
            return
        ppix = QPixmap(max(1, int(round(w_i * dpr))), max(1, int(round(h_i * dpr))))
        ppix.setDevicePixelRatio(dpr)
        ppix.fill(Qt.transparent)
        pp = QPainter(ppix)
        _paint_glass_layers(pp, draw_backdrop=True)
        pp.end()
        setattr(widget, "_frosted_panel_cache", (panel_key, ppix))
        painter.drawPixmap(QPoint(0, 0), ppix)
        return

    _paint_glass_layers(painter, draw_backdrop=True)


def _hex_rgb_f32(hex_col: str, fallback: str = "#131722") -> np.ndarray:
    c = QColor(hex_col)
    if not c.isValid():
        c = QColor(fallback)
    return np.array([float(c.red()), float(c.green()), float(c.blue())], dtype=np.float32)


def _rgb_to_dithered_pixmap(rgb_f32: np.ndarray, dpr: float, alpha_byte: int = 255) -> QPixmap:
    """Quantize float32 RGB buffer to QPixmap using Interleaved Gradient Noise to eliminate 8-bit banding."""
    h, w, _ = rgb_f32.shape
    gy = np.arange(h, dtype=np.float32)[:, None]
    gx = np.arange(w, dtype=np.float32)[None, :]
    ign = np.modf(52.9829189 * np.modf(0.06711056 * gx + 0.00583715 * gy)[0])[0]
    rgba = np.empty((h, w, 4), dtype=np.uint8)
    a_b = max(0, min(255, int(alpha_byte)))
    if a_b >= 255:
        rgba[:, :, :3] = np.clip(np.floor(rgb_f32 + ign[:, :, None]), 0.0, 255.0).astype(np.uint8)
        rgba[:, :, 3] = 255
        qimg = QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888).copy()
    else:
        a_f = a_b / 255.0
        rgba[:, :, :3] = np.clip(np.floor(rgb_f32 * a_f + ign[:, :, None]), 0.0, float(a_b)).astype(np.uint8)
        rgba[:, :, 3] = a_b
        qimg = QImage(rgba.data, w, h, w * 4, QImage.Format_RGBA8888_Premultiplied).copy()
    pix = QPixmap.fromImage(qimg)
    pix.setDevicePixelRatio(dpr)
    return pix


def _blur_rgba_f32(img: QImage, blur_px: int, target_w: int, target_h: int) -> QImage:
    """Fast edge-clamped multi-pass separable Gaussian-like blur on RGBA image."""
    r = max(1, int(blur_px))
    ds = max(1, min(12, int(math.ceil(r / 3.5))))
    bw = max(12, target_w // ds)
    bh = max(12, target_h // ds)
    small = img.scaled(bw, bh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation).convertToFormat(
        QImage.Format_RGBA8888_Premultiplied
    )
    bpl = small.bytesPerLine()
    raw = np.frombuffer(small.constBits(), dtype=np.uint8, count=bh * bpl)
    arr = raw.reshape(bh, bpl)[:, : bw * 4].reshape(bh, bw, 4).astype(np.float32)

    passes = max(2, min(6, 2 + r // 8))
    px = np.empty((bh, bw + 4, 4), dtype=np.float32)
    py = np.empty((bh + 4, bw, 4), dtype=np.float32)
    for _ in range(passes):
        px[:, 2:-2] = arr
        px[:, :2] = arr[:, :1]
        px[:, -2:] = arr[:, -1:]
        arr = (px[:, :-4] + px[:, 1:-3] + px[:, 2:-2] + px[:, 3:-1] + px[:, 4:]) * 0.2

        py[2:-2, :] = arr
        py[:2, :] = arr[:1, :]
        py[-2:, :] = arr[-1:, :]
        arr = (py[:-4, :] + py[1:-3, :] + py[2:-2, :] + py[3:-1, :] + py[4:, :]) * 0.2

    out = np.ascontiguousarray(np.clip(arr, 0.0, 255.0).astype(np.uint8))
    q_blur = QImage(out.data, bw, bh, bw * 4, QImage.Format_RGBA8888_Premultiplied).copy()
    return q_blur.scaled(target_w, target_h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


def _get_processed_bg_array(
    path_str: str, pw: int, ph: int, fit_mode: str, blur_px: int,
) -> tuple[np.ndarray, np.ndarray] | None:
    p_str = str(path_str or "").strip()
    if not p_str:
        return None
    try:
        st = os.stat(p_str)
    except OSError:
        return None
    key = (p_str, int(st.st_mtime_ns), pw, ph, str(fit_mode or "cover"), max(0, min(40, int(blur_px))))
    cached = _BG_IMG_CACHE.get(key)
    if cached is not None:
        return cached

    reader = QImageReader(p_str)
    reader.setAutoTransform(True)
    src_img = reader.read()
    if src_img.isNull() or src_img.width() <= 0 or src_img.height() <= 0:
        return None

    fitted = QImage(pw, ph, QImage.Format_RGBA8888_Premultiplied)
    fitted.fill(Qt.transparent)
    fp = QPainter(fitted)
    fp.setRenderHint(QPainter.SmoothPixmapTransform, True)
    fm = str(fit_mode or "cover").lower()
    if fm == "stretch":
        scaled = src_img.scaled(pw, ph, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        fp.drawImage(0, 0, scaled)
    elif fm == "contain":
        scaled = src_img.scaled(pw, ph, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        fp.drawImage((pw - scaled.width()) // 2, (ph - scaled.height()) // 2, scaled)
    elif fm == "center":
        fp.drawImage((pw - src_img.width()) // 2, (ph - src_img.height()) // 2, src_img)
    else:  # cover
        scaled = src_img.scaled(pw, ph, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        sx = max(0, (scaled.width() - pw) // 2)
        sy = max(0, (scaled.height() - ph) // 2)
        fp.drawImage(QRect(0, 0, pw, ph), scaled, QRect(sx, sy, pw, ph))
    fp.end()

    if int(blur_px) > 0:
        fitted = _blur_rgba_f32(fitted, int(blur_px), pw, ph)
    rgba_img = fitted.convertToFormat(QImage.Format_RGBA8888)
    bpl = rgba_img.bytesPerLine()
    raw = np.frombuffer(rgba_img.constBits(), dtype=np.uint8, count=ph * bpl)
    arr = raw.reshape(ph, bpl)[:, : pw * 4].reshape(ph, pw, 4).astype(np.float32)
    res = (np.ascontiguousarray(arr[:, :, :3]), np.ascontiguousarray(arr[:, :, 3:4] * (1.0 / 255.0)))
    _lru_put(_BG_IMG_CACHE, key, res, 6)
    return res


def prepare_canvas_frame_pix(widget: QWidget, cfg: dict, pw: int, ph: int, dpr: float) -> QPixmap:
    """Allocate or reuse canvas backing QPixmap with accurate DPR and alpha-translucency support."""
    translucent = int(cfg.get("bg_win_opacity", 100)) < 100
    if widget.testAttribute(Qt.WA_OpaquePaintEvent) == translucent:
        widget.setAttribute(Qt.WA_OpaquePaintEvent, not translucent)
        QTimer.singleShot(0, widget, widget.update)
    f_key = (pw, ph, round(dpr, 2), translucent)
    fpix = getattr(widget, "_frame_pix", None)
    if fpix is None or getattr(widget, "_frame_key", None) != f_key:
        fpix = QPixmap(pw, ph)
        fpix.setDevicePixelRatio(dpr)
        if translucent:
            fpix.fill(Qt.transparent)
        widget._frame_pix = fpix
        widget._frame_key = f_key
    return fpix


def _draw_backdrop_pixmap(
    painter: QPainter,
    rect: QRectF,
    pix: QPixmap,
    replace_alpha: bool = False,
) -> None:
    """Draw a 1:1 device-pixel backdrop pixmap identically on cache hits and misses."""
    painter.save()
    painter.setClipRect(rect, Qt.IntersectClip)
    if replace_alpha:
        painter.setCompositionMode(QPainter.CompositionMode_Source)
    painter.drawPixmap(QPoint(int(round(rect.x())), int(round(rect.y()))), pix)
    painter.restore()


def _render_canvas_backdrop_rgb(
    pw: int,
    ph: int,
    is_dark: bool,
    plot_bg: str,
    win_bg: str,
    tint: str,
    accent: str,
) -> np.ndarray:
    c_mid = _hex_rgb_f32(plot_bg, "#131722" if is_dark else "#C5CCD9")
    c_tl = _hex_rgb_f32(_blend_hex(plot_bg, win_bg, 0.22).name())
    c_br = _hex_rgb_f32(_blend_hex(plot_bg, tint, 0.05 if is_dark else 0.06).name())

    yy = np.linspace(0.0, 1.0, ph, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, pw, dtype=np.float32)[None, :]
    u = 0.5 * (xx + yy)
    w_tl = np.clip(1.0 - u / 0.55, 0.0, 1.0)[:, :, None]
    w_br = np.clip((u - 0.55) / 0.45, 0.0, 1.0)[:, :, None]
    rgb = c_mid[None, None, :] * (1.0 - w_tl - w_br) + c_tl[None, None, :] * w_tl + c_br[None, None, :] * w_br

    aspect = pw / max(1.0, float(ph))
    d1 = ((xx - 0.18) * aspect) ** 2 + (yy - 0.20) ** 2
    d2 = ((xx - 0.82) * aspect) ** 2 + (yy - 0.80) ** 2
    b1_rgb = _hex_rgb_f32(_blend_hex(tint, accent, 0.30).name())
    b2_rgb = _hex_rgb_f32(_blend_hex(accent, tint, 0.45).name())
    a1 = (0.048 if is_dark else 0.044) * np.exp(-3.4 * d1)[:, :, None]
    a2 = (0.032 if is_dark else 0.032) * np.exp(-3.8 * d2)[:, :, None]
    return rgb * (1.0 - a1 - a2) + b1_rgb[None, None, :] * a1 + b2_rgb[None, None, :] * a2


def paint_canvas_backdrop(painter: QPainter, rect: QRectF, cfg: dict, fast: bool = False) -> None:
    """Paint band-free dithered ambient gradient (and optional window translucency) on plot canvases."""
    w_i, h_i = int(round(rect.width())), int(round(rect.height()))
    if w_i <= 0 or h_i <= 0:
        return
    is_dark = cfg.get("theme", "dark") == "dark"
    plot_bg = cfg.get("plot_bg", "#131722" if is_dark else "#E4E8F1")
    win_bg = cfg.get("win_bg", "#10131A" if is_dark else "#DDE2EE")
    tint = cfg.get("primary_container") or cfg.get("accent") or ("#264170" if is_dark else "#BACDF7")
    accent = cfg.get("accent") or tint
    win_op = max(40, min(100, int(cfg.get("bg_win_opacity", 100))))
    alpha_b = 255 if win_op >= 100 else max(32, int(round(win_op * 2.55)))
    dev = painter.device()
    dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
    key = (w_i, h_i, round(dpr, 2), is_dark, plot_bg, win_bg, tint, accent, alpha_b)
    cached = _lru_get(_BACKDROP_PIX_CACHE, key)
    if cached is not None:
        _draw_backdrop_pixmap(painter, rect, cached, replace_alpha=alpha_b < 255)
        return

    pw, ph = max(1, int(math.ceil(w_i * dpr))), max(1, int(math.ceil(h_i * dpr)))
    if fast and pw > 96 and ph > 96:
        # Downsampled lightweight ambient gradient while animating geometry
        lw, lh = max(24, pw // 4), max(24, ph // 4)
        lkey = ("fast", lw, lh, is_dark, plot_bg, win_bg, tint, accent, alpha_b)
        lpix = _lru_get(_BACKDROP_PIX_CACHE, lkey)
        if lpix is None:
            rgb_l = _render_canvas_backdrop_rgb(lw, lh, is_dark, plot_bg, win_bg, tint, accent)
            lpix = _rgb_to_dithered_pixmap(rgb_l, 1.0, alpha_byte=alpha_b)
            _lru_put(_BACKDROP_PIX_CACHE, lkey, lpix, 24)
        painter.save()
        painter.setClipRect(rect, Qt.IntersectClip)
        painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if alpha_b < 255:
            painter.setCompositionMode(QPainter.CompositionMode_Source)
        painter.drawPixmap(rect, lpix, QRectF(lpix.rect()))
        painter.restore()
        return

    rgb = _render_canvas_backdrop_rgb(pw, ph, is_dark, plot_bg, win_bg, tint, accent)
    pix = _rgb_to_dithered_pixmap(rgb, dpr, alpha_byte=alpha_b)
    _lru_put(_BACKDROP_PIX_CACHE, key, pix, 24)
    _draw_backdrop_pixmap(painter, rect, pix, replace_alpha=alpha_b < 255)


def paint_desktop_backdrop(painter: QPainter, rect: QRectF, cfg: dict) -> QPixmap | None:
    """Paint band-free Gemini desktop aura + optional custom blurred/translucent wallpaper image."""
    w_i, h_i = int(round(rect.width())), int(round(rect.height()))
    if w_i <= 0 or h_i <= 0:
        return None
    is_dark = cfg.get("theme", "dark") == "dark"
    win_bg = cfg.get("win_bg", "#10131A" if is_dark else "#DDE2EE")
    tint = cfg.get("primary_container") or ("#264170" if is_dark else "#BACDF7")
    accent = cfg.get("accent") or ("#8AB4F8" if is_dark else "#2B5BB5")
    bg_path = str(cfg.get("bg_image_path", "") or "").strip()
    bg_fit = str(cfg.get("bg_fit", "cover") or "cover")
    bg_blur = max(0, min(40, int(cfg.get("bg_blur", 0))))
    bg_op = max(0, min(100, int(cfg.get("bg_opacity", 85))))
    bg_dim = max(0, min(85, int(cfg.get("bg_dim", 25))))
    img_mtime = 0
    if bg_path:
        try:
            img_mtime = int(os.stat(bg_path).st_mtime_ns)
        except OSError:
            bg_path = ""

    dev = painter.device()
    dpr = float(dev.devicePixelRatioF()) if dev is not None and hasattr(dev, "devicePixelRatioF") else 1.0
    key = (w_i, h_i, round(dpr, 2), is_dark, win_bg, tint, accent, bg_path, img_mtime, bg_fit, bg_blur, bg_op, bg_dim)
    cached = _DESKTOP_PIX_CACHE.get(key)
    if cached is not None:
        _draw_backdrop_pixmap(painter, rect, cached)
        return cached

    pw, ph = max(1, int(math.ceil(w_i * dpr))), max(1, int(math.ceil(h_i * dpr)))
    span = max(float(pw), float(ph), 100.0)
    yy = np.arange(ph, dtype=np.float32)[:, None]
    xx = np.arange(pw, dtype=np.float32)[None, :]

    if is_dark:
        edge_rgb = _hex_rgb_f32(_blend_hex("#06080C", win_bg, 0.22).name(), "#07090F")
        glow_hex = _blend_hex("#142D6E", _blend_hex(tint, accent, 0.35), 0.45)
        glow_rgb = _hex_rgb_f32(glow_hex.name())
        core_rgb = _hex_rgb_f32(_blend_hex(glow_hex.name(), accent, 0.30).name())
        rx = max(40.0, span * 0.46 * 1.22)
        ry = max(40.0, span * 0.46 * 0.88)
        d2 = ((xx - pw * 0.50) / rx) ** 2 + ((yy - ph * 0.47) / ry) ** 2
        d2_core = ((xx - pw * 0.50) / (rx * 0.56)) ** 2 + ((yy - ph * 0.44) / (ry * 0.56)) ** 2
        a_main = 0.30 * np.exp(-2.3 * d2)[:, :, None]
        a_core = 0.14 * np.exp(-2.6 * d2_core)[:, :, None]
        rgb = edge_rgb[None, None, :] * (1.0 - a_main) + glow_rgb[None, None, :] * a_main
        rgb = rgb * (1.0 - a_core) + core_rgb[None, None, :] * a_core
    else:
        edge_rgb = _hex_rgb_f32(_blend_hex(win_bg, "#68748B", 0.30).name(), "#A8B2C4")
        glow_rgb = _hex_rgb_f32(_blend_hex(win_bg, accent, 0.18).name())
        rx = max(40.0, span * 0.48 * 1.20)
        ry = max(40.0, span * 0.48 * 0.88)
        d2 = ((xx - pw * 0.50) / rx) ** 2 + ((yy - ph * 0.46) / ry) ** 2
        a_main = 0.36 * np.exp(-2.2 * d2)[:, :, None]
        rgb = edge_rgb[None, None, :] * (1.0 - a_main) + glow_rgb[None, None, :] * a_main

    if bg_path and bg_op > 0:
        img_res = _get_processed_bg_array(bg_path, pw, ph, bg_fit, bg_blur)
        if img_res is not None:
            img_rgb, img_a = img_res
            w_blend = img_a * (bg_op / 100.0)
            rgb = rgb * (1.0 - w_blend) + img_rgb * w_blend
            if bg_dim > 0:
                veil = np.array([5.0, 7.0, 12.0] if is_dark else [196.0, 204.0, 218.0], dtype=np.float32)
                d_f = (bg_dim / 100.0) * img_a
                rgb = rgb * (1.0 - d_f) + veil[None, None, :] * d_f

    pix = _rgb_to_dithered_pixmap(rgb, dpr, alpha_byte=255)
    _lru_put(_DESKTOP_PIX_CACHE, key, pix, 8)
    _draw_backdrop_pixmap(painter, rect, pix)
    return pix


def _build_vector_icon(color_hex: str, draw_fn: Callable[[QPainter, QColor], None]) -> QIcon:
    """Create a 24x24 anti-aliased theme-colored QIcon with normal and disabled alpha states."""
    c = QColor(color_hex)
    if not c.isValid():
        c = QColor("#E2E6F2")
    icon = QIcon()
    for mode, alpha in ((QIcon.Normal, 255), (QIcon.Disabled, 96)):
        col = QColor(c)
        col.setAlpha(alpha)
        pix = QPixmap(24, 24)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(col)
        draw_fn(p, col)
        p.end()
        icon.addPixmap(pix, mode, QIcon.Off)
    return icon


def make_pause_icon(color_hex: str) -> QIcon:
    """Create a crisp theme-colored two-vertical-bars pause vector icon."""
    def _draw(p: QPainter, _col: QColor) -> None:
        p.drawRoundedRect(QRectF(5.5, 4.5, 4.2, 15.0), 1.6, 1.6)
        p.drawRoundedRect(QRectF(14.3, 4.5, 4.2, 15.0), 1.6, 1.6)

    return _build_vector_icon(color_hex, _draw)


def make_play_icon(color_hex: str) -> QIcon:
    """Create a crisp theme-colored right-pointing triangle play vector icon."""
    def _draw(p: QPainter, _col: QColor) -> None:
        path = QPainterPath()
        path.moveTo(6.5, 4.5)
        path.lineTo(19.0, 12.0)
        path.lineTo(6.5, 19.5)
        path.closeSubpath()
        p.drawPath(path)

    return _build_vector_icon(color_hex, _draw)


def make_step_icon(color_hex: str, forward: bool = True) -> QIcon:
    """Create a crisp theme-colored step-backward or step-forward vector icon."""
    def _draw(p: QPainter, _col: QColor) -> None:
        path = QPainterPath()
        if forward:
            path.moveTo(5.0, 5.2)
            path.lineTo(14.6, 12.0)
            path.lineTo(5.0, 18.8)
            path.closeSubpath()
            p.drawPath(path)
            p.drawRoundedRect(QRectF(15.6, 5.2, 3.2, 13.6), 1.3, 1.3)
        else:
            p.drawRoundedRect(QRectF(5.2, 5.2, 3.2, 13.6), 1.3, 1.3)
            path.moveTo(19.0, 5.2)
            path.lineTo(9.4, 12.0)
            path.lineTo(19.0, 18.8)
            path.closeSubpath()
            p.drawPath(path)

    return _build_vector_icon(color_hex, _draw)


def _app_theme_cfg() -> dict:
    app = QApplication.instance()
    if app is not None:
        cfg = app.property("_current_theme_cfg")
        if isinstance(cfg, dict) and cfg:
            return cfg
    return {"theme": "dark", "side_bg": "#191E2B", "accent": "#8AB4F8", "primary_container": "#264170"}


class _ComboGlassFilter(QObject):
    """Paints a cached multi-layer blurred frosted glass background on QComboBoxPrivateContainer."""

    def __init__(self, cont: QWidget, combo: QComboBox) -> None:
        super().__init__(cont)
        self._combo_ref = weakref.ref(combo)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        t = event.type()
        if t in (QEvent.Show, QEvent.Hide):
            setattr(obj, "_frosted_cache_data", None)
            return False
        if t == QEvent.Paint:
            p = QPainter(obj)
            cb = self._combo_ref()
            backdrop = cb.window() if cb is not None else None
            paint_frosted_glass(
                obj,
                p,
                backdrop=backdrop,
                cfg=_app_theme_cfg(),
                radius=12.0,
                round_right=True,
                popup=True,
                use_cache=True,
            )
            return True
        return False


def _polish_combo_popup(cb: QComboBox) -> None:
    """Attach frosted-blur backdrop and transparent viewport to QComboBox popup container."""
    view = cb.view()
    if view is None:
        return
    view.setFrameShape(QFrame.NoFrame)
    view.setAutoFillBackground(False)
    vp = view.viewport()
    if vp is not None:
        vp.setAutoFillBackground(False)
        vp.setStyleSheet("background: transparent; border: none;")
    cont = view.parentWidget()
    if cont is not None and cont.inherits("QComboBoxPrivateContainer"):
        cont.setObjectName("comboPopupFrame")
        cont.setAutoFillBackground(False)
        if not cont.testAttribute(Qt.WA_WState_Created):
            cont.setAttribute(Qt.WA_TranslucentBackground, True)
        cont.setStyleSheet("#comboPopupFrame { background: transparent; border: none; padding: 0px; }")
        if cont.property("_glass_filter_installed") is not True:
            gf = _ComboGlassFilter(cont, cb)
            setattr(cont, "_combo_glass_filter", gf)
            cont.setProperty("_glass_filter_installed", True)
            cont.installEventFilter(gf)


def _prepare_menu_translucent(menu: QMenu) -> None:
    """Safely enable ARGB translucency on QMenu ONLY before native window creation."""
    if menu.isVisible() or menu.testAttribute(Qt.WA_WState_Created):
        return
    flags = menu.windowFlags()
    if not (flags & Qt.NoDropShadowWindowHint):
        menu.setWindowFlags(flags | Qt.NoDropShadowWindowHint)
    menu.setAutoFillBackground(False)
    menu.setAttribute(Qt.WA_TranslucentBackground, True)


class FrostedMenu(QMenu):
    """QMenu painting a cached frosted-blur glass layer behind transparent action rows."""

    def __init__(self, title_or_parent=None, parent: QWidget | None = None) -> None:
        if isinstance(title_or_parent, str):
            super().__init__(title_or_parent, parent)
            host = parent.window() if parent is not None else None
        else:
            super().__init__(title_or_parent)
            host = title_or_parent.window() if title_or_parent is not None else None
        self.setObjectName("frostedMenu")
        self._menu_cfg: dict = {}
        self._backdrop_widget: QWidget | None = host
        self._frosted_cache_data = None

    def showEvent(self, event) -> None:  # noqa: N802
        self._frosted_cache_data = None
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802
        self._frosted_cache_data = None
        super().hideEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        cfg = self._menu_cfg or _app_theme_cfg()
        backdrop = self._backdrop_widget or (self.parentWidget().window() if self.parentWidget() else None)
        paint_frosted_glass(
            self,
            p,
            backdrop=backdrop,
            cfg=cfg,
            radius=12.0,
            round_right=True,
            popup=True,
            use_cache=True,
        )
        p.end()
        super().paintEvent(event)


class PopupPolishFilter(QObject):
    """App-wide Polish-time filter keeping QMenu & QComboBox popups clean without stuck grabs."""

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Polish:
            if isinstance(obj, QMenu):
                _prepare_menu_translucent(obj)
            elif isinstance(obj, QComboBox):
                _polish_combo_popup(obj)
        return False


def ensure_popup_filter(app: QApplication | None, cfg: dict | None = None) -> None:
    """Install PopupPolishFilter idempotently on QApplication before building UI."""
    if app is None:
        return
    if cfg is not None:
        app.setProperty("_current_theme_cfg", dict(cfg))
    if app.property("_popup_filter_installed") is not True:
        flt = PopupPolishFilter(app)
        app.setProperty("_popup_filter_obj", flt)
        app.setProperty("_popup_filter_installed", True)
        app.installEventFilter(flt)


def apply_qt_palette(app: QApplication, cfg: dict) -> None:
    """Apply M3 colors to QApplication QPalette and ensure clean ARGB popup styling."""
    ensure_popup_filter(app, cfg)
    is_dark = cfg.get("theme", "dark") == "dark"
    p_cont = cfg.get("primary_container", "#264170" if is_dark else "#BACDF7")
    on_p_cont = cfg.get("on_primary_container", "#DCE8FF" if is_dark else "#082254")
    pal = QPalette()
    pal.setColor(QPalette.Window, QColor(cfg["win_bg"]))
    pal.setColor(QPalette.WindowText, QColor(cfg["fg"]))
    pal.setColor(QPalette.Base, QColor(cfg["side_bg"]))
    pal.setColor(QPalette.AlternateBase, QColor(cfg["win_bg"]))
    pal.setColor(QPalette.Text, QColor(cfg["fg"]))
    pal.setColor(QPalette.Button, QColor(cfg["btn_bg"]))
    pal.setColor(QPalette.ButtonText, QColor(cfg["fg"]))
    pal.setColor(QPalette.ToolTipBase, QColor(cfg["entry_bg"]))
    pal.setColor(QPalette.ToolTipText, QColor(cfg["fg"]))
    pal.setColor(QPalette.Highlight, QColor(p_cont))
    pal.setColor(QPalette.HighlightedText, QColor(on_p_cont))
    pal.setColor(QPalette.PlaceholderText, QColor(cfg["muted"]))
    app.setPalette(pal)


def make_themed_menu(parent: QWidget, cfg: dict) -> QMenu:
    """Create a FrostedMenu anchored to top-level window with multi-layer blur & ARGB corners."""
    host = parent.window() if parent is not None else None
    menu = FrostedMenu(host)
    style_menu(menu, cfg)
    return menu


def add_themed_submenu(parent_menu: QMenu, title: str, cfg: dict | None = None) -> QMenu:
    """Add a frosted submenu child inheriting the top-level window backdrop."""
    host = parent_menu._backdrop_widget if isinstance(parent_menu, FrostedMenu) else (
        parent_menu.parentWidget().window() if parent_menu.parentWidget() else None
    )
    sub = FrostedMenu(title, parent_menu)
    sub._backdrop_widget = host
    parent_menu.addMenu(sub)
    if cfg is not None:
        style_menu(sub, cfg)
    return sub


def style_menu(menu: QMenu, cfg: dict) -> None:
    """Apply theme colors & ARGB translucency on QMenu / FrostedMenu."""
    _prepare_menu_translucent(menu)
    if isinstance(menu, FrostedMenu):
        menu._menu_cfg = dict(cfg)
    is_dark = cfg.get("theme", "dark") == "dark"
    bg = cfg.get("entry_bg", "#23293A" if is_dark else "#CFD6E6")
    fg = cfg.get("fg", "#E6EAF4" if is_dark else "#181C26")
    bd = cfg.get("border", "#3E4761" if is_dark else "#A8B2C8")
    p_cont = cfg.get("primary_container", "#264170" if is_dark else "#BACDF7")
    on_p_cont = cfg.get("on_primary_container", "#DCE8FF" if is_dark else "#082254")
    pal = menu.palette()
    pal.setColor(QPalette.Window, QColor(bg))
    pal.setColor(QPalette.Base, QColor(bg))
    pal.setColor(QPalette.WindowText, QColor(fg))
    pal.setColor(QPalette.Text, QColor(fg))
    pal.setColor(QPalette.Highlight, QColor(p_cont))
    pal.setColor(QPalette.HighlightedText, QColor(on_p_cont))
    menu.setPalette(pal)
    if isinstance(menu, FrostedMenu):
        menu.setStyleSheet(
            f"QMenu#frostedMenu {{ background-color: transparent; color: {fg}; border: none; "
            f"border-radius: 12px; padding: 6px; }}"
            f"QMenu#frostedMenu::item {{ padding: 7px 16px; border-radius: 9px; "
            f"background-color: transparent; color: {fg}; }}"
            f"QMenu#frostedMenu::item:selected {{ background-color: {p_cont}; color: {on_p_cont}; }}"
            f"QMenu#frostedMenu::separator {{ height: 1px; background-color: {bd}; margin: 4px 8px; }}"
        )
    else:
        menu.setStyleSheet(
            f"QMenu {{ background-color: {bg}; color: {fg}; border: 1px solid {bd}; "
            f"border-radius: 12px; padding: 6px; }}"
            f"QMenu::item {{ padding: 7px 16px; border-radius: 9px; background-color: transparent; color: {fg}; }}"
            f"QMenu::item:selected {{ background-color: {p_cont}; color: {on_p_cont}; }}"
            f"QMenu::separator {{ height: 1px; background-color: {bd}; margin: 4px 8px; }}"
        )


def build_qss(cfg: dict) -> str:
    """Build global Material Design 3 Qt Style Sheet from cfg dictionary."""
    fam = cfg.get("font_family") or ("Microsoft YaHei UI" if os.name == "nt" else "Noto Sans CJK SC")
    sz = int(cfg.get("font_size", 10))
    log_sz = int(cfg.get("log_size", 9))
    is_dark = cfg.get("theme", "dark") == "dark"

    win_bg = cfg["win_bg"]
    fg = cfg["fg"]
    eb = cfg["entry_bg"]
    pb = cfg["plot_bg"]
    btn = cfg["btn_bg"]
    bactive = cfg["btn_active"]
    accent = cfg["accent"]
    primary = cfg["primary"]
    pactive = cfg["primary_active"]
    on_primary = cfg.get("on_primary", "#062B66" if is_dark else "#FFFFFF")
    p_cont = cfg.get("primary_container", "#264170" if is_dark else "#BACDF7")
    on_p_cont = cfg.get("on_primary_container", "#DCE8FF" if is_dark else "#082254")
    head = cfg["head_bg"]
    side = cfg["side_bg"]
    tab = cfg["tab_bg"]
    sel = cfg["sel_bg"]
    status = cfg["status_bg"]
    hover = cfg["hover"]
    muted = cfg["muted"]
    border = cfg["border"]
    ok = cfg["ok"]

    up_svg = (_ASSETS / f"spin_up_{'dark' if is_dark else 'light'}.svg").as_posix()
    dn_svg = (_ASSETS / f"spin_down_{'dark' if is_dark else 'light'}.svg").as_posix()

    return f"""
    * {{
        font-family: "{fam}", {UI_FONT_FALLBACK_CSS};
        font-size: {sz}pt;
        color: {fg};
    }}
    QMainWindow, QDialog, QFileDialog, QWidget#root {{
        background-color: {win_bg};
    }}
    QFrame#topbar {{
        background-color: {head};
        border-bottom: 1px solid {hex_to_rgba(border, 120)};
    }}
    QFrame#statusbar {{
        background-color: {status};
        border-top: 1px solid {hex_to_rgba(border, 120)};
    }}
    QFrame#popover, QFrame#drawer, QFrame#card {{
        background-color: {side};
        border: 1px solid {hex_to_rgba(border, 140)};
        border-radius: 16px;
    }}
    QFrame#segWrap {{
        background-color: {eb};
        border: 1px solid {hex_to_rgba(border, 160)};
        border-radius: 15px;
    }}
    QLabel {{
        background: transparent;
        border: none;
    }}
    QLabel#brand {{
        font-size: {sz + 1}pt;
        font-weight: 700;
        letter-spacing: 0.6px;
        color: {fg};
    }}
    QLabel#section {{
        font-size: {sz + 1}pt;
        font-weight: 600;
        color: {fg};
    }}
    QLabel#muted {{
        color: {muted};
        font-size: {max(8, sz - 1)}pt;
    }}
    QPushButton, QToolButton {{
        background-color: {btn};
        border: 1px solid {hex_to_rgba(border, 120)};
        border-radius: 14px;
        padding: 5px 14px;
        font-weight: 500;
        color: {fg};
    }}
    QPushButton:hover, QToolButton:hover {{
        background-color: {bactive};
    }}
    QPushButton:disabled, QToolButton:disabled {{
        background-color: {eb};
        color: {hex_to_rgba(fg, 96)};
        border-color: transparent;
    }}
    QToolButton {{
        border-radius: 12px;
        padding: 5px 9px;
    }}
    QPushButton#pill {{
        background-color: {eb};
        border: 1px solid {hex_to_rgba(border, 175)};
        border-radius: 14px;
        padding: 5px 14px;
        color: {fg};
        font-weight: 500;
    }}
    QPushButton#pill:hover {{
        background-color: {hover};
        border-color: {accent};
    }}
    QPushButton#dockHandle {{
        background-color: {p_cont};
        border: 1px solid {hex_to_rgba(accent, 140)};
        border-radius: 14px;
        padding: 6px 14px;
        color: {on_p_cont};
        font-weight: 600;
    }}
    QPushButton#dockHandle:hover {{
        background-color: {primary};
        color: {on_primary};
    }}
    QPushButton#primary {{
        background-color: {primary};
        border: 1px solid transparent;
        border-radius: 14px;
        padding: 5px 16px;
        color: {on_primary};
        font-weight: 600;
    }}
    QPushButton:default, QPushButton#primary:default {{
        border-radius: 14px;
    }}
    QPushButton#primary:hover {{
        background-color: {pactive};
    }}
    QPushButton#primary:disabled {{
        background-color: {eb};
        color: {hex_to_rgba(fg, 96)};
    }}
    QPushButton#tonalFab {{
        background-color: {p_cont};
        border: none;
        border-radius: 11px;
        color: {on_p_cont};
        font-weight: 700;
        padding: 0px;
    }}
    QPushButton#tonalFab:hover {{
        background-color: {primary};
        color: {on_primary};
    }}
    QPushButton#connected {{
        background-color: {hex_to_rgba(ok, 45)};
        border: 1px solid {hex_to_rgba(ok, 150)};
        border-radius: 14px;
        padding: 5px 14px;
        color: {ok};
        font-weight: 600;
    }}
    QPushButton#connected:hover {{
        background-color: {hex_to_rgba(ok, 70)};
    }}
    QPushButton#ghost {{
        background-color: transparent;
        border: none;
        color: {muted};
        padding: 4px 10px;
        border-radius: 12px;
        font-weight: 500;
    }}
    QPushButton#ghost:hover {{
        background-color: {hover};
        color: {fg};
    }}
    QPushButton#segBtn {{
        background-color: transparent;
        border: none;
        border-radius: 13px;
        padding: 5px 14px;
        color: {muted};
        font-weight: 600;
    }}
    QPushButton#segBtn:hover {{
        background-color: {hover};
        color: {fg};
    }}
    QPushButton#segBtn[active="true"] {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox {{
        background-color: {eb};
        border: 1px solid {hex_to_rgba(border, 160)};
        border-radius: 11px;
        padding: 5px 10px;
        selection-background-color: {sel};
        selection-color: {on_p_cont};
    }}
    QSpinBox, QDoubleSpinBox {{
        padding-right: 26px;
    }}
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {{
        border: 1.5px solid {accent};
    }}
    QSpinBox::up-button, QDoubleSpinBox::up-button {{
        subcontrol-origin: border;
        subcontrol-position: top right;
        width: 22px;
        margin: 2px 3px 1px 0px;
        border-radius: 6px;
        background-color: {btn};
        border: 1px solid {hex_to_rgba(border, 120)};
    }}
    QSpinBox::down-button, QDoubleSpinBox::down-button {{
        subcontrol-origin: border;
        subcontrol-position: bottom right;
        width: 22px;
        margin: 1px 3px 2px 0px;
        border-radius: 6px;
        background-color: {btn};
        border: 1px solid {hex_to_rgba(border, 120)};
    }}
    QSpinBox::up-button:hover, QSpinBox::down-button:hover,
    QDoubleSpinBox::up-button:hover, QDoubleSpinBox::down-button:hover {{
        background-color: {p_cont};
        border-color: {accent};
    }}
    QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {{
        image: url("{up_svg}");
        width: 10px;
        height: 10px;
    }}
    QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {{
        image: url("{dn_svg}");
        width: 10px;
        height: 10px;
    }}
    QComboBox::drop-down {{
        border: none;
        width: 24px;
        border-top-right-radius: 12px;
        border-bottom-right-radius: 12px;
    }}
    QComboBox::down-arrow {{
        image: url("{dn_svg}");
        width: 11px;
        height: 11px;
    }}
    QFrame#comboPopupFrame {{
        background-color: transparent;
        border: none;
        padding: 0px;
    }}
    QComboBox QAbstractItemView {{
        background-color: transparent;
        border: none;
        selection-background-color: {p_cont};
        selection-color: {on_p_cont};
        outline: none;
        padding: 5px;
    }}
    QComboBox QAbstractItemView::item {{
        padding: 5px 10px;
        border-radius: 8px;
        min-height: 22px;
        background-color: transparent;
        color: {fg};
    }}
    QComboBox QAbstractItemView::item:selected,
    QComboBox QAbstractItemView::item:hover {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QMenu {{
        background-color: {eb};
        color: {fg};
        border: 1px solid {border};
        border-radius: 12px;
        padding: 6px;
    }}
    QMenu::item {{
        padding: 6px 14px;
        border-radius: 8px;
        background-color: transparent;
        color: {fg};
    }}
    QMenu::item:selected {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QMenu::separator {{
        height: 1px;
        background-color: {border};
        margin: 4px 8px;
    }}
    QCheckBox {{
        spacing: 8px;
        background: transparent;
    }}
    QCheckBox::indicator {{
        width: 16px;
        height: 16px;
        border-radius: 5px;
        border: 1.5px solid {muted};
        background-color: transparent;
    }}
    QCheckBox::indicator:hover {{
        border-color: {accent};
    }}
    QCheckBox::indicator:checked {{
        background-color: {primary};
        border-color: {primary};
    }}
    QTabWidget::pane {{
        border: 1px solid {hex_to_rgba(border, 130)};
        border-radius: 14px;
        background-color: {side};
        top: -1px;
    }}
    QTabBar::tab {{
        background: transparent;
        color: {muted};
        padding: 8px 16px;
        border-radius: 12px;
        font-weight: 600;
    }}
    QTabBar::tab:selected {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QListView, QTreeView, QTreeWidget, QTableWidget, QTableView {{
        background-color: {side};
        alternate-background-color: {win_bg};
        border: 1px solid {hex_to_rgba(border, 130)};
        border-radius: 12px;
        outline: none;
    }}
    QListView::item, QTreeView::item, QTreeWidget::item, QTableWidget::item, QTableView::item {{
        padding: 5px 8px;
        border-radius: 8px;
    }}
    QListView::item:selected, QTreeView::item:selected,
    QTreeWidget::item:selected, QTableWidget::item:selected, QTableView::item:selected {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QListView::item:hover, QTreeView::item:hover,
    QTreeWidget::item:hover, QTableWidget::item:hover, QTableView::item:hover {{
        background-color: {hover};
    }}
    QHeaderView::section {{
        background-color: {tab};
        color: {muted};
        border: none;
        border-bottom: 1px solid {hex_to_rgba(border, 140)};
        padding: 6px 10px;
        font-weight: 600;
    }}
    QSplitter::handle {{
        background-color: {hex_to_rgba(border, 100)};
    }}
    QPlainTextEdit#logBox {{
        background-color: {pb};
        border: none;
        border-radius: 10px;
        font-family: {MONO_FONT_FALLBACK_CSS};
        font-size: {log_sz}pt;
    }}
    QMenu {{
        background-color: {eb};
        color: {fg};
        border: 1px solid {border};
        border-radius: 12px;
        padding: 6px;
    }}
    QMenu::item {{
        padding: 7px 16px;
        border-radius: 9px;
        background-color: transparent;
        color: {fg};
    }}
    QMenu::item:selected {{
        background-color: {p_cont};
        color: {on_p_cont};
    }}
    QMenu::separator {{
        height: 1px;
        background-color: {border};
        margin: 4px 8px;
    }}
    QScrollArea, QScrollArea > QWidget > QWidget {{
        background: transparent;
        border: none;
    }}
    QScrollBar:vertical {{
        background: transparent;
        width: 7px;
        margin: 4px 2px;
    }}
    QScrollBar::handle:vertical {{
        background: {hex_to_rgba(border, 180)};
        border-radius: 3px;
        min-height: 24px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {muted};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0px;
    }}
    QScrollBar:horizontal {{
        background: transparent;
        height: 7px;
        margin: 2px 4px;
    }}
    QScrollBar::handle:horizontal {{
        background: {hex_to_rgba(border, 180)};
        border-radius: 3px;
        min-width: 24px;
    }}
    QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{
        width: 0px;
    }}
    """


def _configure_file_dialog(dlg: QFileDialog) -> None:
    dlg.setOption(QFileDialog.DontUseNativeDialog, True)
    dlg.resize(860, 520)
    tv = dlg.findChild(QTreeView, "treeView")
    if tv is not None:
        hdr = tv.header()
        hdr.resizeSection(0, 310)
        hdr.resizeSection(1, 90)
        hdr.resizeSection(2, 110)


def ask_open_file(parent: QWidget | None, title: str, directory: str,
                  name_filter: str) -> str:
    """Open an M3-themed non-native file chooser so file list matches app theme."""
    dlg = QFileDialog(parent, title, directory, name_filter)
    dlg.setFileMode(QFileDialog.ExistingFile)
    dlg.setAcceptMode(QFileDialog.AcceptOpen)
    _configure_file_dialog(dlg)
    if dlg.exec() == QDialog.Accepted:
        files = dlg.selectedFiles()
        return files[0] if files else ""
    return ""


def ask_save_file(parent: QWidget | None, title: str, initial_path: str,
                  name_filter: str) -> str:
    """Open an M3-themed non-native save file chooser."""
    dlg = QFileDialog(parent, title, initial_path, name_filter)
    dlg.setFileMode(QFileDialog.AnyFile)
    dlg.setAcceptMode(QFileDialog.AcceptSave)
    _configure_file_dialog(dlg)
    if dlg.exec() == QDialog.Accepted:
        files = dlg.selectedFiles()
        return files[0] if files else ""
    return ""


class ColorPickerDialog(QDialog):
    """Material Design 3 swatch + hex input color picker dialog."""

    def __init__(self, parent: QWidget | None, initial: str = "#8AB4F8",
                 title: str = "选择颜色") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setFixedWidth(316)
        self.selected: str | None = None
        self._dlg_anim = DialogOpenAnimator(self)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        lbl = QLabel("颜色预设 / #RRGGBB")
        lbl.setObjectName("muted")
        lay.addWidget(lbl)

        grid = QGridLayout()
        grid.setSpacing(8)
        for i, col in enumerate(PRESET_COLORS):
            btn = QPushButton()
            btn.setFixedSize(36, 26)
            btn.setAutoDefault(False)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(
                f"background-color: {col}; border: 1px solid rgba(255,255,255,48); border-radius: 13px; padding: 0px;"
            )
            btn.clicked.connect(lambda _=False, c=col: self.hex_edit.setText(c))
            grid.addWidget(btn, i // 6, i % 6)
        lay.addLayout(grid)

        row = QHBoxLayout()
        self.preview = QFrame()
        self.preview.setFixedSize(34, 30)
        self.hex_edit = QLineEdit(initial or "#8AB4F8")
        self.hex_edit.textChanged.connect(self._sync_preview)
        row.addWidget(self.preview)
        row.addWidget(self.hex_edit, 1)
        lay.addLayout(row)
        self._sync_preview(self.hex_edit.text())

        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel_btn = QPushButton("取消")
        cancel_btn.setObjectName("ghost")
        cancel_btn.setAutoDefault(False)
        cancel_btn.clicked.connect(self.reject)
        ok_btn = QPushButton("确定")
        ok_btn.setObjectName("primary")
        ok_btn.setAutoDefault(False)
        ok_btn.clicked.connect(self._accept_color)
        btns.addWidget(cancel_btn)
        btns.addWidget(ok_btn)
        lay.addLayout(btns)

    def _sync_preview(self, txt: str) -> None:
        c = QColor(txt.strip())
        if c.isValid() and txt.strip().startswith("#") and len(txt.strip()) == 7:
            self.preview.setStyleSheet(
                f"background-color: {c.name()}; border-radius: 10px; border: 1px solid #666;"
            )

    def _accept_color(self) -> None:
        txt = self.hex_edit.text().strip()
        if len(txt) == 7 and txt.startswith("#"):
            try:
                int(txt[1:], 16)
                self.selected = txt
                self.accept()
            except ValueError:
                return


def choose_color_qt(parent: QWidget | None, initial: str = "#8AB4F8",
                    title: str = "选择颜色") -> str | None:
    """Open modal color picker and return chosen #RRGGBB or None."""
    dlg = ColorPickerDialog(parent, initial=initial, title=title)
    if dlg.exec() == QDialog.Accepted:
        return dlg.selected
    return None


class FrostedDrawerFrame(QFrame):
    """Floating right-docked drawer rendering live blurred backdrop + tinted glass."""

    def __init__(self, parent: QWidget, backdrop: QWidget, get_cfg: Callable[[], dict]) -> None:
        super().__init__(parent)
        self._canvas = backdrop
        self._get_cfg = get_cfg
        self._anim_glass_active = False
        self._anim_glass_pix: QPixmap | None = None

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        anim_pix = self._anim_glass_pix
        if self._anim_glass_active and anim_pix is not None and not anim_pix.isNull():
            w, h = max(1, self.width()), max(1, self.height())
            dpr = float(anim_pix.devicePixelRatio()) or 1.0
            src = QRect(0, 0, min(anim_pix.width(), int(round(w * dpr))), min(anim_pix.height(), int(round(h * dpr))))
            if src.width() >= 1 and src.height() >= 1:
                p.drawPixmap(QRect(0, 0, w, h), anim_pix, src)
                return
        paint_frosted_glass(
            self,
            p,
            backdrop=self._canvas,
            cfg=self._get_cfg(),
            radius=16.0,
            round_right=False,
            use_cache=True,
        )


class RightDrawerController:
    """Shared controller managing a right-docked animated frosted drawer & top-right toggle pill."""

    def __init__(
        self,
        host: QWidget,
        backdrop: QWidget,
        get_cfg: Callable[[], dict],
        closed_label: str,
        target_width: int = 336,
    ) -> None:
        self.host = host
        self.backdrop = backdrop
        self.get_cfg = get_cfg
        self.closed_label = closed_label
        self.target_width = target_width
        self.drawer_w = 0
        self.open = False
        self._anim: QVariantAnimation | None = None
        self._last_toggle_style_sig: tuple | None = None

        self.drawer = FrostedDrawerFrame(host, backdrop, get_cfg)
        self.drawer.setObjectName("poseDrawer")
        self.drawer.setVisible(False)
        self._drawer_watcher = BackdropRefreshWatcher(self.drawer, backdrop=backdrop)

        self.toggle_btn = QPushButton(closed_label, host)
        self.toggle_btn.setObjectName("dockHandle")
        self.toggle_btn.setFocusPolicy(Qt.NoFocus)
        self.toggle_btn.setCursor(Qt.PointingHandCursor)
        self.toggle_btn.clicked.connect(self.toggle)

    def max_allowed_width(self) -> int:
        return max(220, min(self.target_width, max(220, self.host.width() - 56)))

    def sync_theme(self) -> None:
        cfg = self.get_cfg()
        self._last_toggle_style_sig = None
        clear_frosted_cache(self.drawer)
        self.drawer.setStyleSheet(drawer_surface_style(cfg))
        self.drawer.update()
        self.sync_toggle_style()

    def sync_toggle_style(self) -> None:
        cfg = self.get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        docked = self.open and self.drawer.isVisible() and self.drawer_w > 0
        sig = (is_dark, cfg.get("theme_id", ""), cfg.get("accent", ""), cfg.get("side_bg", ""), docked)
        if sig == self._last_toggle_style_sig:
            return
        self._last_toggle_style_sig = sig
        base_css = frosted_gradient_css(cfg, radius=14, alpha=180)
        fg = cfg.get("fg", "#E2E6F2" if is_dark else "#1C2333")
        accent = cfg.get("accent", "#6EA8FE" if is_dark else "#2B5FD9")
        hover_bg = hex_to_rgba(accent, 0.30 if is_dark else 0.24)
        extra_dock = (
            "border-top-right-radius: 0px; border-bottom-right-radius: 0px; border-right: none;"
            if docked
            else ""
        )
        self.toggle_btn.setStyleSheet(
            f"QPushButton#dockHandle {{ "
            f"{base_css} color: {fg}; {extra_dock} padding: 6px 14px; font-weight: 600; }}"
            f"QPushButton#dockHandle:hover {{ background: {hover_bg}; }}"
        )

    def set_width(self, dw: int) -> None:
        self.drawer_w = max(0, int(dw))
        if self.drawer_w > 0:
            self.drawer.setGeometry(
                max(0, self.host.width() - self.drawer_w), 0, self.drawer_w, self.host.height(),
            )
            self.drawer.raise_()
        else:
            self.drawer.setGeometry(self.host.width(), 0, 0, self.host.height())
        self.reposition()

    def reposition(self) -> None:
        self.toggle_btn.adjustSize()
        bw = max(self.toggle_btn.width(), self.toggle_btn.sizeHint().width())
        dw = self.drawer_w if self.drawer.isVisible() else 0
        if dw > 0:
            x = max(8, self.drawer.x() - bw + 1)
        else:
            x = max(8, self.host.width() - bw - 14)
        self.toggle_btn.move(x, 12)
        self.toggle_btn.raise_()
        self.sync_toggle_style()

    def on_resize(self) -> None:
        if self.open and self.drawer.isVisible():
            self.drawer_w = self.max_allowed_width()
            self.drawer.setGeometry(
                max(0, self.host.width() - self.drawer_w), 0, self.drawer_w, self.host.height(),
            )
            self.drawer.raise_()
        self.reposition()

    def _prepare_drawer_anim_snapshot(self, full_w: int) -> None:
        p_cached = getattr(self.drawer, "_frosted_panel_cache", None)
        if not self.open and p_cached is not None and isinstance(p_cached[1], QPixmap) and not p_cached[1].isNull():
            self.drawer._anim_glass_pix = p_cached[1]
            self.drawer._anim_glass_active = True
            return
        h = max(1, self.host.height())
        dpr = float(self.host.devicePixelRatioF()) if hasattr(self.host, "devicePixelRatioF") else 1.0
        pix = QPixmap(max(1, int(round(full_w * dpr))), max(1, int(round(h * dpr))))
        pix.setDevicePixelRatio(dpr)
        pix.fill(Qt.transparent)
        old_geo = self.drawer.geometry()
        self.drawer.setGeometry(max(0, self.host.width() - full_w), 0, full_w, h)
        gp = QPainter(pix)
        paint_frosted_glass(
            self.drawer,
            gp,
            backdrop=self.backdrop,
            cfg=self.get_cfg(),
            radius=16.0,
            round_right=False,
            use_cache=False,
        )
        gp.end()
        self.drawer.setGeometry(old_geo)
        self.drawer._anim_glass_pix = pix
        self.drawer._anim_glass_active = True

    def _schedule_reposition(self) -> None:
        QTimer.singleShot(
            0,
            self.host,
            lambda wr=weakref.ref(self): (ctrl := wr()) is not None and ctrl.reposition(),
        )

    def toggle(self) -> None:
        self.open = not self.open
        full_w = self.max_allowed_width()
        tw = full_w if self.open else 0
        self.toggle_btn.setText("收起 ▸" if self.open else self.closed_label)
        if self.open:
            self.drawer.setVisible(True)

        if not self.get_cfg().get("animations", True):
            self.drawer._anim_glass_active = False
            self.drawer._anim_glass_pix = None
            self.set_width(tw)
            self.drawer.setVisible(self.open)
            self.reposition()
            self._schedule_reposition()
            return

        if self._anim is not None:
            self._anim.stop()
        self._prepare_drawer_anim_snapshot(full_w)
        anim = QVariantAnimation(self.host)
        anim.setDuration(190)
        anim.setStartValue(self.drawer_w)
        anim.setEndValue(tw)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        anim.valueChanged.connect(lambda val: self.set_width(int(val)))

        def on_done() -> None:
            self.drawer._anim_glass_active = False
            self.drawer._anim_glass_pix = None
            if not self.open:
                self.drawer.setVisible(False)
            else:
                self.drawer.update()
            self.reposition()
            self._schedule_reposition()

        anim.finished.connect(on_done)
        self._anim = anim
        anim.start()


class BackdropRefreshWatcher(QObject):
    """Repaint a frosted overlay only while visible and its backdrop signature changes."""

    def __init__(self, widget: QWidget, backdrop: QWidget | None = None, interval_ms: int = 80) -> None:
        super().__init__(widget)
        self._w_ref = weakref.ref(widget)
        self._bd_ref = weakref.ref(backdrop) if backdrop is not None else None
        self._last_sig: tuple | None = None
        self._timer = QTimer(self)
        self._timer.setInterval(interval_ms)
        self._timer.timeout.connect(self._tick)
        widget.installEventFilter(self)
        if widget.isVisible():
            self._last_sig = self._cur_sig()
            self._timer.start()

    def _cur_sig(self) -> tuple:
        w = self._w_ref()
        if w is None:
            return ()
        bd = self._bd_ref() if self._bd_ref is not None else w.parentWidget()
        return _backdrop_state_sig(bd)

    def _tick(self) -> None:
        w = self._w_ref()
        if w is None or not w.isVisible():
            self._timer.stop()
            return
        if getattr(w, "_anim_glass_active", False) or getattr(w, "_geom_anim_active", False):
            return
        bd = self._bd_ref() if self._bd_ref is not None else w.parentWidget()
        if bd is None or getattr(bd, "_win_anims", None) or getattr(bd, "_bulk_anim_active", False):
            return
        sig = self._cur_sig()
        if sig != self._last_sig:
            self._last_sig = sig
            w.update()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        w = self._w_ref()
        if w is not None and obj is w:
            et = event.type()
            if et == QEvent.Show:
                self._last_sig = self._cur_sig()
                if not self._timer.isActive():
                    self._timer.start()
            elif et in (QEvent.Hide, QEvent.Close, QEvent.Destroy):
                self._timer.stop()
                self._last_sig = None
        return False


def _cfg_animations_enabled(get_cfg: Callable[[], dict] | None, widget: QWidget) -> bool:
    if get_cfg is not None:
        try:
            c = get_cfg()
            if isinstance(c, dict):
                return bool(c.get("animations", True))
        except Exception:  # noqa: BLE001
            pass
    wcfg = getattr(widget, "cfg", None)
    if isinstance(wcfg, dict):
        return bool(wcfg.get("animations", True))
    p = widget.parentWidget()
    while p is not None:
        pcfg = getattr(p, "cfg", None)
        if isinstance(pcfg, dict):
            return bool(pcfg.get("animations", True))
        p = p.parentWidget()
    return True


class DialogOpenAnimator(QObject):
    """Smooth M3 fade-in animation on dialog show when ``cfg['animations']`` is True."""

    def __init__(
        self,
        dialog: QWidget,
        get_cfg: Callable[[], dict] | None = None,
        duration_ms: int = 140,
    ) -> None:
        self._w_ref = weakref.ref(dialog)
        self._get_cfg = get_cfg
        self._duration_ms = max(40, int(duration_ms))
        self._anim: QVariantAnimation | None = None
        self.last_animated = False
        super().__init__(dialog)
        dialog.installEventFilter(self)

    @staticmethod
    def _can_fade() -> bool:
        app = QApplication.instance()
        return app is not None and app.platformName().lower() != "offscreen"

    def _on_val(self, val) -> None:
        w = self._w_ref()
        if w is not None:
            w.setWindowOpacity(float(val))

    def _on_done(self) -> None:
        w = self._w_ref()
        if w is not None:
            w.setWindowOpacity(1.0)

    def _stop_and_restore(self) -> None:
        anim = getattr(self, "_anim", None)
        if anim is not None:
            anim.stop()
            self._anim = None
        w = self._w_ref()
        if w is not None and self._can_fade() and w.windowOpacity() != 1.0:
            w.setWindowOpacity(1.0)

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        w = self._w_ref()
        if w is None or obj is not w:
            return False
        et = event.type()
        if et == QEvent.Show:
            if event.spontaneous():
                return False
            if not _cfg_animations_enabled(self._get_cfg, w):
                self.last_animated = False
                self._stop_and_restore()
                return False
            if self._anim is not None:
                self._anim.stop()
            can_fade = self._can_fade()
            if can_fade:
                w.setWindowOpacity(0.18)
            anim = QVariantAnimation(w)
            anim.setDuration(self._duration_ms)
            anim.setStartValue(0.18)
            anim.setEndValue(1.0)
            anim.setEasingCurve(QEasingCurve.OutCubic)
            if can_fade:
                anim.valueChanged.connect(self._on_val)
                anim.finished.connect(self._on_done)
            self._anim = anim
            self.last_animated = True
            anim.start()
        elif et in (QEvent.Hide, QEvent.Close, QEvent.Destroy):
            self._stop_and_restore()
        return False
