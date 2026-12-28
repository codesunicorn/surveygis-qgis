"""SurveyGIS for QGIS: add a layer to the map, edit it with any QGIS tool, sync both ways."""

from __future__ import annotations

import hashlib
import os
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Tuple

from qgis.core import Qgis, QgsApplication, QgsProject, QgsSettings
from qgis.PyQt.QtCore import QCoreApplication, Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QAction,
    QComboBox,
    QDockWidget,
    QFormLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .core.client import ApiError, Client, ConnectionProblem, MfaRequired
from .core.model import family, map_rights
from .core.sync import adopt_unsure, apply_plan, keep_deleted, make_plan, settle
from .core.status import changes_of
from .dialogs import ConflictDialog, ReviewDialog, summary
from .local import Copy, LocalError, folder_of
from .net import qgis_transport

NAME = "SurveyGIS"
DEFAULT_SERVER = "https://api.surveygis.in"


class SurveyGISPlugin:
    def __init__(self, iface):
        self.iface = iface
        self.client: Optional[Client] = None
        self.dock: Optional[QDockWidget] = None
        self.action: Optional[QAction] = None
        self.sync_action: Optional[QAction] = None
        self.orgs: List[Dict[str, Any]] = []
        self.projects: List[Dict[str, Any]] = []
        self.layers: List[Dict[str, Any]] = []
        self.busy = False

    # ------------------------------------------------------------ window
    def initGui(self):
        icon = QIcon(os.path.join(os.path.dirname(__file__), "icon.svg"))
        self.action = QAction(icon, NAME, self.iface.mainWindow())
        self.action.setCheckable(True)
        self.action.triggered.connect(lambda on: self.dock.setVisible(on))
        self.iface.addToolBarIcon(self.action)
        self.sync_action = QAction("Sync this layer", self.iface.mainWindow())
        self.sync_action.triggered.connect(self.sync)
        for a in (self.action, self.sync_action):
            self.iface.addPluginToWebMenu(NAME, a)
        self.dock = QDockWidget(NAME, self.iface.mainWindow())
        self.dock.setObjectName("SurveyGISDock")
        body = QWidget()
        col = QVBoxLayout(body)
        self.pages = QStackedWidget()
        self.pages.addWidget(self._sign_in_page())
        self.pages.addWidget(self._work_page())
        col.addWidget(self.pages)
        col.addWidget(QLabel("What happened"))
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        col.addWidget(self.log, 1)
        self.dock.setWidget(body)
        self.dock.visibilityChanged.connect(self.action.setChecked)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)

    def unload(self):
        if self.client:
            self.client.access = self.client.refresh = None
            self.client = None
        for a in (self.action, self.sync_action):
            if a:
                self.iface.removePluginWebMenu(NAME, a)
        if self.action:
            self.iface.removeToolBarIcon(self.action)
        if self.dock:
            self.iface.removeDockWidget(self.dock)
            self.dock.deleteLater()
        self.dock = self.action = self.sync_action = None

    def _sign_in_page(self) -> QWidget:
        s = QgsSettings()
        w = QWidget()
        f = QFormLayout(w)
        self.server = QLineEdit(s.value("surveygis/server", DEFAULT_SERVER))
        self.ident = QLineEdit(s.value("surveygis/ident", ""))
        self.ident.setPlaceholderText("Email or mobile number")
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.returnPressed.connect(self.sign_in)
        self.sign_in_btn = QPushButton("Sign in")
        self.sign_in_btn.clicked.connect(self.sign_in)
        f.addRow("Server", self.server)
        f.addRow("Sign in as", self.ident)
        f.addRow("Password", self.password)
        f.addRow(self.sign_in_btn)
        return w

    def _work_page(self) -> QWidget:
        w = QWidget()
        col = QVBoxLayout(w)
        self.who = QLabel()
        self.who.setWordWrap(True)
        col.addWidget(self.who)
        f = QFormLayout()
        self.org_box, self.project_box, self.layer_box = QComboBox(), QComboBox(), QComboBox()
        self.org_box.activated.connect(lambda _i: self.guard(self._load_projects))
        self.project_box.activated.connect(lambda _i: self.guard(self._load_layers))
        f.addRow("Organisation", self.org_box)
        f.addRow("Project", self.project_box)
        f.addRow("Layer", self.layer_box)
        col.addLayout(f)
        self.add_btn = QPushButton("Add to map")
        self.add_btn.clicked.connect(lambda _=False: self.guard(self.add_to_map))
        self.sync_btn = QPushButton("Sync the selected layer")
        self.sync_btn.clicked.connect(lambda _=False: self.sync())
        self.out_btn = QPushButton("Sign out")
        self.out_btn.clicked.connect(self.sign_out)
        for b in (self.add_btn, self.sync_btn, self.out_btn):
            col.addWidget(b)
        col.addStretch(1)
        return w

    # ------------------------------------------------------------ helpers
    def say(self, text: str, level=None) -> None:
        self.log.appendPlainText(f"{time.strftime('%H:%M')}  {text}")
        if level is not None:
            self.iface.messageBar().pushMessage(NAME, text, level)

    def guard(self, fn: Callable[[], Any]) -> Any:
        """One thing at a time; a problem is told in words and never as a traceback."""
        if self.busy:
            return None
        self.busy = True
        if self.dock:
            self.dock.widget().setEnabled(False)
        try:
            return fn()
        except (ApiError, ConnectionProblem, LocalError, ValueError) as e:
            text = f"No connection: {e}" if isinstance(e, ConnectionProblem) else str(e)
            self.say(text, Qgis.MessageLevel.Warning)
            if isinstance(e, ApiError) and e.code == "signed_out":
                self._show_sign_in()
        finally:
            self.busy = False
            if self.dock:
                self.dock.widget().setEnabled(True)
        return None

    def ask(self, title: str, text: str, yes: str, danger: bool = False) -> bool:
        box = QMessageBox(self.iface.mainWindow())
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Icon.Warning if danger else QMessageBox.Icon.Question)
        go = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
        stop = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(stop if danger else go)
        box.exec()
        return box.clickedButton() is go

    # ------------------------------------------------------------ sign in
    def sign_in(self):
        self.guard(self._sign_in)

    def _sign_in(self):
        password = self.password.text()
        client = Client(self.server.text(), qgis_transport, _nap)
        if not self.ident.text().strip() or not password:
            raise ValueError("Enter your email or mobile number, and your password.")
        try:
            client.login(self.ident.text(), password)
        except MfaRequired as m:
            code, ok = QInputDialog.getText(self.iface.mainWindow(), NAME, "Code from your authenticator app, or a recovery code")
            if not ok:
                return
            client.verify(m.token, code)
        finally:
            self.password.clear()
        s = QgsSettings()
        s.setValue("surveygis/server", client.base)
        s.setValue("surveygis/ident", self.ident.text().strip())
        self.client = client  # kept in memory only: closing QGIS signs out
        self.who.setText(f"Signed in as {client.user.get('name') or client.user.get('email') or self.ident.text()}")
        self.pages.setCurrentIndex(1)
        self.orgs = client.orgs()
        _fill(self.org_box, self.orgs)
        self._load_projects()
        if not self.orgs:
            self.say("This account belongs to no organisation yet.")

    def sign_out(self):
        def go():
            if self.client:
                self.client.logout()
            self.log.clear()
            self._show_sign_in()

        self.guard(go)

    def _show_sign_in(self):
        self.client = None
        self.pages.setCurrentIndex(0)

    # ------------------------------------------------------------ catalogue
    def _pick(self, box: QComboBox, items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        i = box.currentIndex()
        return items[i] if 0 <= i < len(items) else None

    def _load_projects(self):
        org = self._pick(self.org_box, self.orgs)
        self.projects = self.client.projects(org["id"]) if self.client and org else []
        _fill(self.project_box, self.projects)
        self._load_layers()

    def _load_layers(self):
        org, project = self._pick(self.org_box, self.orgs), self._pick(self.project_box, self.projects)
        self.layers = self.client.layers(org["id"], project["id"]) if self.client and org and project else []
        _fill(self.layer_box, self.layers, lambda x: f"{x.get('name')} ({x.get('feature_count')})" if x.get("feature_count") is not None else x.get("name"))

    def _rights(self, org: str, project: str) -> Tuple[bool, bool]:
        """May this account change the map of this project, and delete from it."""
        return map_rights(self.client.project(org, project))

    # ------------------------------------------------------------ add to map
    def _folder(self, server: str, layer_id: str) -> str:
        host = urllib.parse.urlsplit(server).netloc.replace(":", "_")
        # Each account has its own copy: what one may see, another may not.
        who = hashlib.sha256(str((self.client.user or {}).get("id") or self.ident.text()).encode()).hexdigest()[:10]
        return os.path.join(QgsApplication.qgisSettingsDirPath(), "surveygis", host, who, layer_id)

    def add_to_map(self):
        org, project, layer = self._pick(self.org_box, self.orgs), self._pick(self.project_box, self.projects), self._pick(self.layer_box, self.layers)
        if not self.client or not (org and project and layer):
            raise ValueError("Choose an organisation, a project and a layer.")
        folder = self._folder(self.client.base, layer["id"])
        editable, deletable = self._rights(org["id"], project["id"])
        if os.path.exists(folder):
            copy = Copy(folder)
            self.say(f"Opened the copy of {layer.get('name')} already on this computer. Sync it to get the latest.")
        else:
            os.makedirs(os.path.dirname(folder), exist_ok=True)
            features = self.client.features(org["id"], layer["id"])
            copy = Copy.make(folder, self.client.base, org, project, layer, features, self.client.forms(org["id"], project["id"], layer["id"]))
            other = sum(1 for f in features if not family(f.get("geometry")))
            self.say(f"Added {layer.get('name')}: {len(features) - other} features." + (f" {other} have a shape QGIS cannot edit here; they stay on the server untouched." if other else ""))
        vls = copy.map_layers(editable)
        copy.close()
        open_now = {vl.source() for vl in QgsProject.instance().mapLayers().values()}
        new = [vl for vl in vls if vl.source() not in open_now]
        if not new:
            raise ValueError("This layer is already on the map.")
        QgsProject.instance().addMapLayers(new)
        if not editable:
            self.say("Your role may only look at the map of this project, so the layer is read-only.")
        elif not deletable:
            self.say("In this project you may add and change features, but not delete them.")

    # ------------------------------------------------------------ sync
    def sync(self, *_):
        self.guard(self._sync)

    def _sync(self):
        folder = folder_of(self.iface.activeLayer())
        if not folder:
            raise ValueError("Select a SurveyGIS layer in the Layers panel first.")
        if not self.client:
            self.dock.show()
            raise ValueError("Sign in first.")
        siblings = [vl for vl in QgsProject.instance().mapLayers().values() if folder_of(vl) == folder]
        if any(vl.isEditable() for vl in siblings):
            raise ValueError("Save your edits and stop editing the layer, then sync.")
        copy = Copy(folder)
        try:
            m = copy.meta
            if m["server"] != self.client.base:
                raise ValueError(f"This layer belongs to {m['server']}. Sign in there to sync it.")
            editable, deletable = self._rights(m["org"], m["project"])
            server = self.client.features(m["org"], m["layer"])
            server = [f for f in server if family(f.get("geometry"))]
            found = adopt_unsure(copy, copy.base.all(), server, lambda: self.client.knows_client_id(m["org"], m["layer"]))
            if found:
                self.say(f"{found} sent earlier had arrived; they are not sent again.")
            fresh = copy.extend(server)
            if fresh:
                self.say("New fields from the server: " + ", ".join(fresh) + ".")
            plan = make_plan(copy.base.all(), copy.records(), server, m["geometry_type"])
            if not editable and (plan.uploads or plan.conflicts):
                self.say("Your role may not change this project: your edits stay on this computer.")
                plan.create, plan.update, plan.delete, plan.conflicts, plan.invalid = [], [], [], [], []
            elif not deletable and (back := keep_deleted(plan)):
                self.say(f"{back} {'feature you removed was' if back == 1 else 'features you removed were'} put back: your role may not delete from this project.")
            if plan.conflicts:
                d = ConflictDialog(self.iface.mainWindow(), self.iface.mapCanvas(), plan.conflicts)
                if not d.exec():
                    self.say("Nothing was synced.")
                    return
                settle(plan, d.choices())
            if not plan.uploads and not plan.downloads:
                text = "Already up to date." if not (plan.conflicts or plan.invalid) else summary(plan)
                self.say(text, Qgis.MessageLevel.Info)
                return
            if plan.uploads:
                rv = ReviewDialog(self.iface.mainWindow(), self.iface.mapCanvas(), str(m.get("layer_name")), changes_of(plan, copy.base.all()),
                                  plan.uploads, plan.downloads, plan.merged, len(copy.base.all()))
                if not rv.exec():
                    self.say("Nothing was synced.")
                    return
            bar = QProgressDialog("Syncing…", "Stop", 0, plan.uploads + plan.downloads, self.iface.mainWindow())
            bar.setWindowModality(Qt.WindowModality.ApplicationModal)
            bar.setMinimumDuration(400)

            def progress(i: int, n: int) -> bool:
                bar.setValue(i)
                QCoreApplication.processEvents()
                return not bar.wasCanceled()

            try:
                res = apply_plan(self.client, m["org"], m["layer"], plan, copy, progress)
            finally:
                bar.reset()
                bar.deleteLater()
            for vl in siblings:
                vl.dataProvider().reloadData()
                vl.updateFields()
                vl.updateExtents()
                vl.triggerRepaint()
            self.say(res.text(), Qgis.MessageLevel.Warning if (res.failed or res.stopped or res.conflicts) else Qgis.MessageLevel.Success)
        finally:
            copy.close()


def _fill(box: QComboBox, items: List[Dict[str, Any]], text: Callable[[Dict[str, Any]], Any] = lambda x: x.get("name")) -> None:
    box.clear()
    for x in items:
        box.addItem(str(text(x) or x.get("id")))


def _nap(seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QCoreApplication.processEvents()
        time.sleep(0.05)


def summary_of(review) -> list:
    """The names a review sheet lists, for tests and logs."""
    return [review.tree.topLevelItem(i).text(0) for i in range(review.tree.topLevelItemCount())]
