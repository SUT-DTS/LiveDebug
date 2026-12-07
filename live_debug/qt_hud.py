"""Compact frosted-glass M3 HUD watch overlay with multi-level independent sub-unit observation."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QRect,
    Qt,
    QVariantAnimation,
    Signal,
)
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPixmap

from .backend import DISPLAY_FORMATS, Var, format_var_values
from .core import WatchItem, children_of, expandable, type_label
from .elfsyms import format_bytes
from .qt_theme import (
    MONO_FONT_FALLBACK_CSS,
    BackdropRefreshWatcher,
    add_themed_submenu,
    choose_color_qt,
    clear_frosted_cache,
    hex_to_rgba,
    hud_surface_style,
    make_themed_menu,
    paint_frosted_glass,
    repolish_widget_tree,
    style_menu,
)


def populate_pose_submenu(menu: QMenu, on_bind: Callable[[str], None], cfg: dict | None = None) -> None:
    """Attach concise 3D pose binding submenu to a QMenu with frosted theme styling."""
    pose_m = add_themed_submenu(menu, "绑定 3D 位姿", cfg)
    pos_m = add_themed_submenu(pose_m, "位置", cfg)
    pos_m.addAction("X", lambda: on_bind("pos_x"))
    pos_m.addAction("Y", lambda: on_bind("pos_y"))
    pos_m.addAction("Z", lambda: on_bind("pos_z"))

    att_m = add_themed_submenu(pose_m, "姿态", cfg)
    q_m = add_themed_submenu(att_m, "四元数", cfg)
    q_m.addAction("wxyz", lambda: on_bind("q_single"))
    q_m.addAction("W", lambda: on_bind("q_w"))
    q_m.addAction("X", lambda: on_bind("q_x"))
    q_m.addAction("Y", lambda: on_bind("q_y"))
    q_m.addAction("Z", lambda: on_bind("q_z"))

    e_m = add_themed_submenu(att_m, "欧拉角", cfg)
    e_m.addAction("RYP", lambda: on_bind("e_single"))
    e_m.addAction("Roll", lambda: on_bind("e_roll"))
    e_m.addAction("Yaw", lambda: on_bind("e_yaw"))
    e_m.addAction("Pitch", lambda: on_bind("e_pitch"))

    att_m.addAction("旋转矩阵 3×3", lambda: on_bind("r9"))
    att_m.addAction("齐次矩阵 4×4", lambda: on_bind("m4"))


def _short_leaf_name(full_name: str) -> str:
    idx_dot = full_name.rfind(".")
    idx_arr = full_name.rfind("->")
    idx_brk = full_name.rfind("[")
    last = max(idx_dot, idx_arr, idx_brk)
    if last < 0:
        return full_name
    if last == idx_arr:
        return "->" + full_name[last + 2 :]
    if last == idx_dot:
        return full_name[last + 1 :]
    return full_name[last:]


def _var_tooltip(var: Var) -> str:
    if var.is_dynamic_ptr:
        offs = "→".join(f"+0x{o:X}" for o in var.deref_offsets)
        loc = f"动态指针 (*0x{var.ptr_root:08X} {offs})"
    else:
        loc = f"0x{var.addr:08X}"
    if var.bit_size > 0 and var.bit_offset is not None:
        hi = var.bit_offset + var.bit_size - 1
        bspan = f"{var.bit_offset}..{hi}" if var.bit_size > 1 else f"{var.bit_offset}"
        return f"{var.name}  |  {type_label(var)}  |  {loc} [bit {bspan}]"
    return f"{var.name}  |  {type_label(var)}  |  {loc} ({var.size} B)"


def _format_row_text(var: Var, vals, raw: bytes) -> str:
    if var.is_struct:
        return format_bytes(raw[:12]) if raw else "—"
    if var.is_dynamic_ptr and not vals and not raw:
        return "NULL"
    txt = format_var_values(var, vals, raw, compact=True)
    return txt if txt else "—"


class WatchRowWidget(QFrame):
    """Single compact HUD variable row supporting multi-level expansion & sub-unit wave observation."""

    def __init__(
        self,
        var: Var,
        color: str,
        depth: int,
        is_root: bool,
        get_cfg: Callable[[], dict],
        on_write: Callable[[Var, str], None],
        on_color: Callable[[str], None],
        on_remove: Callable[[str], None],
        on_toggle_vis: Callable[[str], None],
        on_toggle_sub_obs: Callable[[Var], None],
        on_toggle_expand: Callable[[Var, "WatchRowWidget"], None],
        on_bind_pose: Callable[[str, Var], None],
        on_row_drag: Callable[[str, str, QPoint, QPoint], None] | None = None,
        on_set_subplot: Callable[[str, int], None] | None = None,
        on_toggle_norm: Callable[[str], None] | None = None,
        on_extra_menu: Callable[[QMenu, Var], None] | None = None,
        on_set_format: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__()
        self.var = var
        self._color = color
        self._depth = depth
        self._is_root = is_root
        self._get_cfg = get_cfg
        self._on_write = on_write
        self._on_color = on_color
        self._on_remove = on_remove
        self._on_toggle_vis = on_toggle_vis
        self._on_toggle_sub_obs = on_toggle_sub_obs
        self._on_toggle_expand = on_toggle_expand
        self._on_bind_pose = on_bind_pose
        self._on_row_drag = on_row_drag
        self._on_set_subplot = on_set_subplot
        self._on_toggle_norm = on_toggle_norm
        self._on_extra_menu = on_extra_menu
        self._on_set_format = on_set_format
        self._expanded = False
        self._visible = True
        self._sub_observed = False
        self._subplot_idx = 0
        self._normalized = False
        self._win_tags: tuple[str, ...] = ()
        self._has_win_tags = False
        self._editing = False
        self._inline_editor: QLineEdit | None = None
        self._last_raw_val = ""
        self._last_elided_val = "—"
        self._row_press_gpos: QPoint | None = None
        self._row_dragging = False

        self.setFixedHeight(32)
        self.setToolTip(_var_tooltip(var))
        self._apply_row_style()

        lay = QHBoxLayout(self)
        left_pad = 7 + min(depth, 5) * 11
        lay.setContentsMargins(left_pad, 3, 7, 3)
        lay.setSpacing(5)

        self.bar = QPushButton()
        self.bar.setFixedSize(5, 16)
        self.bar.setCursor(Qt.PointingHandCursor)
        self.bar.clicked.connect(self._on_bar_click)
        lay.addWidget(self.bar)

        if expandable(var):
            self.exp_btn = QPushButton("▸")
            self.exp_btn.setObjectName("ghost")
            self.exp_btn.setFixedSize(18, 18)
            self.exp_btn.setStyleSheet("padding: 0px; font-size: 9pt; border-radius: 9px;")
            self.exp_btn.setCursor(Qt.PointingHandCursor)
            self.exp_btn.clicked.connect(lambda: self._on_toggle_expand(self.var, self))
            lay.addWidget(self.exp_btn)
        else:
            self.exp_btn = None

        display_name = _short_leaf_name(var.name) if depth > 0 else var.name
        self.name_lbl = QLabel(display_name)
        self.name_lbl.setMinimumWidth(0)
        self.name_lbl.setStyleSheet(
            "font-weight: 600; font-size: 9.5pt;" if depth == 0 else "font-size: 9pt;"
        )
        lay.addWidget(self.name_lbl, 1)

        self.tag_lbl = QLabel()
        self.tag_lbl.setVisible(False)
        self.tag_lbl.setStyleSheet(
            f"font-size: 7.5pt; padding: 1px 4px; border-radius: 5px; "
            f"color: {self._get_cfg().get('accent', '#8AB4F8')}; "
            f"background-color: {hex_to_rgba(self._get_cfg().get('accent', '#8AB4F8'), 38)};"
        )
        lay.addWidget(self.tag_lbl)

        self.val_lbl = QLabel("—")
        self.val_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.val_lbl.setFixedWidth(84)
        vsp = self.val_lbl.sizePolicy()
        vsp.setRetainSizeWhenHidden(True)
        self.val_lbl.setSizePolicy(vsp)
        self.val_lbl.setStyleSheet(
            f"font-family: {MONO_FONT_FALLBACK_CSS};"
            "font-weight: 600; font-size: 9pt;"
        )
        lay.addWidget(self.val_lbl)

        if is_root:
            self.vis_btn = QPushButton("◉")
            self.vis_btn.setObjectName("ghost")
            self.vis_btn.setFixedSize(20, 20)
            self.vis_btn.setStyleSheet("padding: 0px; font-size: 9pt; border-radius: 10px;")
            self.vis_btn.setToolTip("显示/隐藏波形")
            self.vis_btn.clicked.connect(lambda: self._on_toggle_vis(self.var.name))
            self.vis_btn.setVisible(False)
            lay.addWidget(self.vis_btn)

            self.del_btn = QPushButton("✕")
            self.del_btn.setObjectName("ghost")
            self.del_btn.setFixedSize(20, 20)
            self.del_btn.setStyleSheet("padding: 0px; font-size: 9pt; border-radius: 10px;")
            self.del_btn.setToolTip("移除")
            self.del_btn.clicked.connect(lambda: self._on_remove(self.var.name))
            self.del_btn.setVisible(False)
            lay.addWidget(self.del_btn)
            self.obs_btn = None
        else:
            self.vis_btn = None
            self.del_btn = None
            if not var.is_struct:
                self.obs_btn = QPushButton("○")
                self.obs_btn.setObjectName("ghost")
                self.obs_btn.setFixedSize(20, 20)
                self.obs_btn.setCursor(Qt.PointingHandCursor)
                self.obs_btn.setStyleSheet("padding: 0px; font-size: 9.5pt; border-radius: 10px;")
                self.obs_btn.setToolTip("单独开启/关闭该单元波形观测")
                self.obs_btn.clicked.connect(lambda: self._on_toggle_sub_obs(self.var))
                lay.addWidget(self.obs_btn)
            else:
                self.obs_btn = None

        self._refresh_bar()

    def _on_bar_click(self) -> None:
        if self._is_root or self._sub_observed:
            self._on_color(self.var.name)

    def _apply_row_style(self) -> None:
        cfg = self._get_cfg()
        is_dark = cfg.get("theme", "dark") == "dark"
        a = (102 if self._depth == 0 else 62) if is_dark else (128 if self._depth == 0 else 86)
        eb = hex_to_rgba(cfg.get("entry_bg", "#23293A"), a)
        hv = hex_to_rgba(cfg.get("hover", "#2E364B"), min(220, a + 65))
        bd = hex_to_rgba(cfg.get("border", "#3E4761"), 78 if is_dark else 95)
        self.setStyleSheet(
            f"WatchRowWidget {{ background-color: {eb}; border: 1px solid {bd}; border-radius: 11px; }}"
            f"WatchRowWidget:hover {{ background-color: {hv}; }}"
        )
        if hasattr(self, "tag_lbl"):
            ac = cfg.get("accent", "#8AB4F8")
            self.tag_lbl.setStyleSheet(
                f"font-size: 7.5pt; padding: 1px 4px; border-radius: 5px; "
                f"color: {ac}; background-color: {hex_to_rgba(ac, 38)};"
            )

    def _refresh_bar(self) -> None:
        cfg = self._get_cfg()
        if self._is_root:
            col = self._color if self._visible else cfg.get("muted", "#8792AA")
        else:
            col = self._color if self._sub_observed else hex_to_rgba(cfg.get("muted", "#8792AA"), 90)
        self.bar.setEnabled(self._is_root or self._sub_observed)
        self.bar.setStyleSheet(
            f"background-color: {col}; border: none; border-radius: 2px; padding: 0px;"
        )

    def set_color(self, color: str) -> None:
        self._color = color
        if self.obs_btn is not None and self._sub_observed:
            self.obs_btn.setStyleSheet(
                f"padding: 0px; font-size: 9.5pt; border-radius: 10px; color: {color};"
            )
        self._refresh_bar()

    def set_wave_visible(self, vis: bool) -> None:
        self._visible = vis
        if self.vis_btn is not None:
            self.vis_btn.setText("◉" if vis else "○")
        self._refresh_bar()

    def _refresh_tag_label(self) -> None:
        if self._has_win_tags:
            tags = self._win_tags
            if tags:
                if len(tags) > 3:
                    shown = "·".join(tags[:3]) + f"+{len(tags) - 3}"
                else:
                    shown = "·".join(tags)
                self.tag_lbl.setText(shown)
                self.tag_lbl.setToolTip("观测窗口: " + " · ".join(tags))
                self.tag_lbl.setVisible(True)
            else:
                self.tag_lbl.setToolTip("")
                self.tag_lbl.setVisible(False)
            return
        parts = []
        if self._subplot_idx > 0:
            parts.append(f"图{self._subplot_idx + 1}")
        if self._normalized:
            parts.append("归")
        if parts:
            self.tag_lbl.setText("·".join(parts))
            self.tag_lbl.setVisible(True)
        else:
            self.tag_lbl.setVisible(False)

    def set_window_tags(self, tags: list[str] | tuple[str, ...]) -> None:
        clean = tuple(str(t).strip() for t in tags if str(t).strip())
        if self._has_win_tags and clean == self._win_tags:
            return
        self._has_win_tags = True
        self._win_tags = clean
        self._refresh_tag_label()

    def set_wave_meta(self, subplot_idx: int, normalized: bool) -> None:
        sp = max(0, min(3, int(subplot_idx)))
        nm = bool(normalized)
        if sp == self._subplot_idx and nm == self._normalized:
            return
        self._subplot_idx = sp
        self._normalized = nm
        self._refresh_tag_label()

    def set_sub_observed(self, obs: bool, color: str | None = None) -> None:
        self._sub_observed = obs
        if color:
            self._color = color
        if self.obs_btn is not None:
            self.obs_btn.setText("◉" if obs else "○")
            col_css = f"color: {self._color};" if obs else ""
            self.obs_btn.setStyleSheet(
                f"padding: 0px; font-size: 9.5pt; border-radius: 10px; {col_css}"
            )
        self._refresh_bar()

    def set_expanded(self, exp: bool) -> None:
        self._expanded = exp
        if self.exp_btn is not None:
            self.exp_btn.setText("▾" if exp else "▸")

    def set_value_text(self, text: str) -> None:
        if not self._editing:
            if text == self._last_raw_val:
                return
            self._last_raw_val = text
            fm = self.val_lbl.fontMetrics()
            elided = fm.elidedText(text, Qt.ElideRight, 80)
            if elided != self._last_elided_val:
                self._last_elided_val = elided
                self.val_lbl.setText(elided)

    def enterEvent(self, _event) -> None:  # noqa: N802
        if self._editing:
            return
        if self.vis_btn is not None:
            self.vis_btn.setVisible(True)
        if self.del_btn is not None:
            self.del_btn.setVisible(True)

    def leaveEvent(self, _event) -> None:  # noqa: N802
        if self._editing:
            return
        if self.vis_btn is not None:
            self.vis_btn.setVisible(False)
        if self.del_btn is not None:
            self.del_btn.setVisible(False)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        ed = getattr(self, "_inline_editor", None)
        if ed is not None and self._editing:
            ed.setGeometry(self._inline_edit_rect())

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and self._is_root and not self._editing and self._on_row_drag is not None:
            self._row_press_gpos = event.globalPosition().toPoint()
            self._row_dragging = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._row_press_gpos is not None and self._on_row_drag is not None and not self._editing:
            cur = event.globalPosition().toPoint()
            if not self._row_dragging:
                if (cur - self._row_press_gpos).manhattanLength() >= 8:
                    self._row_dragging = True
                    self.setCursor(Qt.ClosedHandCursor)
                    self._on_row_drag("start", self.var.name, cur, self._row_press_gpos)
            if self._row_dragging:
                self._on_row_drag("move", self.var.name, cur, self._row_press_gpos)
                event.accept()
                return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._row_press_gpos is not None:
            was_drag = self._row_dragging
            start_g = self._row_press_gpos
            self._row_press_gpos = None
            self._row_dragging = False
            if was_drag and self._on_row_drag is not None:
                self.unsetCursor()
                self._on_row_drag("end", self.var.name, event.globalPosition().toPoint(), start_g)
                event.accept()
                return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._row_press_gpos = None
            self._row_dragging = False
            self.start_inline_edit()

    def _inline_edit_rect(self) -> QRect:
        """Return a safe edit rect matching the value column without touching name, tags, or icons."""
        g = self.val_lbl.geometry()
        fm = self.name_lbl.fontMetrics()
        name_text_w = min(self.name_lbl.width(), fm.horizontalAdvance(self.name_lbl.text()))
        min_left = self.bar.geometry().right() + 6
        min_left = max(min_left, self.name_lbl.x() + name_text_w + 8)
        if self.tag_lbl.isVisible():
            min_left = max(min_left, self.tag_lbl.geometry().right() + 6)

        right_lim = g.right()
        for btn in (self.vis_btn, self.del_btn, self.obs_btn):
            if btn is not None and btn.isVisible():
                right_lim = min(right_lim, btn.x() - 4)
        if right_lim <= min_left:
            right_lim = g.right()

        want_w = max(g.width(), 104)
        edit_x = max(min_left, min(g.x(), right_lim - want_w))
        edit_w = max(48, right_lim - edit_x + 1)
        return QRect(edit_x, 3, edit_w, max(18, self.height() - 6))

    def start_inline_edit(self) -> None:
        if self.var.is_struct or self._editing:
            return
        self._editing = True
        self.val_lbl.setVisible(False)

        cfg = self._get_cfg()
        eb = cfg.get("entry_bg", "#23293A")
        fg = cfg.get("fg", "#E6EAF4")
        ac = cfg.get("accent", "#8AB4F8")
        ed = QLineEdit(self)
        ed.setStyleSheet(
            f"QLineEdit {{ background-color: {eb}; color: {fg}; border: 1.5px solid {ac}; "
            f"border-radius: 8px; padding: 0px 6px; "
            f"font-family: {MONO_FONT_FALLBACK_CSS}; font-size: 9pt; font-weight: 600; }}"
        )
        cur = (self._last_raw_val or self.val_lbl.text()).strip()
        if cur in ("—", "NULL"):
            cur = ""
        ed.setText(cur.strip("[]"))
        ed.selectAll()
        ed.setGeometry(self._inline_edit_rect())
        ed.raise_()
        ed.show()
        ed.setFocus()
        self._inline_editor = ed

        done = {"v": False}

        def finish(commit: bool) -> None:
            if done["v"]:
                return
            done["v"] = True
            txt = ed.text()
            self._editing = False
            self._inline_editor = None
            self._last_raw_val = ""
            ed.deleteLater()
            self.val_lbl.setVisible(True)
            hovered = self.underMouse()
            if self.vis_btn is not None:
                self.vis_btn.setVisible(hovered)
            if self.del_btn is not None:
                self.del_btn.setVisible(hovered)
            if commit and txt.strip():
                self._on_write(self.var, txt)

        ed.returnPressed.connect(lambda: finish(True))
        ed.editingFinished.connect(lambda: finish(True))
        orig_kp = ed.keyPressEvent

        def on_key(ev) -> None:
            if ev.key() == Qt.Key_Escape:
                finish(False)
                return
            orig_kp(ev)

        ed.keyPressEvent = on_key  # type: ignore[method-assign]

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        cfg = self._get_cfg()
        menu = make_themed_menu(self, cfg)
        if not self.var.is_struct:
            menu.addAction("改写数值", self.start_inline_edit)
            if self.var.enum_map and len(self.var.enum_map) <= 32:
                em_menu = add_themed_submenu(menu, "选择枚举值", cfg)
                cur_txt = self._last_raw_val
                for ev, ename in self.var.enum_map.items():
                    act = em_menu.addAction(
                        f"{ename} ({ev})",
                        lambda _chk=False, v=ev: self._on_write(self.var, str(v)),
                    )
                    act.setCheckable(True)
                    act.setChecked(cur_txt == f"{ename} ({ev})")
            if self._on_set_format is not None:
                fmt_menu = add_themed_submenu(menu, "显示格式", cfg)
                is_float = self.var.dtype in ("f32", "f64")
                cur_fmt = (getattr(self.var, "fmt", "auto") or "auto").lower()
                for fkey, flbl in DISPLAY_FORMATS:
                    if is_float and fkey.startswith("q"):
                        continue
                    act = fmt_menu.addAction(
                        flbl,
                        lambda _chk=False, fk=fkey: self._on_set_format(self.var.name, fk),
                    )
                    act.setCheckable(True)
                    act.setChecked(cur_fmt == fkey)
        if self._is_root:
            menu.addAction("通道颜色", lambda: self._on_color(self.var.name))
            menu.addAction("隐藏曲线" if self._visible else "显示曲线",
                           lambda: self._on_toggle_vis(self.var.name))
        elif not self.var.is_struct:
            menu.addAction("取消波形观测" if self._sub_observed else "开启波形观测",
                           lambda: self._on_toggle_sub_obs(self.var))
            if self._sub_observed:
                menu.addAction("通道颜色", lambda: self._on_color(self.var.name))
        if not self.var.is_struct and (self._is_root or self._sub_observed):
            if self._on_toggle_norm is not None:
                norm_act = menu.addAction("单通道归一化 (0–1)",
                                          lambda: self._on_toggle_norm(self.var.name))
                norm_act.setCheckable(True)
                norm_act.setChecked(self._normalized)
            if self._on_set_subplot is not None:
                sp_menu = add_themed_submenu(menu, "所属子图", cfg)
                for s_idx in range(4):
                    act = sp_menu.addAction(
                        f"子图 {s_idx + 1}",
                        lambda _chk=False, idx=s_idx: self._on_set_subplot(self.var.name, idx),
                    )
                    act.setCheckable(True)
                    act.setChecked(self._subplot_idx == s_idx)
        populate_pose_submenu(menu, lambda kind: self._on_bind_pose(kind, self.var), cfg=cfg)
        if self._on_extra_menu is not None:
            self._on_extra_menu(menu, self.var)
        if self._is_root:
            menu.addSeparator()
            menu.addAction("移除", lambda: self._on_remove(self.var.name))
        menu.exec(event.globalPos())


class HudWatchOverlay(QFrame):
    """Compact tinted frosted-glass M3 HUD watch overlay without header jitter."""

    open_palette_requested = Signal()
    clear_plots_requested = Signal()
    open_history_requested = Signal()
    import_csv_requested = Signal()
    export_csv_requested = Signal()

    EXPANDED_WIDTH = 304
    COLLAPSED_WIDTH = 138

    def __init__(
        self,
        parent: QWidget,
        get_cfg: Callable[[], dict],
        on_write: Callable[[Var, str], None],
        on_color: Callable[[str, str], None],
        on_remove: Callable[[str], None],
        on_toggle_vis: Callable[[str], None],
        on_toggle_sub_obs: Callable[[Var], None],
        on_bind_pose: Callable[[str, Var], None],
        on_children_changed: Callable[[dict[str, Var]], None],
        on_reorder: Callable[[list[str]], None] | None = None,
        on_set_subplot: Callable[[str, int], None] | None = None,
        on_toggle_norm: Callable[[str], None] | None = None,
        on_extra_menu: Callable[[QMenu, Var], None] | None = None,
        on_set_format: Callable[[str, str], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("hudCard")
        self._get_cfg = get_cfg
        self._on_write = on_write
        self._on_color_cb = on_color
        self._on_remove = on_remove
        self._on_toggle_vis = on_toggle_vis
        self._on_toggle_sub_obs = on_toggle_sub_obs
        self._on_bind_pose = on_bind_pose
        self._on_children_changed = on_children_changed
        self._on_reorder = on_reorder
        self._on_set_subplot = on_set_subplot
        self._on_toggle_norm = on_toggle_norm
        self._on_extra_menu = on_extra_menu
        self._on_set_format = on_set_format

        self._collapsed = False
        self._root_rows: dict[str, WatchRowWidget] = {}
        self._direct_children: dict[str, list[WatchRowWidget]] = {}
        self._child_vars: dict[str, Var] = {}
        self._all_child_by_name: dict[str, WatchRowWidget] = {}
        self._sub_watches: dict[str, WatchItem] = {}
        self._win_tags_map: dict[str, list[str]] = {}
        self._has_win_tags = False
        self._anim: QVariantAnimation | None = None
        self._collapse_anim_active = False
        self._collapse_glass_pix: QPixmap | None = None
        cfg0 = get_cfg()
        hx0, hy0 = int(cfg0.get("hud_x", -1)), int(cfg0.get("hud_y", -1))
        self._custom_pos: tuple[int, int] | None = (hx0, hy0) if (hx0 >= 0 and hy0 >= 0) else None
        self._drag_offset: QPoint | None = None
        self._drag_row_name: str | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(6)

        # Draggable header bar (prevents "变量" text jitter during animation & lets user drag capsule)
        self.hdr_bar = QWidget()
        self.hdr_bar.setStyleSheet("background: transparent;")
        self.hdr_bar.setCursor(Qt.OpenHandCursor)
        self.hdr_bar.setToolTip("按住拖动可移动变量胶囊（双击恢复左上默认位置）")
        hdr = QHBoxLayout(self.hdr_bar)
        hdr.setContentsMargins(2, 0, 0, 0)
        hdr.setSpacing(5)
        self.drag_grip = QLabel("⋮⋮")
        self.drag_grip.setObjectName("muted")
        self.drag_grip.setFixedWidth(12)
        self.drag_grip.setStyleSheet("font-size: 9pt; letter-spacing: -1px;")
        hdr.addWidget(self.drag_grip)
        self.title_lbl = QLabel("变量")
        self.title_lbl.setFixedWidth(36)
        self.title_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.title_lbl.setStyleSheet("font-weight: 700;")
        hdr.addWidget(self.title_lbl)
        hdr.addStretch(1)

        self.add_btn = QPushButton("+")
        self.add_btn.setObjectName("tonalFab")
        self.add_btn.setCursor(Qt.PointingHandCursor)
        self.add_btn.setFixedSize(24, 24)
        self.add_btn.setStyleSheet("padding: 0px; font-weight: 700; font-size: 12pt; border-radius: 12px;")
        self.add_btn.setToolTip("添加变量 (Ctrl+K)")
        self.add_btn.clicked.connect(self.open_palette_requested.emit)
        hdr.addWidget(self.add_btn)

        self.fold_btn = QPushButton("▾")
        self.fold_btn.setObjectName("ghost")
        self.fold_btn.setCursor(Qt.PointingHandCursor)
        self.fold_btn.setFixedSize(24, 24)
        self.fold_btn.setStyleSheet("padding: 0px; border-radius: 12px;")
        self.fold_btn.setToolTip("折叠/展开")
        self.fold_btn.clicked.connect(self.toggle_collapse)
        hdr.addWidget(self.fold_btn)
        outer.addWidget(self.hdr_bar)

        # Body
        self.body = QWidget()
        self.body.setStyleSheet("background: transparent;")
        bl = QVBoxLayout(self.body)
        bl.setContentsMargins(0, 0, 0, 0)
        bl.setSpacing(4)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.scroll.viewport().setStyleSheet("background: transparent;")
        self.scroll.viewport().installEventFilter(self)
        self.list_host = QWidget()
        self.list_host.setStyleSheet("background: transparent;")
        self.list_lay = QVBoxLayout(self.list_host)
        self.list_lay.setContentsMargins(0, 0, 0, 0)
        self.list_lay.setSpacing(4)
        self.empty_lbl = QLabel("无变量 (Ctrl+K)")
        self.empty_lbl.setObjectName("muted")
        self.empty_lbl.setAlignment(Qt.AlignCenter)
        self.empty_lbl.setContentsMargins(4, 10, 4, 10)
        self.list_lay.addWidget(self.empty_lbl)
        self.list_lay.addStretch(1)
        self.scroll.setWidget(self.list_host)
        bl.addWidget(self.scroll, 1)

        self.foot_bar = QWidget()
        self.foot_bar.setStyleSheet("background: transparent;")
        foot = QHBoxLayout(self.foot_bar)
        foot.setContentsMargins(0, 0, 0, 0)
        foot.setSpacing(2)
        for txt, sig in (
            ("清空", self.clear_plots_requested),
            ("历史", self.open_history_requested),
            ("导入", self.import_csv_requested),
            ("导出", self.export_csv_requested),
        ):
            b = QPushButton(txt)
            b.setObjectName("ghost")
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(sig.emit)
            foot.addWidget(b)
        foot.addStretch(1)
        bl.addWidget(self.foot_bar)

        outer.addWidget(self.body, 1)
        self._backdrop_watcher = BackdropRefreshWatcher(self, backdrop=parent)
        self.apply_theme()
        self.reposition()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        anim_pix = self._collapse_glass_pix
        if self._collapse_anim_active and anim_pix is not None and not anim_pix.isNull():
            p.setRenderHint(QPainter.Antialiasing, True)
            p.setRenderHint(QPainter.SmoothPixmapTransform, True)
            path = QPainterPath()
            path.addRoundedRect(0.5, 0.5, max(1.0, self.width() - 1.0), max(1.0, self.height() - 1.0), 16.0, 16.0)
            p.setClipPath(path)
            p.drawPixmap(self.rect(), anim_pix)
            return
        backdrop = self.parentWidget()
        paint_frosted_glass(
            self,
            p,
            backdrop=backdrop,
            cfg=self._get_cfg(),
            radius=16.0,
            round_right=True,
            use_cache=True,
        )

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if obj is self.scroll.viewport():
            t = event.type()
            if t == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
                child = self.scroll.viewport().childAt(event.position().toPoint())
                if child in (None, self.list_host, self.empty_lbl):
                    self._begin_capsule_drag(event.globalPosition().toPoint())
                    return True
            elif t == QEvent.MouseMove and self._drag_offset is not None:
                self._step_capsule_drag(event.globalPosition().toPoint())
                return True
            elif t == QEvent.MouseButtonRelease and self._drag_offset is not None:
                self._end_capsule_drag()
                return True
        return super().eventFilter(obj, event)

    def _begin_capsule_drag(self, gpos: QPoint) -> None:
        self._drag_offset = gpos - self.mapToGlobal(QPoint(0, 0))
        self.hdr_bar.setCursor(Qt.ClosedHandCursor)
        self.setCursor(Qt.ClosedHandCursor)

    def _step_capsule_drag(self, gpos: QPoint) -> None:
        p = self.parentWidget()
        if p is None or self._drag_offset is None:
            return
        pt = p.mapFromGlobal(gpos - self._drag_offset)
        max_x = max(8, p.width() - self.width() - 8)
        max_y = max(8, p.height() - self.height() - 8)
        nx = max(8, min(max_x, pt.x()))
        ny = max(8, min(max_y, pt.y()))
        self._custom_pos = (nx, ny)
        self.move(nx, ny)
        self.raise_()

    def _end_capsule_drag(self) -> None:
        self._drag_offset = None
        self.hdr_bar.setCursor(Qt.OpenHandCursor)
        self.unsetCursor()
        if self._custom_pos is not None:
            cfg = self._get_cfg()
            cfg["hud_x"], cfg["hud_y"] = self._custom_pos

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._begin_capsule_drag(event.globalPosition().toPoint())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None:
            self._step_capsule_drag(event.globalPosition().toPoint())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and event.button() == Qt.LeftButton:
            self._end_capsule_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton and event.position().y() <= self.hdr_bar.geometry().bottom() + 6:
            self._drag_offset = None
            self._custom_pos = None
            cfg = self._get_cfg()
            cfg["hud_x"] = -1
            cfg["hud_y"] = -1
            self.reposition()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def apply_theme(self) -> None:
        cfg = self._get_cfg()
        clear_frosted_cache(self)
        fg = cfg.get("fg", "#E6EAF4" if cfg.get("theme", "dark") == "dark" else "#181C26")
        muted = cfg.get("muted", "#A4AEC4")
        self.title_lbl.setStyleSheet(f"font-weight: 700; color: {fg};")
        self.drag_grip.setStyleSheet(f"font-size: 9pt; letter-spacing: -1px; color: {muted};")
        self.setStyleSheet(hud_surface_style(cfg))
        for row in list(self._root_rows.values()) + list(self._all_child_by_name.values()):
            row._apply_row_style()
            row._refresh_bar()
        repolish_widget_tree(self)
        self.update()

    def _target_geometry(self) -> tuple[int, int]:
        p = self.parentWidget()
        max_h = max(160, (p.height() if p else 640) - 24)
        if self._collapsed:
            return self.COLLAPSED_WIDTH, 40
        n_rows = len(self._root_rows) + len(self._all_child_by_name)
        body_h = 40 if n_rows == 0 else n_rows * 36 + 4
        h = min(max_h, max(124, 76 + body_h))
        return self.EXPANDED_WIDTH, h

    def toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        self.fold_btn.setText("▸" if self._collapsed else "▾")
        tw, th = self._target_geometry()
        if not self._collapsed:
            self.list_host.setFixedWidth(tw - 22)
            self.body.setVisible(True)

        if not self._get_cfg().get("animations", True):
            self._collapse_anim_active = False
            self._collapse_glass_pix = None
            self.body.setVisible(not self._collapsed)
            self.reposition()
            return

        if self._anim is not None:
            self._anim.stop()
        cur_w, cur_h = self.width(), self.height()
        p_cached = getattr(self, "_frosted_panel_cache", None)
        if p_cached is not None and isinstance(p_cached[1], QPixmap) and not p_cached[1].isNull():
            self._collapse_glass_pix = p_cached[1]
            self._collapse_anim_active = True
        else:
            self._collapse_glass_pix = None
            self._collapse_anim_active = False

        anim = QVariantAnimation(self)
        anim.setDuration(180)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setEasingCurve(QEasingCurve.OutCubic)

        def on_step(frac) -> None:
            t = float(frac)
            iw = max(1, int(round(cur_w + (tw - cur_w) * t)))
            ih = max(1, int(round(cur_h + (th - cur_h) * t)))
            self.setFixedSize(iw, ih)

        def on_done() -> None:
            self._collapse_anim_active = False
            self._collapse_glass_pix = None
            if self._collapsed:
                self.body.setVisible(False)
            self.reposition()

        anim.valueChanged.connect(on_step)
        anim.finished.connect(on_done)
        self._anim = anim
        anim.start()

    def reposition(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        tw, th = self._target_geometry()
        self.setFixedSize(tw, th)
        if not self._collapsed:
            self.list_host.setFixedWidth(tw - 22)
        tx, ty = (12, 42) if self._custom_pos is None else self._custom_pos
        max_x = max(8, p.width() - tw - 8)
        max_y = max(8, p.height() - th - 8)
        tx = max(8, min(max_x, tx))
        ty = max(8, min(max_y, ty))
        self.move(tx, ty)
        self.raise_()

    def sync_watch_list(
        self,
        items: list[WatchItem],
        win_tags_map: dict[str, list[str]] | None = None,
    ) -> None:
        """Synchronize HUD rows (root variables, sub-unit observation states, and window tags)."""
        if win_tags_map is not None:
            self._has_win_tags = True
            self._win_tags_map = {str(k): list(v) for k, v in win_tags_map.items()}
        roots = [it for it in items if not it.is_sub]
        subs = {it.var.name: it for it in items if it.is_sub}
        self._sub_watches = subs

        wanted = {it.var.name: it for it in roots}
        for name in list(self._root_rows):
            if name not in wanted:
                self._remove_descendants(name)
                row = self._root_rows.pop(name)
                self.list_lay.removeWidget(row)
                row.deleteLater()

        for it in roots:
            if it.var.name not in self._root_rows:
                row = WatchRowWidget(
                    var=it.var,
                    color=it.color,
                    depth=0,
                    is_root=True,
                    get_cfg=self._get_cfg,
                    on_write=self._on_write,
                    on_color=self._pick_color_for,
                    on_remove=self._on_remove,
                    on_toggle_vis=self._on_toggle_vis,
                    on_toggle_sub_obs=self._on_toggle_sub_obs,
                    on_toggle_expand=self._toggle_expand,
                    on_bind_pose=self._on_bind_pose,
                    on_row_drag=self._handle_row_drag,
                    on_set_subplot=self._on_set_subplot,
                    on_toggle_norm=self._on_toggle_norm,
                    on_extra_menu=self._on_extra_menu,
                    on_set_format=self._on_set_format,
                )
                row.set_wave_visible(it.visible)
                if self._has_win_tags:
                    row.set_window_tags(self._win_tags_map.get(it.var.name, ()))
                else:
                    row.set_wave_meta(it.subplot_idx, it.normalized)
                self._root_rows[it.var.name] = row
                self.list_lay.insertWidget(self.list_lay.count() - 1, row)
            else:
                row = self._root_rows[it.var.name]
                row.var = it.var
                if getattr(it, "_missing_sym", False):
                    row.setToolTip(f"{_var_tooltip(it.var)}\n⚠ 当前 ELF 符号表中已不存在")
                    row.set_value_text("缺失")
                else:
                    row.setToolTip(_var_tooltip(it.var))
                row.set_color(it.color)
                row.set_wave_visible(it.visible)
                if self._has_win_tags:
                    row.set_window_tags(self._win_tags_map.get(it.var.name, ()))
                else:
                    row.set_wave_meta(it.subplot_idx, it.normalized)

        # Update sub-unit observation badges
        for cname, crow in self._all_child_by_name.items():
            sub_it = subs.get(cname)
            if sub_it is not None:
                crow.set_sub_observed(True, sub_it.color)
            else:
                crow.set_sub_observed(False)
            if self._has_win_tags:
                crow.set_window_tags(self._win_tags_map.get(cname, ()))
            elif sub_it is not None:
                crow.set_wave_meta(sub_it.subplot_idx, sub_it.normalized)
            else:
                crow.set_wave_meta(0, False)

        self.empty_lbl.setVisible(len(roots) == 0)
        self._on_children_changed(dict(self._child_vars))
        self.reposition()

    def _collect_block(self, parent_name: str, out: list[WatchRowWidget]) -> None:
        for crow in self._direct_children.get(parent_name, []):
            out.append(crow)
            self._collect_block(crow.var.name, out)

    def _ordered_root_rows(self) -> list[WatchRowWidget]:
        rows: list[WatchRowWidget] = []
        for i in range(self.list_lay.count()):
            w = self.list_lay.itemAt(i).widget()
            if isinstance(w, WatchRowWidget) and w._is_root:
                rows.append(w)
        return rows

    def _handle_row_drag(self, phase: str, var_name: str, gpos: QPoint, start_gpos: QPoint) -> None:
        if phase == "start":
            dx = abs(gpos.x() - start_gpos.x())
            dy = abs(gpos.y() - start_gpos.y())
            if len(self._root_rows) <= 1 or dx > dy:
                self._drag_row_name = "__capsule__"
                self._begin_capsule_drag(start_gpos)
                self._step_capsule_drag(gpos)
                return
            self._drag_row_name = var_name
            r = self._root_rows.get(var_name)
            if r is not None:
                accent = self._get_cfg().get("accent", "#6EA8FE")
                r.setStyleSheet(r.styleSheet() + f" WatchRowWidget {{ border: 1.5px solid {accent}; }}")
            return
        if self._drag_row_name == "__capsule__":
            if phase == "move":
                self._step_capsule_drag(gpos)
            elif phase == "end":
                self._drag_row_name = None
                self._end_capsule_drag()
            return
        if phase == "end":
            self._drag_row_name = None
            r = self._root_rows.get(var_name)
            if r is not None:
                r._apply_row_style()
            return
        if phase != "move" or self._drag_row_name != var_name:
            return
        roots = self._ordered_root_rows()
        if len(roots) < 2:
            return
        cur_idx = next((i for i, rw in enumerate(roots) if rw.var.name == var_name), -1)
        if cur_idx < 0:
            return
        local_y = self.list_host.mapFromGlobal(gpos).y()
        target_idx = cur_idx
        for i, rw in enumerate(roots):
            mid = rw.y() + rw.height() * 0.5
            if local_y < mid:
                target_idx = i
                break
            target_idx = i
        if target_idx == cur_idx:
            return

        # Reorder root blocks while preserving expanded descendant trees underneath each root
        moving = roots.pop(cur_idx)
        roots.insert(target_idx, moving)
        blocks: list[WatchRowWidget] = []
        for rw in roots:
            blocks.append(rw)
            self._collect_block(rw.var.name, blocks)
        for bw in blocks:
            self.list_lay.removeWidget(bw)
        insert_pos = 0
        for bw in blocks:
            self.list_lay.insertWidget(insert_pos, bw)
            insert_pos += 1
        if self._on_reorder is not None:
            self._on_reorder([rw.var.name for rw in roots])

    def _pick_color_for(self, name: str) -> None:
        row = self._root_rows.get(name) or self._all_child_by_name.get(name)
        cur = row._color if row else "#8AB4F8"
        col = choose_color_qt(self.window(), cur, f"通道颜色 · {name}")
        if col:
            self._on_color_cb(name, col)

    def _remove_descendants(self, parent_name: str) -> None:
        for crow in self._direct_children.pop(parent_name, []):
            self._remove_descendants(crow.var.name)
            self._child_vars.pop(crow.var.name, None)
            self._all_child_by_name.pop(crow.var.name, None)
            self.list_lay.removeWidget(crow)
            crow.deleteLater()

    def expanded_names(self) -> list[str]:
        """Return currently expanded root and nested child variable paths in display order."""
        out: list[str] = []

        def _walk(row: WatchRowWidget) -> None:
            if row._expanded:
                out.append(row.var.name)
            for crow in self._direct_children.get(row.var.name, []):
                _walk(crow)

        for rw in self._ordered_root_rows():
            _walk(rw)
        return out

    def expand_names(self, names: list[str]) -> None:
        """Expand matching HUD rows cleanly along parent->child order."""
        for nm in names or []:
            row = self._root_rows.get(nm) or self._all_child_by_name.get(nm)
            if row is not None and not row._expanded:
                self._toggle_expand(row.var, row)

    def refresh_expanded_children(self) -> None:
        """Rebuild expanded descendant rows from updated parent Var addresses/layouts."""
        expanded = self.expanded_names()
        if not expanded:
            return
        for rw in self._ordered_root_rows():
            if rw._expanded:
                self._remove_descendants(rw.var.name)
                rw.set_expanded(False)
        self.expand_names(expanded)
        self._on_children_changed(dict(self._child_vars))
        self.reposition()

    def _toggle_expand(self, var: Var, row: WatchRowWidget) -> None:
        parent_name = var.name
        if row._expanded:
            self._remove_descendants(parent_name)
            row.set_expanded(False)
        else:
            kids = children_of(var, limit=64)
            if not kids:
                return
            idx = self.list_lay.indexOf(row) + 1
            created = []
            for k in kids:
                sub_it = self._sub_watches.get(k.name)
                crow = WatchRowWidget(
                    var=k,
                    color=sub_it.color if sub_it is not None else row._color,
                    depth=row._depth + 1,
                    is_root=False,
                    get_cfg=self._get_cfg,
                    on_write=self._on_write,
                    on_color=self._pick_color_for,
                    on_remove=self._on_remove,
                    on_toggle_vis=self._on_toggle_vis,
                    on_toggle_sub_obs=self._on_toggle_sub_obs,
                    on_toggle_expand=self._toggle_expand,
                    on_bind_pose=self._on_bind_pose,
                    on_set_subplot=self._on_set_subplot,
                    on_toggle_norm=self._on_toggle_norm,
                    on_extra_menu=self._on_extra_menu,
                    on_set_format=self._on_set_format,
                )
                if sub_it is not None:
                    crow.set_sub_observed(True, sub_it.color)
                if self._has_win_tags:
                    crow.set_window_tags(self._win_tags_map.get(k.name, ()))
                elif sub_it is not None:
                    crow.set_wave_meta(sub_it.subplot_idx, sub_it.normalized)
                self.list_lay.insertWidget(idx, crow)
                idx += 1
                created.append(crow)
                self._child_vars[k.name] = k
                self._all_child_by_name[k.name] = crow
            self._direct_children[parent_name] = created
            row.set_expanded(True)
        self._on_children_changed(dict(self._child_vars))
        self.reposition()

    def update_values(self, by_name: dict, child_snaps: list) -> None:
        for name, row in self._root_rows.items():
            got = by_name.get(name)
            if got is None:
                continue
            vals, raw = got
            row.set_value_text(_format_row_text(row.var, vals, raw))
        seen_children: set[str] = set()
        for cid, vals, raw in child_snaps:
            crow = self._all_child_by_name.get(cid)
            if crow is None:
                continue
            seen_children.add(cid)
            crow.set_value_text(_format_row_text(crow.var, vals, raw))
        for cid, crow in self._all_child_by_name.items():
            if cid in seen_children:
                continue
            got = by_name.get(cid)
            if got is None:
                continue
            vals, raw = got
            crow.set_value_text(_format_row_text(crow.var, vals, raw))
