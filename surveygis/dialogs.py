"""The two sheets of a sync: what will be sent, and what needs a decision."""

from __future__ import annotations

from typing import Any, Dict, List

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QBrush, QColor
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .core.sync import MINE, THEIRS, Plan
from .highlight import KIND_COLOURS, Highlights

LABEL = {"new": "New", "changed": "Changed", "merged": "Merged", "deleted": "Deleted", "incoming": "From the server", "conflict": "Needs a decision"}
BIG_DELETE = 20


def _shown(v: Any, width: int = 60) -> str:
    if v is None or v == "":
        return "(empty)"
    t = v if isinstance(v, str) else ("yes" if v is True else "no" if v is False else str(v))
    return t if len(t) <= width else t[: width - 1] + "…"


def _place_beside(dialog: QDialog, parent) -> None:
    """To the right, so the map stays in view while the sheet is open."""
    if parent is not None:
        g = parent.geometry()
        dialog.move(max(g.left(), g.right() - dialog.width() - 24), g.top() + 70)


def counts_line(changes: List[Dict[str, Any]]) -> str:
    tally: Dict[str, int] = {}
    for c in changes:
        tally[c["kind"]] = tally.get(c["kind"], 0) + 1
    parts = []
    for kind in ("new", "changed", "merged", "deleted", "incoming", "conflict"):
        if tally.get(kind):
            parts.append(f'<span style="color:{KIND_COLOURS[kind]}">●</span> {tally[kind]} {LABEL[kind].lower()}')
    return "&nbsp;&nbsp;&nbsp;".join(parts)


class ReviewDialog(QDialog):
    """Every change as a list, and as outlines on the map. Nothing is sent until Send."""

    def __init__(self, parent, canvas, layer_name: str, changes: List[Dict[str, Any]], sending: int, receiving: int, merged: int, total: int):
        super().__init__(parent)
        self.setWindowTitle("Review before sending")
        self.resize(440, 560)
        self.canvas = canvas
        self.light = Highlights(canvas)
        self.changes = changes
        deletes = sum(1 for c in changes if c["kind"] == "deleted")
        self.large = deletes > BIG_DELETE or (deletes > 0 and deletes * 2 > max(total, 1))
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        head = QLabel(f"<span style='font-size:15pt;font-weight:600'>Review before sending</span><br><span style='color:gray'>{layer_name}</span>")
        lay.addWidget(head)
        self.summary = QLabel(counts_line(changes))
        lay.addWidget(self.summary)
        if merged:
            note = QLabel(f"{merged} of these {'was' if merged == 1 else 'were'} also changed on the server, in other fields. Both sets of changes are kept.")
            note.setWordWrap(True)
            note.setStyleSheet("color: gray")
            lay.addWidget(note)
        if self.large:
            warn = QLabel(f"<b>This deletes {deletes} features for everyone.</b> Check that you meant to.")
            warn.setWordWrap(True)
            warn.setStyleSheet("color: #b42318; background: rgba(212,85,75,0.12); padding: 8px; border-radius: 6px")
            lay.addWidget(warn)
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Feature", "What"])
        self.tree.setRootIsDecorated(False)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        for c in changes:
            what = LABEL[c["kind"]]
            bits = (["shape"] if c["shape"] and c["kind"] in ("changed", "merged") else []) + c["fields"][:3] + (["…"] if len(c["fields"]) > 3 else [])
            if c["kind"] in ("incoming", "conflict"):
                what = c["detail"].capitalize()
            elif bits:
                what += ": " + ", ".join(bits)
            item = QTreeWidgetItem([c["name"], what])
            item.setForeground(0, QBrush(QColor(KIND_COLOURS[c["kind"]])))
            item.setData(0, Qt.ItemDataRole.UserRole, c)
            self.tree.addTopLevelItem(item)
            self.light.add(c["at"], c["kind"])
        self.tree.currentItemChanged.connect(self._pick)
        lay.addWidget(self.tree, 1)
        buttons = QDialogButtonBox()
        self.send = QPushButton(self._label(sending, receiving, deletes if self.large else 0))
        self.send.setDefault(not self.large)
        if self.large:
            self.send.setStyleSheet("QPushButton { background: #d4554b; color: white; padding: 6px 14px; border-radius: 4px }")
        cancel = QPushButton("Cancel")
        cancel.setDefault(self.large)
        buttons.addButton(cancel, QDialogButtonBox.ButtonRole.RejectRole)
        buttons.addButton(self.send, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.finished.connect(lambda _r: self.light.clear())
        _place_beside(self, parent)

    @staticmethod
    def _label(sending: int, receiving: int, deleting: int) -> str:
        if deleting:
            return f"Delete {deleting} and sync"
        if sending and receiving:
            return f"Send {sending} change{'' if sending == 1 else 's'} and get {receiving} update{'' if receiving == 1 else 's'}"
        if sending:
            return f"Send {sending} change" + ("" if sending == 1 else "s")
        return f"Get {receiving} update" + ("" if receiving == 1 else "s")

    def _pick(self, item, _old) -> None:
        if item is not None:
            c = item.data(0, Qt.ItemDataRole.UserRole)
            self.light.zoom(c["at"])


class ConflictDialog(QDialog):
    """Pick, for each thing that clashed, whose version to keep. Nothing is chosen for you."""

    def __init__(self, parent, canvas, conflicts: List[Dict[str, Any]]):
        super().__init__(parent)
        self.setWindowTitle("Changed in both places")
        self.resize(780, 480)
        self.conflicts = conflicts
        self.canvas = canvas
        self.light = Highlights(canvas)
        self.picks: Dict[str, Dict[str, Any]] = {c["id"]: {"fields": {}, "geometry": None, "whole": None} for c in conflicts}
        self.groups: Dict[str, List[QButtonGroup]] = {}
        outer = QVBoxLayout(self)
        intro = QLabel("These features were changed here and on the server. Everything that does not clash is already merged. Choose whose version to keep for what does.")
        intro.setWordWrap(True)
        outer.addWidget(intro)
        split = QSplitter()
        self.list = QListWidget()
        for c in conflicts:
            item = QListWidgetItem(c["name"])
            item.setData(Qt.ItemDataRole.UserRole, c["id"])
            self.list.addItem(item)
        self.detail = QScrollArea()
        self.detail.setWidgetResizable(True)
        self.detail.setFrameShape(QFrame.Shape.NoFrame)
        split.addWidget(self.list)
        split.addWidget(self.detail)
        split.setStretchFactor(1, 1)
        split.setSizes([200, 560])
        outer.addWidget(split, 1)
        row = QHBoxLayout()
        self.all_mine, self.all_theirs = QPushButton("Keep mine for all"), QPushButton("Keep the server's for all")
        self.all_mine.clicked.connect(lambda: self._all(MINE))
        self.all_theirs.clicked.connect(lambda: self._all(THEIRS))
        row.addWidget(self.all_mine)
        row.addWidget(self.all_theirs)
        row.addStretch(1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.apply = self.buttons.addButton("Apply", QDialogButtonBox.ButtonRole.AcceptRole)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        row.addWidget(self.buttons)
        outer.addLayout(row)
        self.list.currentItemChanged.connect(lambda cur, _o: cur and self._show(cur.data(Qt.ItemDataRole.UserRole)))
        self.finished.connect(lambda _r: self.light.clear())
        if conflicts:
            self.list.setCurrentRow(0)
        _place_beside(self, parent)

    # ------------------------------------------------------------ one conflict
    def _show(self, fid: str) -> None:
        c = next(x for x in self.conflicts if x["id"] == fid)
        self.light.clear()
        mine, theirs = (c["local"] or {}), (c["server"] or {})
        self.light.add(mine.get("geometry"), "mine", strong=True)
        self.light.add(theirs.get("geometry"), "theirs", strong=True)
        self.light.zoom(mine.get("geometry") or theirs.get("geometry"))
        page = QWidget()
        grid = QGridLayout(page)
        grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        grid.addWidget(QLabel(f"<span style='font-size:13pt;font-weight:600'>{c['name']}</span>"), 0, 0, 1, 4)
        groups: List[QButtonGroup] = []
        if c["kind"] == "both":
            for col, t in enumerate(("", "Mine", "Server's", "Keep")):
                grid.addWidget(QLabel(f"<span style='color:gray'>{t}</span>"), 1, col)
            r = 2
            if c["geometry_clash"]:
                r = self._row(grid, r, "Shape", "moved here", "moved on the server", ("geometry", None), c["id"], groups)
            base_props, their_props = mine.get("properties") or {}, theirs.get("properties") or {}
            for k in c["fields"]:
                r = self._row(grid, r, k, _shown(base_props.get(k)), _shown(their_props.get(k)), ("fields", k), c["id"], groups)
            auto = [k for k in c["auto"]]
            if auto or (c["mine_geometry"] is not None and not c["geometry_clash"]):
                kept = (["shape"] if c["mine_geometry"] is not None and not c["geometry_clash"] else []) + auto
                note = QLabel(f"Your changes to {', '.join(kept)} do not clash and are kept.")
                note.setStyleSheet("color: gray")
                note.setWordWrap(True)
                grid.addWidget(note, r, 0, 1, 4)
        else:
            text = "Deleted on the server, but changed here." if c["kind"] == "deleted_there" else "Deleted here, but changed on the server."
            grid.addWidget(QLabel(text), 1, 0, 1, 4)
            keep = ("Add it back to the server", "Delete it here too") if c["kind"] == "deleted_there" else ("Delete it on the server", "Keep the server's copy")
            g = QButtonGroup(page)
            for i, (label, v) in enumerate(zip(keep, (MINE, THEIRS))):
                b = QRadioButton(label)
                b.setChecked(self.picks[c["id"]]["whole"] == v)
                b.toggled.connect(lambda on, v=v, fid=c["id"]: on and self.picks[fid].__setitem__("whole", v))
                g.addButton(b)
                grid.addWidget(b, 2 + i, 0, 1, 4)
            groups.append(g)
        self.groups[c["id"]] = groups
        self.detail.setWidget(page)

    def _row(self, grid, r: int, name: str, mine: str, theirs: str, slot, fid: str, groups: List[QButtonGroup]) -> int:
        grid.addWidget(QLabel(f"<b>{name}</b>"), r, 0)
        grid.addWidget(QLabel(mine), r, 1)
        grid.addWidget(QLabel(theirs), r, 2)
        cell, lay, g = QWidget(), QHBoxLayout(), QButtonGroup(self)
        cell.setLayout(lay)
        lay.setContentsMargins(0, 0, 0, 0)
        now = self.picks[fid]["geometry"] if slot[0] == "geometry" else self.picks[fid]["fields"].get(slot[1])
        for label, v in (("Mine", MINE), ("Server's", THEIRS)):
            b = QRadioButton(label)
            b.setChecked(now == v)
            b.toggled.connect(lambda on, v=v: on and self._set(fid, slot, v))
            g.addButton(b)
            lay.addWidget(b)
        grid.addWidget(cell, r, 3)
        groups.append(g)
        return r + 1

    def _set(self, fid: str, slot, v: str) -> None:
        if slot[0] == "geometry":
            self.picks[fid]["geometry"] = v
        else:
            self.picks[fid]["fields"][slot[1]] = v

    def _all(self, v: str) -> None:
        for c in self.conflicts:
            p = self.picks[c["id"]]
            p["whole"] = v
            p["geometry"] = v if c.get("geometry_clash") else None
            p["fields"] = {k: v for k in c.get("fields") or []}
        cur = self.list.currentItem()
        if cur is not None:
            self._show(cur.data(Qt.ItemDataRole.UserRole))

    def choices(self) -> Dict[str, Any]:
        """Only what was decided. A feature with something left open is not included."""
        out: Dict[str, Any] = {}
        for c in self.conflicts:
            p = self.picks[c["id"]]
            if c["kind"] != "both":
                if p["whole"]:
                    out[c["id"]] = p["whole"]
            elif all(k in p["fields"] for k in c["fields"]) and (not c["geometry_clash"] or p["geometry"]):
                out[c["id"]] = {"geometry": p["geometry"], "fields": dict(p["fields"])}
        return out


def summary(plan: Plan) -> str:
    def n(k: int, what: str) -> str:
        return f"{k} {what}{'' if k == 1 else 's'}"

    send = [t for k, t in ((len(plan.create), n(len(plan.create), "new feature")), (len(plan.update), n(len(plan.update), "changed feature")), (len(plan.delete), n(len(plan.delete), "deletion"))) if k]
    get = [t for k, t in ((len(plan.pull), n(len(plan.pull), "feature")), (len(plan.drop), n(len(plan.drop), "deletion"))) if k]
    lines = ["Send to the server: " + (", ".join(send) or "nothing") + ".", "Receive: " + (", ".join(get) or "nothing new") + "."]
    if plan.conflicts:
        lines.append(f"Left to decide: {len(plan.conflicts)}.")
    if plan.invalid:
        lines.append(f"Cannot be sent: {len(plan.invalid)} ({plan.invalid[0]['reason']}).")
    return "\n".join(lines)
