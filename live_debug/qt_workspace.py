"""Desktop-style free-floating, 8-way resizable, edge/top-snapping workspace container."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QObject,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .qt_theme import clear_frosted_cache, hex_to_rgba, paint_desktop_backdrop, paint_frosted_glass


SNAP_ZONES = ("full", "left", "right", "top", "bottom", "tl", "tr", "bl", "br")


def snap_zone_rect(zone: str, bounds: QRect, gap: int = 4) -> QRect:
    """Compute target workspace geometry for a snap zone identifier."""
    x0, y0, w, h = bounds.x(), bounds.y(), max(100, bounds.width()), max(100, bounds.height())
    hw = w // 2
    hh = h // 2
    hg = gap // 2
    if zone == "full":
        return QRect(x0, y0, w, h)
    if zone == "left":
        return QRect(x0, y0, hw - hg, h)
    if zone == "right":
        return QRect(x0 + hw + hg, y0, w - hw - hg, h)
    if zone == "top":
        return QRect(x0, y0, w, hh - hg)
    if zone == "bottom":
        return QRect(x0, y0 + hh + hg, w, h - hh - hg)
    if zone == "tl":
        return QRect(x0, y0, hw - hg, hh - hg)
    if zone == "tr":
        return QRect(x0 + hw + hg, y0, w - hw - hg, hh - hg)
    if zone == "bl":
        return QRect(x0, y0 + hh + hg, hw - hg, h - hh - hg)
    if zone == "br":
        return QRect(x0 + hw + hg, y0 + hh + hg, w - hw - hg, h - hh - hg)
    return QRect(bounds)


class _SnapPreviewOverlay(QWidget):
    """Translucent ghost rectangle showing target snap zone while dragging a sub-window."""

    def __init__(self, parent: QWidget, get_cfg: Callable[[], dict]) -> None:
        super().__init__(parent)
        self._get_cfg = get_cfg
        self._preview_rect: QRect | None = None
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.setAutoFillBackground(False)
        self.setVisible(False)

    def set_preview(self, rect: QRect | None) -> bool:
        """Update snap preview geometry cleanly; return True when visibility/rect changed."""
        target = QRect(rect) if (rect is not None and not rect.isEmpty()) else None
        want_vis = target is not None
        if target == self._preview_rect and self.isVisible() == want_vis:
            return False
        old_geo = QRect(self.geometry()) if self.isVisible() else None
        self._preview_rect = target
        parent = self.parentWidget()
        if target is not None:
            if self.geometry() != target:
                self.setGeometry(target)
            if not self.isVisible():
                self.setVisible(True)
            self.update()
            if parent is not None:
                if old_geo is not None and not old_geo.isEmpty():
                    parent.update(old_geo.adjusted(-6, -6, 6, 6))
                parent.update(target.adjusted(-6, -6, 6, 6))
        else:
            if self.isVisible():
                self.setVisible(False)
            if parent is not None and old_geo is not None and not old_geo.isEmpty():
                parent.update(old_geo.adjusted(-6, -6, 6, 6))
        return True

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._preview_rect is None or self._preview_rect.isEmpty():
            return
        cfg = self._get_cfg()
        accent = QColor(cfg.get("accent", "#8AB4F8"))
        fill = QColor(accent)
        fill.setAlpha(38)
        edge = QColor(accent)
        edge.setAlpha(210)
        p = QPainter(self)
        if event is not None and not event.region().isEmpty():
            p.setClipRegion(event.region())
        p.setRenderHint(QPainter.Antialiasing, True)
        r = QRectF(self.rect()).adjusted(3.0, 3.0, -3.0, -3.0)
        p.setBrush(fill)
        p.setPen(QPen(edge, 2.0))
        p.drawRoundedRect(r, 12.0, 12.0)


class _TopSnapBar(QFrame):
    """Win11-style floating top snap layout bar for full / halves / quarters."""

    BAR_W = 368
    BAR_H = 68

    def __init__(self, parent: QWidget, get_cfg: Callable[[], dict]) -> None:
        super().__init__(parent)
        self._get_cfg = get_cfg
        self._hover_zone: str | None = None
        self._reveal: float = 1.0
        self._slot_rects: list[tuple[str, QRectF]] = []
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.setAutoFillBackground(False)
        self.setVisible(False)
        self.resize(self.BAR_W, self.BAR_H)
        self._build_slots()

    def set_reveal(self, val: float) -> None:
        v = max(0.0, min(1.0, float(val)))
        if abs(v - self._reveal) > 1e-3:
            self._reveal = v
            self.update()

    def _build_slots(self) -> None:
        # 4 layout groups horizontally inside BAR_W x BAR_H
        pad_x, pad_y = 12.0, 10.0
        gw, gh = 78.0, 48.0
        gap_g = 10.0
        ig = 3.0
        slots: list[tuple[str, QRectF]] = []

        # Group 0: Full 1/1
        gx0 = pad_x
        slots.append(("full", QRectF(gx0, pad_y, gw, gh)))

        # Group 1: Left / Right 1/2
        gx1 = gx0 + gw + gap_g
        hw = (gw - ig) / 2.0
        slots.append(("left", QRectF(gx1, pad_y, hw, gh)))
        slots.append(("right", QRectF(gx1 + hw + ig, pad_y, hw, gh)))

        # Group 2: Top / Bottom 1/2
        gx2 = gx1 + gw + gap_g
        hh = (gh - ig) / 2.0
        slots.append(("top", QRectF(gx2, pad_y, gw, hh)))
        slots.append(("bottom", QRectF(gx2, pad_y + hh + ig, gw, hh)))

        # Group 3: 4 Quadrants 1/4
        gx3 = gx2 + gw + gap_g
        slots.append(("tl", QRectF(gx3, pad_y, hw, hh)))
        slots.append(("tr", QRectF(gx3 + hw + ig, pad_y, hw, hh)))
        slots.append(("bl", QRectF(gx3, pad_y + hh + ig, hw, hh)))
        slots.append(("br", QRectF(gx3 + hw + ig, pad_y + hh + ig, hw, hh)))
        self._slot_rects = slots

    def zone_at(self, stage_pos: QPoint) -> str | None:
        local = stage_pos - self.pos()
        if not QRect(0, 0, self.width(), self.height()).contains(local):
            return None
        pt = QRectF(local.x(), local.y(), 1.0, 1.0)
        for zone, rect in self._slot_rects:
            if rect.adjusted(-2.0, -2.0, 2.0, 2.0).intersects(pt):
                return zone
        return None

    def set_hover_zone(self, zone: str | None) -> None:
        if zone != self._hover_zone:
            self._hover_zone = zone
            self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if self._reveal <= 0.01:
            return
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        p = QPainter(self)
        if self._reveal < 0.999:
            p.setOpacity(self._reveal)
        paint_frosted_glass(self, p, None, cfg, radius=14.0, popup=True)
        accent = QColor(cfg.get("accent", "#8AB4F8" if is_dark else "#2B5BB5"))
        muted = QColor(cfg.get("btn_bg", "#2C3449" if is_dark else "#CFD6E6"))
        muted.setAlpha(215)
        border = QColor(cfg.get("border", "#55617D" if is_dark else "#95A2BC"))

        p.setRenderHint(QPainter.Antialiasing, True)
        for zone, rect in self._slot_rects:
            hot = (zone == self._hover_zone)
            col = QColor(accent) if hot else QColor(muted)
            if hot:
                col.setAlpha(215)
            p.setBrush(col)
            p.setPen(QPen(accent if hot else border, 1.4 if hot else 1.0))
            p.drawRoundedRect(rect, 4.0, 4.0)


class _RaiseHook(QObject):
    """Lightweight event filter propagating clicks inside child widgets to raise sub-window."""

    def __init__(self, subwin: "WorkspaceSubWindow") -> None:
        super().__init__(subwin)
        self._subwin = subwin

    def eventFilter(self, _obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.MouseButtonPress:
            self._subwin.request_focus()
        return False


class _SubWindowTitleBar(QFrame):
    """Slim M3 sub-window title bar supporting drag-move, double-click maximize & window buttons."""

    def __init__(self, subwin: "WorkspaceSubWindow", icon_txt: str, title: str) -> None:
        super().__init__(subwin)
        self._subwin = subwin
        self.setFixedHeight(30)
        self.setCursor(Qt.OpenHandCursor)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(10, 2, 6, 2)
        lay.setSpacing(6)

        self.badge_lbl = QLabel(icon_txt)
        self.badge_lbl.setStyleSheet("font-size: 9pt; font-weight: 700; padding: 1px 6px; border-radius: 6px;")
        lay.addWidget(self.badge_lbl)

        self.title_lbl = QLabel(title)
        self.title_lbl.setStyleSheet("font-size: 9.5pt; font-weight: 600;")
        lay.addWidget(self.title_lbl, 1)

        self.min_btn = QPushButton("—")
        self.max_btn = QPushButton("□")
        self.close_btn = QPushButton("✕")
        for btn, tip in (
            (self.min_btn, "最小化"),
            (self.max_btn, "最大化 / 还原"),
            (self.close_btn, "关闭窗口"),
        ):
            btn.setObjectName("ghost")
            btn.setFixedSize(22, 22)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip(tip)
            btn.setStyleSheet("padding: 0px; font-size: 9pt; border-radius: 7px;")
            lay.addWidget(btn)

        self.min_btn.clicked.connect(self._subwin.request_minimize)
        self.max_btn.clicked.connect(self._subwin.request_toggle_maximize)
        self.close_btn.clicked.connect(self._subwin.request_close)

        self._press_global: QPoint | None = None
        self._drag_origin: QPoint | None = None
        self._moving = False

    def set_title(self, text: str) -> None:
        self.title_lbl.setText(text)

    def sync_maximize_icon(self, is_full: bool) -> None:
        self.max_btn.setText("❐" if is_full else "□")

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._subwin.request_toggle_maximize()
            event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._subwin.stage._stop_anim(self._subwin.win_id)
            self._subwin.request_focus()
            self._press_global = event.globalPosition().toPoint()
            self._drag_origin = self._subwin.pos()
            self._moving = False
            self.setCursor(Qt.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None and self._drag_origin is not None:
            gpos = event.globalPosition().toPoint()
            delta = gpos - self._press_global
            if not self._moving and delta.manhattanLength() >= 4:
                self._moving = True
                if self._subwin.snap_zone is not None:
                    # Detach cleanly from snapped layout back into floating size anchored at cursor
                    ratio = max(0.15, min(0.85, event.position().x() / max(1, self.width())))
                    restored = self._subwin.detach_from_snap(gpos, ratio)
                    self._drag_origin = restored
                    self._press_global = gpos
                    delta = QPoint(0, 0)
            if self._moving:
                stage = self._subwin.stage
                new_pos = self._drag_origin + delta
                max_x = max(0, stage.width() - 80)
                max_y = max(0, stage.height() - 32)
                new_pos = QPoint(max(-self._subwin.width() + 80, min(max_x, new_pos.x())),
                                 max(0, min(max_y, new_pos.y())))
                self._subwin.move(new_pos)
                self._subwin._float_rect = self._subwin.geometry()
                stage._on_window_drag_move(self._subwin, stage.mapFromGlobal(gpos))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None:
            was_moving = self._moving
            gpos = event.globalPosition().toPoint()
            self._press_global = None
            self._drag_origin = None
            self._moving = False
            self.setCursor(Qt.OpenHandCursor)
            if was_moving:
                stage = self._subwin.stage
                stage._on_window_drag_end(self._subwin, stage.mapFromGlobal(gpos))
            event.accept()
            return
        super().mouseReleaseEvent(event)


class WorkspaceSubWindow(QFrame):
    """Draggable & 8-way resizable M3 sub-window frame wrapping a LiveDebug component view."""

    EDGE = 6
    MIN_W = 320
    MIN_H = 220
    _SHADOW_PAD = (-6, -4, 6, 10)

    def __init__(
        self,
        stage: "WorkspaceStage",
        win_id: str,
        kind: str,
        short_tag: str,
        title: str,
        content: QWidget,
        get_cfg: Callable[[], dict],
    ) -> None:
        super().__init__(stage)
        self.stage = stage
        self.win_id = win_id
        self.kind = kind
        self.short_tag = short_tag
        self.title = title
        self.content = content
        self._get_cfg = get_cfg

        self.snap_zone: str | None = None
        self.minimized = False
        self._pre_min_snap: str | None = None
        self._float_rect = QRect(40, 30, 760, 500)
        self._active = False
        self._resize_edges = ""
        self._resize_gstart: QPoint | None = None
        self._resize_rstart: QRect | None = None
        self._last_shadow_rect: QRect | None = None
        self._geom_anim_active = False

        self.setObjectName("workspaceSubWin")
        self.setMouseTracking(True)

        outer = QVBoxLayout(self)
        # 5px grip margins along left/right/bottom allow 8-way resizing without fighting canvas drags
        outer.setContentsMargins(5, 3, 5, 5)
        outer.setSpacing(0)

        self.title_bar = _SubWindowTitleBar(self, short_tag, title)
        outer.addWidget(self.title_bar)

        self.content_wrap = QWidget(self)
        c_lay = QVBoxLayout(self.content_wrap)
        c_lay.setContentsMargins(0, 0, 0, 0)
        c_lay.setSpacing(0)
        c_lay.addWidget(content)
        outer.addWidget(self.content_wrap, 1)

        self._raise_hook = _RaiseHook(self)
        self._install_raise_hooks(self.content_wrap)
        self.apply_theme()

    def _install_raise_hooks(self, root: QWidget) -> None:
        root.installEventFilter(self._raise_hook)
        for child in root.findChildren(QWidget):
            child.installEventFilter(self._raise_hook)

    def refresh_raise_hooks(self) -> None:
        self._install_raise_hooks(self.content_wrap)

    def set_title(self, text: str) -> None:
        self.title = text
        self.title_bar.set_title(text)

    def set_active(self, active: bool) -> None:
        if active != self._active:
            self._active = active
            self.apply_theme()

    def apply_theme(self) -> None:
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        bg = cfg.get("head_bg", "#191E2B" if is_dark else "#D5DBE8")
        win_op = max(40, min(100, int(cfg.get("bg_win_opacity", 100))))
        bg_css = bg if win_op >= 100 else hex_to_rgba(bg, max(40, int(round(win_op * 2.55))))
        accent = cfg.get("accent", "#8AB4F8" if is_dark else "#2B5BB5")
        border = hex_to_rgba(accent, 210 if self._active else 72) if self._active else cfg.get("border", "#3E4761")
        bw = "1.5px" if self._active else "1px"
        rad = "0px" if self.snap_zone == "full" else "12px"
        # Shell frame has transparent title bar & grip margins; keep non-opaque so vacated overlays always erase cleanly.
        self.setAttribute(Qt.WA_OpaquePaintEvent, False)
        self.setStyleSheet(
            f"QFrame#workspaceSubWin {{ background-color: {bg_css}; border: {bw} solid {border}; border-radius: {rad}; }}"
        )
        badge_bg = hex_to_rgba(accent, 42 if is_dark else 36)
        self.title_bar.badge_lbl.setStyleSheet(
            f"font-size: 8.5pt; font-weight: 700; padding: 1px 7px; border-radius: 6px; "
            f"color: {accent}; background-color: {badge_bg};"
        )
        fg = cfg.get("fg", "#E6EAF4" if is_dark else "#181C26")
        self.title_bar.title_lbl.setStyleSheet(f"font-size: 9.5pt; font-weight: 600; color: {fg};")
        self._invalidate_stage_shadow()

    def _shadow_bounds(self) -> QRect | None:
        """Return padded stage-relative outer drop-shadow rect, or None when no shadow is painted."""
        if self.minimized or not self.isVisible() or self.snap_zone == "full":
            return None
        return self.geometry().adjusted(*self._SHADOW_PAD)

    def _invalidate_stage_shadow(self, extra_rect: QRect | None = None) -> None:
        """Invalidate previous and current shadow regions on WorkspaceStage to prevent drag/resize trails."""
        stage = getattr(self, "stage", None)
        if stage is None:
            return
        prev = self._last_shadow_rect
        cur = self._shadow_bounds()
        for rect in (prev, extra_rect, cur):
            if rect is not None and not rect.isEmpty():
                stage.update(rect)
        self._last_shadow_rect = QRect(cur) if cur is not None else None

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        extra = (
            QRect(event.oldPos(), self.size()).adjusted(*self._SHADOW_PAD)
            if self.isVisible() and not self.minimized
            else None
        )
        self._invalidate_stage_shadow(extra)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        old_sz = event.oldSize()
        extra = (
            QRect(self.pos(), old_sz).adjusted(*self._SHADOW_PAD)
            if old_sz.isValid() and self.isVisible() and not self.minimized
            else None
        )
        self._invalidate_stage_shadow(extra)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._invalidate_stage_shadow()

    def hideEvent(self, event) -> None:  # noqa: N802
        super().hideEvent(event)
        self._invalidate_stage_shadow()

    def request_focus(self) -> None:
        self.stage.focus_window(self.win_id)

    def request_minimize(self) -> None:
        self.stage.minimize_window(self.win_id)

    def request_toggle_maximize(self) -> None:
        if self.snap_zone == "full":
            self.stage.restore_window(self.win_id)
        else:
            self.stage.snap_window(self.win_id, "full")

    def request_close(self) -> None:
        self.stage.close_window(self.win_id)

    def detach_from_snap(self, global_cursor: QPoint, title_ratio_x: float) -> QPoint:
        """Restore pre-snap floating dimensions centered horizontally around cursor."""
        self.snap_zone = None
        self.title_bar.sync_maximize_icon(False)
        rw = max(self.MIN_W, self._float_rect.width())
        rh = max(self.MIN_H, self._float_rect.height())
        stage_pt = self.stage.mapFromGlobal(global_cursor)
        nx = max(0, min(max(0, self.stage.width() - rw), int(stage_pt.x() - rw * title_ratio_x)))
        ny = max(0, int(stage_pt.y() - self.title_bar.height() // 2))
        self.setGeometry(nx, ny, rw, rh)
        self.apply_theme()
        self.stage._restack_overlays()
        self.stage.update()
        self.stage.windows_changed.emit()
        return QPoint(nx, ny)

    def _hit_edges(self, pos: QPoint) -> str:
        if self.snap_zone == "full":
            return ""
        x, y, w, h = pos.x(), pos.y(), self.width(), self.height()
        m = self.EDGE
        edges = ""
        if y <= m:
            edges += "n"
        elif y >= h - m:
            edges += "s"
        if x <= m:
            edges += "w"
        elif x >= w - m:
            edges += "e"
        return edges

    @staticmethod
    def _cursor_for_edges(edges: str) -> Qt.CursorShape:
        if edges in ("nw", "se"):
            return Qt.SizeFDiagCursor
        if edges in ("ne", "sw"):
            return Qt.SizeBDiagCursor
        if edges in ("n", "s"):
            return Qt.SizeVerCursor
        if edges in ("w", "e"):
            return Qt.SizeHorCursor
        return Qt.ArrowCursor

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.stage._stop_anim(self.win_id)
        self.request_focus()
        if event.button() == Qt.LeftButton:
            edges = self._hit_edges(event.position().toPoint())
            if edges:
                self._resize_edges = edges
                self._resize_gstart = event.globalPosition().toPoint()
                self._resize_rstart = self.geometry()
                self.snap_zone = None
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._resize_edges and self._resize_gstart is not None and self._resize_rstart is not None:
            delta = event.globalPosition().toPoint() - self._resize_gstart
            r = QRect(self._resize_rstart)
            sw = max(self.MIN_W, self.stage.width())
            sh = max(self.MIN_H, self.stage.height())
            if "w" in self._resize_edges:
                nx = max(0, min(r.right() - self.MIN_W + 1, r.x() + delta.x()))
                r.setLeft(nx)
            if "e" in self._resize_edges:
                nr = min(sw - 1, max(r.left() + self.MIN_W - 1, r.right() + delta.x()))
                r.setRight(nr)
            if "n" in self._resize_edges:
                ny = max(0, min(r.bottom() - self.MIN_H + 1, r.y() + delta.y()))
                r.setTop(ny)
            if "s" in self._resize_edges:
                nb = min(sh - 1, max(r.top() + self.MIN_H - 1, r.bottom() + delta.y()))
                r.setBottom(nb)
            self.setGeometry(r)
            self._float_rect = QRect(r)
            event.accept()
            return

        edges = self._hit_edges(event.position().toPoint())
        if edges:
            self.setCursor(self._cursor_for_edges(edges))
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._resize_edges:
            self._resize_edges = ""
            self._resize_gstart = None
            self._resize_rstart = None
            self.unsetCursor()
            c = getattr(self.content, "canvas", None)
            if c is not None:
                c.update()
            self.stage.windows_changed.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, _event) -> None:  # noqa: N802
        if not self._resize_edges:
            self.unsetCursor()


class WorkspaceStage(QWidget):
    """Desktop multi-window stage hosting floating/snapped component windows + HUD overlay."""

    windows_changed = Signal()

    def __init__(self, get_cfg: Callable[[], dict]) -> None:
        super().__init__()
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAutoFillBackground(False)
        self._get_cfg = get_cfg
        self.windows: list[WorkspaceSubWindow] = []
        self._z_order: list[str] = []
        self._active_id: str | None = None
        self.hud = None
        self._desktop_pix: QPixmap | None = None
        self._desktop_pix_gen: int = 0

        self._snap_preview = _SnapPreviewOverlay(self, get_cfg)
        self._top_snap_bar = _TopSnapBar(self, get_cfg)
        self._active_snap_target: str | None = None
        self._win_anims: dict[str, QPropertyAnimation] = {}
        self._closing_ids: set[str] = set()
        self._bar_anim: QVariantAnimation | None = None
        self._bar_shown = False
        self._bulk_anim_active = False

    def _anims_enabled(self) -> bool:
        return bool(self._get_cfg().get("animations", True))

    def _stop_anim(self, win_id: str) -> None:
        anim = self._win_anims.pop(win_id, None)
        sub = self.find_window(win_id)
        if sub is not None:
            sub._geom_anim_active = False
        if anim is not None:
            anim.stop()
            anim.deleteLater()

    def _animate_geometry(
        self,
        sub: WorkspaceSubWindow,
        start_rect: QRect,
        end_rect: QRect,
        duration_ms: int = 180,
        curve: QEasingCurve.Type = QEasingCurve.OutCubic,
        on_done=None,
    ) -> None:
        self._stop_anim(sub.win_id)
        if not self._anims_enabled() or start_rect == end_rect:
            sub._geom_anim_active = False
            sub.setGeometry(end_rect)
            if callable(on_done):
                on_done()
            return
        sub._geom_anim_active = True
        sub.setGeometry(start_rect)
        anim = QPropertyAnimation(sub, b"geometry", self)
        anim.setDuration(duration_ms)
        anim.setStartValue(start_rect)
        anim.setEndValue(end_rect)
        anim.setEasingCurve(curve)

        def _finish() -> None:
            cur = self._win_anims.get(sub.win_id)
            if cur is anim:
                self._win_anims.pop(sub.win_id, None)
            sub._geom_anim_active = False
            anim.deleteLater()
            if callable(on_done):
                on_done()
            canvas = getattr(sub.content, "canvas", None)
            if canvas is not None:
                canvas.update()
            sub.update()

        anim.finished.connect(_finish)
        self._win_anims[sub.win_id] = anim
        anim.start()

    def clear_all_windows(self) -> None:
        """Immediately clean up and destroy all open component sub-windows."""
        self._closing_ids.clear()
        for wid in list(self._win_anims):
            self._stop_anim(wid)
        for sub in list(self.windows):
            cleanup_fn = getattr(sub.content, "cleanup", None)
            if callable(cleanup_fn):
                try:
                    cleanup_fn()
                except Exception:  # noqa: BLE001
                    pass
            sub.hide()
            sub.deleteLater()
        self.windows.clear()
        self._z_order.clear()
        self._active_id = None
        self._restack_overlays()
        self.update()
        self.windows_changed.emit()

    def active_window(self) -> WorkspaceSubWindow | None:
        if self._active_id is None:
            return None
        return self.find_window(self._active_id)

    def visible_windows(self) -> list[WorkspaceSubWindow]:
        """Return non-minimized windows that are not completely covered by a higher-z opaque window."""
        by_id = {w.win_id: w for w in self.windows}
        opaque = int(self._get_cfg().get("bg_win_opacity", 100)) >= 100
        if not opaque:
            return [w for w in self.windows if not w.minimized]
        out: list[WorkspaceSubWindow] = []
        cover_rects: list[QRect] = []
        for wid in reversed(self._z_order):
            w = by_id.get(wid)
            if w is None or w.minimized:
                continue
            r = w.geometry()
            if not r.isEmpty() and any(cr.contains(r) for cr in cover_rects):
                continue
            out.append(w)
            if not r.isEmpty() and w.snap_zone == "full":
                cover_rects.append(r)
        for w in self.windows:
            if not w.minimized and w not in out:
                r = w.geometry()
                if r.isEmpty() or not any(cr.contains(r) for cr in cover_rects):
                    out.append(w)
        out.reverse()
        return out

    def find_window(self, win_id: str) -> WorkspaceSubWindow | None:
        for w in self.windows:
            if w.win_id == win_id:
                return w
        return None

    def desktop_backdrop_pixmap(self) -> QPixmap | None:
        return self._desktop_pix

    def currentWidget(self) -> QWidget | None:
        """Backdrop helper: return content widget only when one visible window covers full stage."""
        vis = [w for w in self.windows if not w.minimized and w.isVisible()]
        if len(vis) == 1 and vis[0].geometry() == self.rect():
            return vis[0].content
        return None

    def backdrop_sig(self, _t_bucket: int = 0) -> tuple:
        cfg = self._get_cfg()
        bg_sig = (
            str(cfg.get("theme", "dark")),
            str(cfg.get("theme_id", "")),
            str(cfg.get("win_bg", "")),
            str(cfg.get("head_bg", "")),
            str(cfg.get("accent", "")),
            self._desktop_pix_gen,
            str(cfg.get("bg_image_path", "") or ""),
            str(cfg.get("bg_fit", "cover") or "cover"),
            int(cfg.get("bg_blur", 0)),
            int(cfg.get("bg_opacity", 85)),
            int(cfg.get("bg_dim", 25)),
            int(cfg.get("bg_win_opacity", 100)),
        )
        vis = [w for w in self.windows if not w.minimized and w.isVisible()]
        layout_sigs = []
        anim_sigs = []
        for w in vis:
            c = getattr(w.content, "canvas", None)
            cgen = getattr(c, "_paint_gen", 0) if c is not None else 0
            drw = getattr(w.content, "drawer", None)
            dvis = (drw.x(), drw.width()) if (drw is not None and drw.isVisible()) else (-1, 0)
            layout_sigs.append((w.win_id, w.x(), w.y(), w.width(), w.height(), w.snap_zone, dvis))
            anim_sigs.append((w.win_id, cgen))
        return ("__split__", ((tuple(layout_sigs), self._active_id, bg_sig), tuple(anim_sigs)))

    def _next_cascade_rect(self) -> QRect:
        n = len(self.windows)
        off = (n % 6) * 28
        w = max(460, min(920, int(self.width() * 0.62) if self.width() > 200 else 760))
        h = max(320, min(640, int(self.height() * 0.72) if self.height() > 200 else 500))
        x = min(max(16, (self.width() - w) // 2 + off - 40), max(16, self.width() - w - 12))
        y = min(max(16, 20 + off), max(16, self.height() - h - 12))
        return QRect(x, y, w, h)

    def add_subwindow(
        self,
        win_id: str,
        kind: str,
        short_tag: str,
        title: str,
        content: QWidget,
        snap_zone: str | None = None,
        float_rect: QRect | None = None,
        minimized: bool = False,
        animate: bool = True,
    ) -> WorkspaceSubWindow:
        sub = WorkspaceSubWindow(self, win_id, kind, short_tag, title, content, self._get_cfg)
        rect = QRect(float_rect) if float_rect is not None else self._next_cascade_rect()
        sub._float_rect = rect
        if snap_zone in SNAP_ZONES:
            sub.snap_zone = snap_zone
            sub.title_bar.sync_maximize_icon(snap_zone == "full")
            target_rect = snap_zone_rect(snap_zone, self.rect())
        else:
            target_rect = rect
        sub.minimized = bool(minimized)
        sub.setVisible(not sub.minimized)
        sub.apply_theme()

        self.windows.append(sub)
        self._z_order.append(win_id)
        if not sub.minimized:
            self.focus_window(win_id)
            if animate and snap_zone != "full" and self._anims_enabled():
                dx = max(14, int(target_rect.width() * 0.04))
                dy = max(12, int(target_rect.height() * 0.04))
                start_r = QRect(
                    target_rect.x() + dx,
                    target_rect.y() + dy + 12,
                    max(WorkspaceSubWindow.MIN_W, target_rect.width() - dx * 2),
                    max(WorkspaceSubWindow.MIN_H, target_rect.height() - dy * 2),
                )
                self._animate_geometry(sub, start_r, target_rect, duration_ms=190)
            else:
                sub.setGeometry(target_rect)
        else:
            sub.setGeometry(target_rect)
            self._restack_overlays()
            self.windows_changed.emit()
        return sub

    def focus_window(self, win_id: str) -> None:
        sub = self.find_window(win_id)
        if sub is None or win_id in self._closing_ids:
            return
        was_min = sub.minimized
        if was_min:
            sub.minimized = False
            end_r = (
                snap_zone_rect(sub.snap_zone, self.rect())
                if sub.snap_zone in SNAP_ZONES
                else self._clamp_rect(QRect(sub._float_rect))
            )
            sub.setVisible(True)
            start_r = QRect(
                end_r.x() + max(0, end_r.width() // 4),
                max(0, end_r.y() - 18),
                max(180, end_r.width() // 2),
                max(80, end_r.height() // 3),
            )
            self._animate_geometry(sub, start_r, end_r, duration_ms=175)
        if win_id in self._z_order:
            self._z_order.remove(win_id)
        self._z_order.append(win_id)
        self._active_id = win_id
        for w in self.windows:
            w.set_active(w.win_id == win_id)
        self._restack_overlays()
        self.windows_changed.emit()

    def minimize_window(self, win_id: str) -> None:
        sub = self.find_window(win_id)
        if sub is None or sub.minimized:
            return
        cur_r = QRect(sub.geometry())
        if sub.snap_zone is None:
            sub._float_rect = cur_r
        sub.minimized = True
        sub._invalidate_stage_shadow()
        if self._active_id == win_id:
            next_id = next((wid for wid in reversed(self._z_order)
                            if wid != win_id and not self.find_window(wid).minimized), None)
            self._active_id = next_id
            for w in self.windows:
                w.set_active(w.win_id == self._active_id)
        self._restack_overlays()
        self.windows_changed.emit()

        if self._anims_enabled() and sub.isVisible():
            end_r = QRect(
                cur_r.x() + max(0, cur_r.width() // 4),
                0,
                max(160, cur_r.width() // 2),
                48,
            )

            def _hide_after() -> None:
                if sub.minimized:
                    sub.setVisible(False)
                    sub.setGeometry(cur_r)

            self._animate_geometry(sub, cur_r, end_r, duration_ms=150, curve=QEasingCurve.InCubic, on_done=_hide_after)
        else:
            sub.setVisible(False)

    def toggle_taskbar_window(self, win_id: str) -> None:
        sub = self.find_window(win_id)
        if sub is None:
            return
        if sub.minimized or self._active_id != win_id:
            self.focus_window(win_id)
        elif len([w for w in self.windows if not w.minimized]) > 1:
            self.minimize_window(win_id)
        else:
            self.focus_window(win_id)

    def snap_window(self, win_id: str, zone: str) -> None:
        sub = self.find_window(win_id)
        if sub is None or zone not in SNAP_ZONES:
            return
        start_r = QRect(sub.geometry())
        if sub.snap_zone is None and not sub.minimized:
            sub._float_rect = start_r
        sub.snap_zone = zone
        sub.title_bar.sync_maximize_icon(zone == "full")
        end_r = snap_zone_rect(zone, self.rect())
        if sub.minimized:
            sub.minimized = False
            sub.setVisible(True)
            start_r = QRect(end_r.x(), max(0, end_r.y() - 16), end_r.width(), max(120, end_r.height() // 2))
        self.focus_window(win_id)
        sub.apply_theme()
        self._animate_geometry(sub, start_r, end_r, duration_ms=175)

    def restore_window(self, win_id: str, float_rect: QRect | None = None) -> None:
        sub = self.find_window(win_id)
        if sub is None:
            return
        start_r = QRect(sub.geometry())
        if float_rect is not None:
            sub._float_rect = QRect(float_rect)
        sub.snap_zone = None
        sub.title_bar.sync_maximize_icon(False)
        r = QRect(sub._float_rect)
        if r.width() < sub.MIN_W or r.height() < sub.MIN_H:
            r = self._next_cascade_rect()
        end_r = self._clamp_rect(r)
        if sub.minimized:
            sub.minimized = False
            sub.setVisible(True)
        self.focus_window(win_id)
        sub.apply_theme()
        self._animate_geometry(sub, start_r, end_r, duration_ms=175)

    def close_window(self, win_id: str) -> None:
        sub = self.find_window(win_id)
        if sub is None or win_id in self._closing_ids:
            return
        self._closing_ids.add(win_id)
        self._stop_anim(win_id)

        def _finalize_close() -> None:
            self._closing_ids.discard(win_id)
            if sub not in self.windows:
                return
            cleanup_fn = getattr(sub.content, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn()
            self.windows.remove(sub)
            if win_id in self._z_order:
                self._z_order.remove(win_id)
            sub.hide()
            sub.deleteLater()
            if self._active_id == win_id:
                next_id = next((wid for wid in reversed(self._z_order)
                                if (w := self.find_window(wid)) is not None and not w.minimized), None)
                self._active_id = next_id
                for w in self.windows:
                    w.set_active(w.win_id == self._active_id)
            self._restack_overlays()
            self.windows_changed.emit()

        if self._anims_enabled() and sub.isVisible() and not sub.minimized:
            cur_r = QRect(sub.geometry())
            dx = max(12, int(cur_r.width() * 0.05))
            dy = max(10, int(cur_r.height() * 0.05))
            end_r = QRect(
                cur_r.x() + dx,
                cur_r.y() + dy + 10,
                max(120, cur_r.width() - dx * 2),
                max(80, cur_r.height() - dy * 2),
            )
            self._animate_geometry(sub, cur_r, end_r, duration_ms=125, curve=QEasingCurve.InCubic, on_done=_finalize_close)
        else:
            _finalize_close()

    def _detect_edge_zone(self, pt: QPoint) -> str | None:
        w, h = self.width(), self.height()
        if w < 120 or h < 120:
            return None
        c = 34  # Corner threshold
        e = 22  # Side/top edge threshold
        if pt.y() <= c and pt.x() <= c:
            return "tl"
        if pt.y() <= c and pt.x() >= w - c:
            return "tr"
        if pt.y() >= h - c and pt.x() <= c:
            return "bl"
        if pt.y() >= h - c and pt.x() >= w - c:
            return "br"
        if pt.x() <= e:
            return "left"
        if pt.x() >= w - e:
            return "right"
        if pt.y() <= e:
            return "full"
        return None

    def _set_top_snap_bar_visible(self, visible: bool) -> bool:
        bar_w = self._top_snap_bar.BAR_W
        bx = max(8, (self.width() - bar_w) // 2)
        if visible == self._bar_shown:
            if visible and self._top_snap_bar.pos() != QPoint(bx, 8):
                old_r = QRect(self._top_snap_bar.geometry())
                self._top_snap_bar.move(bx, 8)
                self.update(old_r.adjusted(-6, -6, 6, 6))
            return False
        self._bar_shown = visible
        if self._bar_anim is not None:
            self._bar_anim.stop()
            self._bar_anim.deleteLater()
            self._bar_anim = None
        if visible:
            self._top_snap_bar.move(bx, 8)
            self._top_snap_bar.setVisible(True)
            self._top_snap_bar.raise_()
            if self._anims_enabled():
                self._top_snap_bar.set_reveal(0.05)
                anim = QVariantAnimation(self)
                anim.setDuration(110)
                anim.setStartValue(0.05)
                anim.setEndValue(1.0)
                anim.setEasingCurve(QEasingCurve.OutCubic)
                anim.valueChanged.connect(lambda v: self._top_snap_bar.set_reveal(float(v)))
                anim.finished.connect(lambda a=anim: self._cleanup_bar_anim(a, False))
                self._bar_anim = anim
                anim.start()
            else:
                self._top_snap_bar.set_reveal(1.0)
        else:
            bar_r = QRect(self._top_snap_bar.geometry()).adjusted(-6, -6, 6, 6)
            if self._anims_enabled() and self._top_snap_bar.isVisible():
                anim = QVariantAnimation(self)
                anim.setDuration(90)
                anim.setStartValue(float(self._top_snap_bar._reveal))
                anim.setEndValue(0.0)
                anim.setEasingCurve(QEasingCurve.InCubic)
                anim.valueChanged.connect(lambda v: self._top_snap_bar.set_reveal(float(v)))
                anim.finished.connect(lambda a=anim: self._cleanup_bar_anim(a, True))
                self._bar_anim = anim
                anim.start()
            else:
                self._top_snap_bar.set_reveal(1.0)
                self._top_snap_bar.setVisible(False)
                self.update(bar_r)
        return True

    def _cleanup_bar_anim(self, anim: QVariantAnimation, hide_bar: bool) -> None:
        if self._bar_anim is anim:
            self._bar_anim = None
        anim.deleteLater()
        bar_r = QRect(self._top_snap_bar.geometry()).adjusted(-6, -6, 6, 6)
        if hide_bar and not self._bar_shown:
            self._top_snap_bar.setVisible(False)
            self._top_snap_bar.set_reveal(1.0)
            self.update(bar_r)

    def _on_window_drag_move(self, sub: WorkspaceSubWindow, stage_pt: QPoint) -> None:
        show_bar = stage_pt.y() <= 84 and (
            self._bar_shown or stage_pt.y() <= 24
        )
        bar_changed = self._set_top_snap_bar_visible(show_bar)
        if show_bar:
            bar_zone = self._top_snap_bar.zone_at(stage_pt)
            self._top_snap_bar.set_hover_zone(bar_zone)
            zone = bar_zone or self._detect_edge_zone(stage_pt)
        else:
            self._top_snap_bar.set_hover_zone(None)
            zone = self._detect_edge_zone(stage_pt)

        prev_zone = self._active_snap_target
        self._active_snap_target = zone
        rect = snap_zone_rect(zone, self.rect()) if zone is not None else None
        preview_changed = self._snap_preview.set_preview(rect)
        if preview_changed or bar_changed or zone != prev_zone:
            if zone is not None:
                self._snap_preview.raise_()
                self._snap_preview.stackUnder(sub)
            if self._top_snap_bar.isVisible():
                self._top_snap_bar.raise_()
            if self.hud is not None:
                self.hud.raise_()

    def _on_window_drag_end(self, sub: WorkspaceSubWindow, stage_pt: QPoint) -> None:
        zone = self._active_snap_target
        if self._bar_shown:
            bar_zone = self._top_snap_bar.zone_at(stage_pt)
            if bar_zone is not None:
                zone = bar_zone
        self._set_top_snap_bar_visible(False)
        self._top_snap_bar.set_hover_zone(None)
        self._snap_preview.set_preview(None)
        self._active_snap_target = None
        if zone is not None:
            self.snap_window(sub.win_id, zone)
        else:
            self.windows_changed.emit()

    def _clamp_rect(self, r: QRect) -> QRect:
        sw, sh = max(320, self.width()), max(220, self.height())
        rw = max(WorkspaceSubWindow.MIN_W, min(sw, r.width()))
        rh = max(WorkspaceSubWindow.MIN_H, min(sh, r.height()))
        rx = max(0, min(sw - rw, r.x()))
        ry = max(0, min(sh - rh, r.y()))
        return QRect(rx, ry, rw, rh)

    def _restack_overlays(self) -> None:
        vis_set = set(self.visible_windows())
        for w in self.windows:
            want_upd = w.minimized or (w in vis_set)
            if w.updatesEnabled() != want_upd:
                w.setUpdatesEnabled(want_upd)
                if want_upd:
                    w.update()
        for wid in self._z_order:
            w = self.find_window(wid)
            if w is not None and not w.minimized:
                w.raise_()
        if self._snap_preview.isVisible():
            self._snap_preview.raise_()
        if self._top_snap_bar.isVisible():
            self._top_snap_bar.raise_()
        if self.hud is not None:
            self.hud.raise_()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        b = self.rect()
        for w in self.windows:
            if w.snap_zone in SNAP_ZONES:
                w.setGeometry(snap_zone_rect(w.snap_zone, b))
            else:
                w.setGeometry(self._clamp_rect(w.geometry()))
        if self.hud is not None:
            self.hud.reposition()
            self.hud.raise_()

    def apply_theme(self) -> None:
        self._desktop_pix = None
        self._desktop_pix_gen += 1
        clear_frosted_cache(self._top_snap_bar)
        for w in self.windows:
            w.apply_theme()
            apply_fn = getattr(w.content, "apply_theme", None)
            if callable(apply_fn):
                apply_fn()
            else:
                w.content.update()
        self._top_snap_bar.update()
        if self._snap_preview.isVisible():
            self._snap_preview.update()
        self._restack_overlays()
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        cfg = self._get_cfg()
        self._desktop_pix = paint_desktop_backdrop(p, QRectF(self.rect()), cfg)
        # Paint ring-clipped outer depth shadows so translucent windows never muddy underneath
        is_dark = cfg.get("theme", "dark") == "dark"
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        c1 = QColor(0, 0, 0, 38 if is_dark else 20)
        c2 = QColor(0, 0, 0, 68 if is_dark else 34)
        for w in self.windows:
            if w.minimized or not w.isVisible() or w.snap_zone == "full":
                continue
            r = QRectF(w.geometry())
            inner = QPainterPath()
            inner.addRoundedRect(r, 12.0, 12.0)
            p1 = QPainterPath()
            p1.addRoundedRect(r.adjusted(-4.0, -1.0, 4.0, 7.0), 15.0, 15.0)
            p.setBrush(c1)
            p.drawPath(p1 - inner)
            p2 = QPainterPath()
            p2.addRoundedRect(r.adjusted(-1.5, 0.5, 1.5, 3.5), 13.0, 13.0)
            p.setBrush(c2)
            p.drawPath(p2 - inner)
