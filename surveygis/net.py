"""Requests through QGIS, so its proxy and certificate settings apply."""

from __future__ import annotations

from typing import Dict, Optional, Tuple

from qgis.core import QgsNetworkAccessManager
from qgis.PyQt.QtCore import QBuffer, QByteArray, QEventLoop, QIODevice, QTimer, QUrl
from qgis.PyQt.QtNetwork import QNetworkReply, QNetworkRequest

from .core.client import ConnectionProblem

TIMEOUT_MS = 60000


def qgis_transport(method: str, url: str, headers: Dict[str, str], body: Optional[bytes]) -> Tuple[int, Dict[str, str], bytes]:
    req = QNetworkRequest(QUrl(url))
    for k, v in headers.items():
        req.setRawHeader(k.encode(), v.encode())
    A = QNetworkRequest.Attribute
    req.setAttribute(A.CacheLoadControlAttribute, QNetworkRequest.CacheLoadControl.AlwaysNetwork)
    req.setAttribute(A.CacheSaveControlAttribute, False)  # nothing of a survey is left in the web cache
    # A redirect to another host would carry the sign-in with it.
    req.setAttribute(A.RedirectPolicyAttribute, QNetworkRequest.RedirectPolicy.SameOriginRedirectPolicy)
    buf = QBuffer()
    buf.setData(QByteArray(body or b""))
    buf.open(QIODevice.OpenModeFlag.ReadOnly)
    nam = QgsNetworkAccessManager.instance()
    reply = nam.get(req) if method == "GET" else nam.sendCustomRequest(req, method.encode(), buf)
    loop, timer = QEventLoop(), QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(reply.abort)
    reply.finished.connect(loop.quit)
    timer.start(TIMEOUT_MS)
    if not reply.isFinished():
        loop.exec()
    timer.stop()
    status = reply.attribute(A.HttpStatusCodeAttribute)
    raw = bytes(reply.readAll())
    got = {bytes(k).decode("latin-1").lower(): bytes(reply.rawHeader(k)).decode("latin-1") for k in reply.rawHeaderList()}
    error, text = reply.error(), reply.errorString()
    reply.deleteLater()
    if status is None or (error != QNetworkReply.NetworkError.NoError and int(status) < 400):
        raise ConnectionProblem(text or "no answer")  # none, or cut off part-way
    return int(status), got, raw
