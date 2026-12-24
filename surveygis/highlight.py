"""Temporary outlines on the map while a sheet is open. They vanish when it closes."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsGeometry, QgsProject, QgsRectangle
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtGui import QColor

from .local import _wkt

KIND_COLOURS = {"new": "#1e9e5a", "changed": "#0b57d0", "merged": "#0b57d0", "deleted": "#d4554b", "incoming": "#e8a33d", "conflict": "#8a3ffc", "mine": "#0b57d0", "theirs": "#e8a33d"}


class Highlights:
    def __init__(self, canvas):
        self.canvas = canvas
        self.bands: List[QgsRubberBand] = []

    def _geometry(self, geojson: Optional[Dict[str, Any]]) -> Optional[QgsGeometry]:
        if not geojson or not geojson.get("coordinates"):
            return None
        g = QgsGeometry.fromWkt(_wkt(geojson))
        if g.isNull():
            return None
        crs = self.canvas.mapSettings().destinationCrs()
        if crs.isValid() and crs.authid() != "EPSG:4326":
            g.transform(QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), crs, QgsProject.instance()))
        return g

    def add(self, geojson: Optional[Dict[str, Any]], kind: str, strong: bool = False) -> bool:
        g = self._geometry(geojson)
        if g is None:
            return False
        band = QgsRubberBand(self.canvas, g.type())
        colour = QColor(KIND_COLOURS.get(kind, "#0b57d0"))
        band.setColor(colour)
        fill = QColor(colour)
        fill.setAlpha(110 if strong else 45)
        band.setFillColor(fill)
        band.setWidth(4 if strong else 2)
        band.setIconSize(11 if strong else 7)
        band.setToGeometry(g, None)
        self.bands.append(band)
        return True

    def zoom(self, geojson: Optional[Dict[str, Any]]) -> None:
        g = self._geometry(geojson)
        if g is None:
            return
        box: QgsRectangle = g.boundingBox()
        pad = max(box.width(), box.height()) * 0.6 or self.canvas.extent().width() * 0.02
        box.grow(pad)
        self.canvas.setExtent(box)
        self.canvas.refresh()

    def clear(self) -> None:
        for b in self.bands:
            self.canvas.scene().removeItem(b)
        self.bands = []
        self.canvas.refresh()
