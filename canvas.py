"""
canvas.py

Custom QGIS map canvas for the Sigrid SWM plugin.


This module implements QgsSgdSwmCanvas, a specialized canvas class for stereoscopic visualization.
The mirror canvas synchronizes:
    - Extent, layers, and cursor with the main canvas
    - Items of type QgsMapCanvasItem (including standard QgsRubberBand and QgsVertexMarker)
    - Stereo filters and 3D transformations

Known limitation:
    - Rubber bands from standard tools (such as Measure) are synchronized and visible in the stereo canvases.
    - Temporary rubber bands from digitizing tools (polyline, polygon, etc.) are NOT synchronized nor accessible, because QGIS manages them privately inside QgsMapToolCapture and does not expose them as QgsMapCanvasItem in the main scene.
    - Therefore, the last in-progress segment during digitizing will not be visible in the stereo canvases until the vertex is completed.

This limitation is structural in QGIS and cannot be solved generically or stably without fragile, tool-specific code.

The canvas does not handle network requests, WMS headers, or mathematical transformation parsing; those responsibilities belong to the window controller and expression functions.

QGIS Main Canvas
    ├── mouse (source)
  ├── zoom
    ├── layers
    └── signals
        ↓
QgsSgdSwmCanvas (plugin)
    ├── Z (internal view state)
    ├── transformation
    ├── projected cursor
  └── render
"""
from qgis.core import QgsMessageLog, Qgis  # for debug messages.
from qgis.gui import QgsMapCanvas, QgsVertexMarker, QgsRubberBand, QgsMapCanvasItem
from qgis.core import QgsWkbTypes, QgsGeometry, QgsRasterLayer, QgsVectorLayer, QgsPoint, QgsPointXY, QgsFeatureRequest
from qgis.core import QgsRectangle
from qgis.core import QgsSymbol, QgsSingleSymbolRenderer, QgsGeometryGeneratorSymbolLayer
from qgis.core import QgsCoordinateTransform, QgsCoordinateReferenceSystem, QgsProject
from qgis.PyQt.QtGui import QColor, QWheelEvent, QImage, QPainter, QPixmap, QPen, QTransform
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtWidgets import QLabel
from typing import Optional, Any, Dict, List, Tuple
import os
import hashlib
import re
import math
import numpy as np

# SWM libraries
from .transform import TrfWldToPrjPln
from .utils import is_sgd_swm_layer, is_z_layer
from .expressions.perspective_swm_transform import read_perspective, read_projective, world_to_photo, photo_to_proj


# Class Sigrid SWM slave (mirrored) canvas transformed from the main QGIS canvas

class QgsSgdSwmCanvas(QgsMapCanvas):
    FILTER_NONE = 0
    FILTER_RED = 1
    FILTER_CYAN = 2
    FILTER_EVEN = 3
    FILTER_ODD = 4

    def __init__(self, is_left: bool, qgis_main_canvas, filter: int = FILTER_NONE, parent: Optional[Any] = None):
        super(QgsSgdSwmCanvas, self).__init__(parent)
 
        self.parent = parent
        self.qgis_main_canvas = qgis_main_canvas
        self.is_left = is_left
        self.filter = filter

        # Transformation world to projection plane for this canvas eye
        self.trf_wld2prp = None
        self._flight_crs: Optional[QgsCoordinateReferenceSystem] = None
        # Raw-header signature of the last applied photogrammetric transform.
        # Used to detect photo-model changes so the window can recompute extents.
        self._last_wms_transform_signature: Optional[Tuple[str, ...]] = None

        # Cursor marker (must be created before item synchronization)
        # Two overlapped markers create a black outline with white center.
        self.cursor_marker = QgsVertexMarker(self)
        self.cursor_marker.setColor(QColor(Qt.GlobalColor.black))
        self.cursor_marker.setIconSize(10)
        self.cursor_marker.setIconType(QgsVertexMarker.ICON_CROSS)
        self.cursor_marker.setPenWidth(5)

        self.cursor_marker_inner = QgsVertexMarker(self)
        self.cursor_marker_inner.setColor(QColor(Qt.GlobalColor.white))
        self.cursor_marker_inner.setIconSize(10)
        self.cursor_marker_inner.setIconType(QgsVertexMarker.ICON_CROSS)
        self.cursor_marker_inner.setPenWidth(2)

        # Map canvas items synchronization (after creating cursor_marker)
        self.synced_items: Dict[QgsMapCanvasItem, QgsMapCanvasItem] = {}  # main_item -> synced_item
        self.sync_in_progress = False  # Prevent concurrent synchronizations
        # Per-rubber-band fixed-vertex Z values for stereo visualization.
        # The dynamic last vertex (if any) uses current cursor Z.
        self.rubber_band_fixed_z: Dict[QgsMapCanvasItem, List[float]] = {}
        self.rubber_band_fixed_xy: Dict[QgsMapCanvasItem, List[QgsPointXY]] = {}
        self.rubber_band_projected_fixed_xy: Dict[QgsMapCanvasItem, List[QgsPointXY]] = {}
        self.rubber_band_last_dynamic_z: Dict[QgsMapCanvasItem, float] = {}
        self.rubber_band_z_by_geom_hash: Dict[str, List[float]] = {}
        self.vertex_marker_fixed_z: Dict[QgsMapCanvasItem, float] = {}
        self.vertex_marker_last_center: Dict[QgsMapCanvasItem, QgsPointXY] = {}
        self.vertex_marker_rb_match: Dict[QgsMapCanvasItem, Tuple[QgsRubberBand, int]] = {}
        # Item sync stays closed until the window releases its startup semaphore:
        # syncing main-canvas items into a half-constructed canvas crashes Qt.
        self._canvas_items_sync_active = False
        self._canvas_items_signals_connected = False
        self._canvas_items_sync_timer = QTimer(self)
        self._canvas_items_sync_timer.setSingleShot(True)
        self._canvas_items_sync_timer.setInterval(16)
        self._canvas_items_sync_timer.timeout.connect(self._sync_canvas_items)

        self.layer_swm = None
        self.layers_z = []
        self._swm_layer_cache: Dict[str, QgsRasterLayer] = {}
        self._z_layer_cache: Dict[str, QgsVectorLayer] = {}
        self.limits = None
        self._pending_limits_update = False
        self.show_main_canvas_limits = True  # Whether the main canvas extent rectangle is drawn
        self.z_text = ""  # Z cursor text
        self.show_z_text_overlay = True  # Whether the Z label overlay is drawn
        self._z_text_world_anchor_xy: Optional[QgsPointXY] = None
        self._last_rendered_buffer: Optional[QImage] = None
        self._last_base_buffer: Optional[QImage] = None
        self._last_composed_overlay_buffer: Optional[QImage] = None
        self._in_paint_event = False
        # Deferred Z-layer update flag: set True when a WMS reply has been processed
        # but _apply_current_transform_to_z_layers() hasn't been called yet.
        # The actual triggerRepaint() is deferred to _on_own_canvas_refreshed so that
        # the WMS layer image is already cached, preventing a second WMS request.
        self._pending_z_update = False
        self._north_arrow_pixmap = QPixmap(os.path.join(os.path.dirname(__file__), "icons", "north_arrow.svg"))
        self._render_hold_overlay = QLabel(self.viewport())
        self._render_hold_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._render_hold_overlay.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._render_hold_overlay.setScaledContents(True)
        self._render_hold_overlay.hide()

        overlay_color = QColor(Qt.GlobalColor.white) if self.filter != self.FILTER_NONE else QColor(0, 0, 0, 0)
        self.setCanvasColor(overlay_color)
        # Keep rendered layer images cached so vector-only visibility toggles
        # do not force unnecessary WMS requests when extent is unchanged.
        self.setCachingEnabled(True)

        # In filtered (overlay) modes our paintEvent lives on the canvas widget,
        # not on the viewport.  QgsMapCanvas completes its async tile render by
        # calling viewport().update(), which bypasses our paintEvent and leaves
        # the viewport with unfiltered content.  Re-running our paintEvent after
        # every completed render ensures the filter (interlaced / anaglyph) is
        # always applied.
        # The slot filter is assigned after construction, so this stays connected
        # permanently and _schedule_base_capture decides whether to capture.
        self.mapCanvasRefreshed.connect(self._schedule_base_capture)
        self.renderStarting.connect(self._hold_render_frame)
        self.mapCanvasRefreshed.connect(self._release_render_frame)

        # Deferred Z update: apply geometry expressions after the WMS layer has
        # finished rendering (cache populated), to avoid a second WMS GetMap request.
        self.mapCanvasRefreshed.connect(self._on_own_canvas_refreshed)

        # Keep a cached world anchor for z_text insertion at zoom/pan/resize changes.
        self.extentsChanged.connect(self._update_z_text_world_anchor)
        self.scaleChanged.connect(self._update_z_text_world_anchor)
        QTimer.singleShot(0, self._update_z_text_world_anchor)

        # Signals are attached only now that every attribute exists; the actual
        # syncing still waits for the parent window semaphore.
        self._setup_canvas_items_sync()

    def _parent_sync_blocked(self) -> bool:
        """True while the parent window holds the startup/shutdown semaphore."""
        checker = getattr(self.parent, '_project_sync_blocked', None) if self.parent else None
        try:
            return bool(checker()) if callable(checker) else False
        except Exception:
            return False

    def _is_stereo_projection_active(self) -> bool:
        """Delegates stereo activation to the parent window when available."""
        try:
            if self.parent and hasattr(self.parent, '_is_stereo_projection_active'):
                return bool(self.parent._is_stereo_projection_active())
        except Exception:
            pass
        return True

    def _schedule_base_capture(self):
        """Schedule raw viewport capture after Qt finishes repainting."""
        if self.filter == self.FILTER_NONE:
            return
        QTimer.singleShot(0, self._capture_base_buffer)

    def _uses_split_stereo_layout(self) -> bool:
        """True when the stereo eyes occupy separate canvas panels."""
        return bool(self.parent and getattr(self.parent, 'stereo_id', None) in (3, 5, 6))

    def _hold_render_frame(self):
        """Cover split-layout canvases with their last completed frame while rendering."""
        if not self._uses_split_stereo_layout() or self._render_hold_overlay.isVisible():
            return
        viewport = self.viewport()
        if viewport is None:
            return
        frame = viewport.grab()
        if frame.isNull():
            return
        self._render_hold_overlay.setPixmap(frame)
        self._render_hold_overlay.setGeometry(viewport.rect())
        self._render_hold_overlay.raise_()
        self._render_hold_overlay.show()

    def _release_render_frame(self):
        """Reveal the completed canvas frame after QGIS finishes rendering."""
        if self._uses_split_stereo_layout() and self._render_hold_overlay.isVisible():
            self._render_hold_overlay.hide()

    def _capture_base_buffer(self):
        """Capture the latest raw map image from viewport (no custom paintEvent post-processing)."""
        if self._parent_sync_blocked():
            return
        try:
            viewport = self.viewport()
            if viewport is None:
                return

            # Deterministic per-eye source: render this canvas off-screen.
            # Avoid viewport.grab() in stacked overlay layouts because it can
            # capture the already-composited stack instead of this eye frame.
            base = self._render_base_canvas_buffer()

            # Conservative fallback when off-screen render fails.
            if base.isNull() or base.width() <= 0 or base.height() <= 0 or not self._image_has_visible_pixels(base):
                visibility_state = self._stash_cursor_marker_visibility(False)
                try:
                    pix = viewport.grab()
                finally:
                    self._restore_cursor_marker_visibility(visibility_state)
                if pix and not pix.isNull():
                    grabbed = pix.toImage().convertToFormat(QImage.Format.Format_ARGB32)
                    if self._image_has_visible_pixels(grabbed):
                        # grab() returns the viewport, which excludes the frame. Both eyes
                        # must yield equally sized buffers or composition is discarded.
                        base = grabbed.copy(0, 0, self.width(), self.height())

            if not base.isNull() and base.width() > 0 and base.height() > 0:
                self._last_base_buffer = base
                self._last_rendered_buffer = base
                # Repaint after capture so filters/composition use a stable source frame.
                # In stacked stereo modes the top compositor must repaint when either eye
                # receives a fresh buffer; otherwise it can stay stuck showing only one eye.
                if self._is_overlay_mode():
                    compositor = self._overlay_compositor()
                    if compositor is not None and compositor is not self:
                        compositor.update()
                self.update()
        except Exception:
            pass

    def _image_has_visible_pixels(self, image: QImage) -> bool:
        """Returns True when the image contains at least some visible non-transparent content."""
        try:
            rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
            ptr = rgba.bits()
            ptr.setsize(rgba.sizeInBytes())
            arr = np.frombuffer(ptr, np.uint8).reshape(rgba.height(), rgba.width(), 4)
            return bool(np.any(arr[:, :, 3] > 0))
        except Exception:
            return True

    def _render_base_canvas_buffer(self) -> QImage:
        """Render base map content off-screen without plugin overlays."""
        buffer = QImage(self.size(), QImage.Format.Format_ARGB32)
        buffer.fill(QColor(0, 0, 0, 0))
        visibility_state = self._stash_cursor_marker_visibility(False)
        try:
            painter = QPainter(buffer)
            super().render(painter)
            painter.end()
        finally:
            self._restore_cursor_marker_visibility(visibility_state)
        return buffer

    def _stash_cursor_marker_visibility(self, visible: bool) -> Tuple[bool, bool]:
        """Temporarily toggles live cursor-marker visibility and returns the previous state."""
        outer_visible = False
        inner_visible = False
        try:
            outer_visible = bool(self.cursor_marker.isVisible())
        except Exception:
            outer_visible = False
        try:
            inner_visible = bool(self.cursor_marker_inner.isVisible())
        except Exception:
            inner_visible = False

        try:
            self.cursor_marker.setVisible(visible)
        except Exception:
            pass
        try:
            self.cursor_marker_inner.setVisible(visible)
        except Exception:
            pass

        return (outer_visible, inner_visible)

    def _restore_cursor_marker_visibility(self, visibility_state: Tuple[bool, bool]):
        """Restores live cursor-marker visibility after a temporary capture change."""
        outer_visible, inner_visible = visibility_state
        try:
            self.cursor_marker.setVisible(bool(outer_visible))
        except Exception:
            pass
        try:
            self.cursor_marker_inner.setVisible(bool(inner_visible))
        except Exception:
            pass

    def _best_available_base_buffer(self) -> Optional[QImage]:
        """Returns the best eye-local base frame available without grabbing the stacked viewport."""
        candidates = [self._last_base_buffer, self._last_rendered_buffer]
        for candidate in candidates:
            if candidate is not None and not candidate.isNull() and candidate.width() > 0 and candidate.height() > 0:
                return candidate.copy()

        rendered = self._render_base_canvas_buffer()
        if not rendered.isNull() and rendered.width() > 0 and rendered.height() > 0:
            return rendered
        return None

    def _compose_source_buffer(self) -> Optional[QImage]:
        """Returns a deterministic eye image for overlay composition."""
        image = self._best_available_base_buffer()
        if image is None:
            return None
        self._draw_overlays_on_image(image)
        return image

    # ============================================================================
    # == Cursor in the stereo canvas ==
    # ============================================================================
    def update_cursor(self):
        """
        Reprojects cursor using current XYZ value and updates its position.
        """
        if not self.isVisible():
            return

        # Get cursor position in main canvas coordinates and current Z
        pos = self.qgis_main_canvas.mouseLastXY()
        z = self.parent.z_cursor if self.parent else 0
        point_xy = self.qgis_main_canvas.getCoordinateTransform().toMapCoordinates(pos)
        point_wrl = self._reproject_point_to_world(point_xy)
        
        # Calculate projected position
        if self.trf_wld2prp and self._is_stereo_projection_active():
            pnt_wrl = QgsPoint(point_wrl.x(), point_wrl.y(), z)
            pnt_prj = self.trf_wld2prp.execute_wrl2prp(pnt_wrl)
            if pnt_prj:
                pnt_prj = self._reproject_projection_point(pnt_prj)
                self.cursor_marker.setCenter(pnt_prj)
                self.cursor_marker_inner.setCenter(pnt_prj)
                self.cursor_marker.show()
                self.cursor_marker_inner.show()
                if self.filter != self.FILTER_NONE:
                    self.update()
                return

        source_crs = self.qgis_main_canvas.mapSettings().destinationCrs()
        canvas_crs = self.mapSettings().destinationCrs()
        canvas_point = QgsCoordinateTransform(source_crs, canvas_crs, QgsProject.instance()).transform(point_xy)
        self.cursor_marker.setCenter(canvas_point)
        self.cursor_marker_inner.setCenter(canvas_point)
        self.cursor_marker.show()
        self.cursor_marker_inner.show()
        if self.filter != self.FILTER_NONE:
            self.update()

    def _z_text_insertion_pixel(self) -> Tuple[int, int]:
        """
        Screen insertion anchor for z_text before 3D projection:
        centered horizontally and at 1/10 of viewport height from the bottom.
        """
        x_px = int(self.width() / 2)
        y_px = int(self.height() * 9 / 10)
        return x_px, y_px

    def _update_z_text_world_anchor(self, *_args):
        """
        Updates cached world XY for z_text insertion when scale/extent changes.
        """
        self._z_text_world_anchor_xy = None
        if self.width() <= 0 or self.height() <= 0:
            return

        try:
            coord_transform = self.getCoordinateTransform()
            if not coord_transform:
                return

            x_px, y_px = self._z_text_insertion_pixel()
            projection_anchor_xy = coord_transform.toMapCoordinates(x_px, y_px)
            z_base = float(getattr(self.parent, '_z_proj_plane', 0.0)) if self.parent else 0.0
            if self.trf_wld2prp and self._is_stereo_projection_active():
                projection_anchor_xy = self._reproject_projection_point(projection_anchor_xy, reverse=True)
                self._z_text_world_anchor_xy = self.trf_wld2prp.execute_prp2wrl_at_z(projection_anchor_xy, z_base)
            else:
                self._z_text_world_anchor_xy = projection_anchor_xy
        except Exception:
            self._z_text_world_anchor_xy = None

    def sync_rotation_dependent_overlays(self):
        """Recalculate overlays after a programmatic map rotation."""
        self._update_z_text_world_anchor()
        self.schedule_limits_update()
        self.update()

    def _project_z_text_baseline(self, metrics) -> Tuple[int, int]:
        """
        Projects cached (X,Y,Zcursor) for z_text and returns clamped screen baseline.
        """
        x_px, y_px = self._z_text_insertion_pixel()

        move_zlabel_in_3D = bool(getattr(self.parent, 'move_zlabel_in_3D', True)) if self.parent else True
        if move_zlabel_in_3D and self._z_text_world_anchor_xy and self.trf_wld2prp and self.parent and self._is_stereo_projection_active():
            try:
                z_cursor = float(getattr(self.parent, 'z_cursor', 0.0))
                pnt_wrl = QgsPoint(self._z_text_world_anchor_xy.x(), self._z_text_world_anchor_xy.y(), z_cursor)
                pnt_prj = self.trf_wld2prp.execute_wrl2prp(pnt_wrl)
                if pnt_prj:
                    pnt_prj = self._reproject_projection_point(pnt_prj)
                    coord_transform = self.getCoordinateTransform()
                    if coord_transform:
                        canvas_point = coord_transform.transform(QgsPointXY(pnt_prj.x(), pnt_prj.y()))
                        x_px = int(canvas_point.x())
                        y_px = int(canvas_point.y())
            except Exception:
                pass

        text_w = metrics.horizontalAdvance(self.z_text)
        text_x = int(x_px - text_w / 2)
        text_baseline_y = int(y_px)

        min_x = 8
        max_x = int(max(min_x, self.width() - text_w - 8))
        min_baseline = int(metrics.ascent() + 8)
        max_baseline = int(max(min_baseline, self.height() - metrics.descent() - 8))

        text_x = max(min_x, min(max_x, text_x))
        text_baseline_y = max(min_baseline, min(max_baseline, text_baseline_y))
        return text_x, text_baseline_y

    # ============================================================================
    # == Map Canvas Item Synchronization ==
    # ============================================================================

    def _setup_canvas_items_sync(self):
        """
        Configures automatic synchronization of map canvas items from the main canvas.
        """
        if not self._canvas_items_signals_connected:
            self._canvas_items_signals_connected = True

            # Connect to main canvas signals for reactive synchronization
            if hasattr(self.qgis_main_canvas, 'mapCanvasRefreshed'):
                self.qgis_main_canvas.mapCanvasRefreshed.connect(self._schedule_canvas_items_sync)

            # Connect to scene signals to detect item changes
            if hasattr(self.qgis_main_canvas, 'scene') and self.qgis_main_canvas.scene():
                scene = self.qgis_main_canvas.scene()
                if hasattr(scene, 'changed'):
                    scene.changed.connect(self._on_scene_changed)

        # No-op while the parent semaphore is held.
        self._sync_canvas_items()

    def _schedule_canvas_items_sync(self, *_args):
        """Coalesces frequent scene/render notifications into at most one sync per frame."""
        if not self._canvas_items_sync_active or self._parent_sync_blocked():
            return
        if not self._canvas_items_sync_timer.isActive():
            self._canvas_items_sync_timer.start()

    def _on_scene_changed(self, regions):
        """
        Handles changes in the main canvas scene.
        """
        if not self._canvas_items_sync_active or self._parent_sync_blocked():
            return

        # Ignore queued scene signals from stale/tearing-down scenes.
        try:
            current_scene = self.qgis_main_canvas.scene() if self.qgis_main_canvas and hasattr(self.qgis_main_canvas, 'scene') else None
            if current_scene is None:
                return
            if self.sender() is not current_scene:
                return
        except Exception:
            return

        # Synchronize only when there are meaningful changes
        if regions:  # Changed regions exist
            self._schedule_canvas_items_sync()
    
    def _sync_canvas_items(self):
        """
        Synchronizes all map canvas items from the main canvas with this canvas.
        """
        if not self._canvas_items_sync_active or self._parent_sync_blocked():
            return

        # Prevent concurrent synchronization
        if self.sync_in_progress:
            return
            
        self.sync_in_progress = True
        
        # QgsMessageLog.logMessage("SYNC: Starting canvas item synchronization", "SWM-3D", Qgis.Info)
        try:
            if not self.qgis_main_canvas:
                return
                
            main_items = self._get_canvas_items(self.qgis_main_canvas)
            main_items.sort(key=self._canvas_item_sync_priority)
            current_main_items = set(main_items)
            synced_main_items = set(self.synced_items.keys())
            
            # Remove items that no longer exist in the main canvas
            items_to_remove = synced_main_items - current_main_items
            for main_item in items_to_remove:
                if main_item in self.synced_items:
                    synced_item = self.synced_items[main_item]
                    if hasattr(synced_item, 'hide'):
                        synced_item.hide()
                    # Remove from canvas safely
                    self._safe_remove_item(synced_item)
                    del self.synced_items[main_item]

                    if main_item in self.rubber_band_fixed_z:
                        del self.rubber_band_fixed_z[main_item]
                    if main_item in self.rubber_band_fixed_xy:
                        del self.rubber_band_fixed_xy[main_item]
                    if main_item in self.rubber_band_projected_fixed_xy:
                        del self.rubber_band_projected_fixed_xy[main_item]
                    if main_item in self.rubber_band_last_dynamic_z:
                        del self.rubber_band_last_dynamic_z[main_item]
                    if main_item in self.vertex_marker_fixed_z:
                        del self.vertex_marker_fixed_z[main_item]
                    if main_item in self.vertex_marker_last_center:
                        del self.vertex_marker_last_center[main_item]
                    if main_item in self.vertex_marker_rb_match:
                        del self.vertex_marker_rb_match[main_item]
                        

            
            # Add or update existing items
            for main_item in main_items:
                if main_item not in self.synced_items:
                    # Create new synchronized item
                    synced_item = self._create_synced_item(main_item)
                    if synced_item:
                        self.synced_items[main_item] = synced_item
                else:
                    # Update existing item
                    # QgsMessageLog.logMessage(f"SYNC: Updating existing item: {type(main_item).__name__}", "SWM-3D", Qgis.Info)
                    self._update_synced_item(main_item, self.synced_items[main_item])
                    
        except Exception as e:
            QgsMessageLog.logMessage(f"Error synchronizing map canvas items: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)
        finally:
            self.sync_in_progress = False

    def _canvas_item_sync_priority(self, item: QgsMapCanvasItem) -> int:
        """
        Synchronization order: rubber bands first, then vertex markers, then the rest.
        This guarantees marker Z lookup can use up-to-date tracked rubber-band vertices.
        """
        if isinstance(item, QgsRubberBand):
            return 0
        if isinstance(item, QgsVertexMarker):
            return 1
        return 2

    def _get_world_crs(self) -> Optional[QgsCoordinateReferenceSystem]:
        """
        Returns the flight CRS while projecting, otherwise the canvas CRS.
        """
        if self.trf_wld2prp and self._is_stereo_projection_active():
            return self._flight_crs
        return self.mapSettings().destinationCrs()

    def _projection_crs_transform(self, reverse: bool = False) -> Optional[QgsCoordinateTransform]:
        """Transforms between the flight projection plane and the stereo canvas."""
        flight_crs = self._flight_crs
        canvas_crs = self.mapSettings().destinationCrs()
        if not flight_crs or not flight_crs.isValid() or not canvas_crs.isValid():
            raise ValueError("Missing valid flight or output CRS for SWM projection")
        if flight_crs == canvas_crs:
            return None
        source, target = (canvas_crs, flight_crs) if reverse else (flight_crs, canvas_crs)
        return QgsCoordinateTransform(source, target, QgsProject.instance())

    def _reproject_projection_point(self, point: QgsPointXY, reverse: bool = False) -> QgsPointXY:
        try:
            transform = self._projection_crs_transform(reverse)
            return transform.transform(point) if transform is not None else point
        except Exception as e:
            QgsMessageLog.logMessage(f"CRS: Error converting SWM projection plane: {str(e)}",
                                     "SWM-3D", Qgis.Warning)
            raise

    def _reproject_point_to_world(self, point_xy: QgsPointXY) -> QgsPointXY:
        """
        Reprojects a main-canvas point to the flight CRS (canvas CRS in 2D).
        """
        try:
            world_crs = self._get_world_crs()
            if not world_crs:
                return point_xy

            source_crs = self.qgis_main_canvas.mapSettings().destinationCrs()
            if not source_crs or not source_crs.isValid() or source_crs == world_crs:
                return point_xy

            trf = QgsCoordinateTransform(source_crs, world_crs, QgsProject.instance())
            return trf.transform(point_xy)
        except Exception as e:
            QgsMessageLog.logMessage(f"CRS: Error reprojecting cursor point to SWM CRS: {str(e)}",
                                     "SWM-3D", Qgis.Warning)
            return point_xy

    def _reproject_geometry_to_world(self, geom: QgsGeometry) -> QgsGeometry:
        """
        Reprojects main-canvas geometry to the flight CRS (canvas CRS in 2D).
        """
        try:
            world_crs = self._get_world_crs()
            if not world_crs:
                return geom

            source_crs = self.qgis_main_canvas.mapSettings().destinationCrs()
            if not source_crs or not source_crs.isValid() or source_crs == world_crs:
                return geom

            trf = QgsCoordinateTransform(source_crs, world_crs, QgsProject.instance())
            transformed = QgsGeometry(geom)
            source_z_values: List[float] = []
            const_geom = geom.constGet()
            if const_geom:
                for i in range(const_geom.vertexCount()):
                    source_z_values.append(float(geom.vertexAt(i).z()))

            if transformed.transform(trf) == 0:
                # QGIS CRS transforms can flatten Z on temporary geometries.
                # Re-attach the original per-vertex Z values so downstream 3D projection
                # always receives the same Z that was already captured for each vertex.
                if source_z_values:
                    transformed_const = transformed.constGet()
                    if transformed_const:
                        for i in range(min(len(source_z_values), transformed_const.vertexCount())):
                            v = transformed.vertexAt(i)
                            if math.isfinite(source_z_values[i]):
                                v.setZ(source_z_values[i])
                                transformed.moveVertex(v, i)
                return transformed
            return geom
        except Exception as e:
            QgsMessageLog.logMessage(f"CRS: Error reprojecting geometry to SWM CRS: {str(e)}",
                                     "SWM-3D", Qgis.Warning)
            return geom

    def _get_canvas_items(self, canvas) -> List[QgsMapCanvasItem]:
        """
        Gets all map canvas items from a canvas.
        """
        items = []
        try:
            if hasattr(canvas, 'scene') and canvas.scene():
                for item in canvas.scene().items():
                    # Ensure it is a QgsMapCanvasItem and exclude our cursor marker if present
                    if isinstance(item, QgsMapCanvasItem):
                        # Exclude our own cursor markers to avoid recursion
                        if hasattr(self, 'cursor_marker') and item == self.cursor_marker:
                            continue
                        if hasattr(self, 'cursor_marker_inner') and item == self.cursor_marker_inner:
                            continue
                        items.append(item)
        except Exception as e:
            QgsMessageLog.logMessage(f"Error getting canvas items: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)
        return items

    def _create_synced_item(self, main_item: QgsMapCanvasItem) -> Optional[QgsMapCanvasItem]:
        """
        Creates a synchronized copy of a map canvas item from the main canvas.
        """
        try:
            synced_item = None
            
            if isinstance(main_item, QgsVertexMarker):
                synced_item = QgsVertexMarker(self)
                self._sync_vertex_marker_properties(main_item, synced_item)
                
            elif isinstance(main_item, QgsRubberBand):
                # Get geometry type from the original rubber band
                geom_type = QgsWkbTypes.PolygonGeometry
                if hasattr(main_item, 'geometryType'):
                    geom_type = main_item.geometryType()
                synced_item = QgsRubberBand(self, geom_type)
                self._sync_rubber_band_properties(main_item, synced_item)
            
            # Add more item types as needed
            # elif isinstance(main_item, OtherMapCanvasItemType):
            #     synced_item = self._create_other_item_type(main_item)
                
            if synced_item:
                synced_item.show()
                
            return synced_item
            
        except Exception as e:
            QgsMessageLog.logMessage(f"Error creating synchronized item: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)
            return None

    def _update_synced_item(self, main_item: QgsMapCanvasItem, synced_item: QgsMapCanvasItem):
        """
        Updates synchronized item properties based on the main item.
        """
        try:
            if isinstance(main_item, QgsVertexMarker) and isinstance(synced_item, QgsVertexMarker):
                self._sync_vertex_marker_properties(main_item, synced_item)
                
            elif isinstance(main_item, QgsRubberBand) and isinstance(synced_item, QgsRubberBand):
                self._sync_rubber_band_properties(main_item, synced_item)

            else:
                # For other item types, specific update logic can be added here
                QgsMessageLog.logMessage(f"Unmanaged item type for synchronization: {type(main_item)}", 
                        "SWM-3D", Qgis.Warning)    
                
            # Update visibility
            if hasattr(main_item, 'isVisible') and hasattr(synced_item, 'setVisible'):
                synced_item.setVisible(main_item.isVisible())
                
        except Exception as e:
            QgsMessageLog.logMessage(f"Error updating synchronized item: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)

    def _sync_vertex_marker_properties(self, source: QgsVertexMarker, target: QgsVertexMarker):
        """
        Synchronizes QgsVertexMarker properties.
        Applies dynamic center-of-vertex offset based on marker symbol size.
        """
        try:
            # Copy basic properties safely
            # Check getter method availability before using them
            icon_size = 10  # Default size
            if hasattr(source, 'color'):
                target.setColor(source.color())
            
            # For iconSize, iconType and penWidth, some getters may not be available
            # If value retrieval fails, use reasonable defaults
            try:
                if hasattr(source, 'iconSize'):
                    icon_size = source.iconSize()
                    target.setIconSize(icon_size)
                else:
                    target.setIconSize(icon_size)
            except AttributeError:
                target.setIconSize(icon_size)
                
            try:
                if hasattr(source, 'iconType'):
                    target.setIconType(source.iconType())
                else:
                    target.setIconType(QgsVertexMarker.ICON_CROSS)  # Default value
            except AttributeError:
                target.setIconType(QgsVertexMarker.ICON_CROSS)
                
            try:
                if hasattr(source, 'penWidth'):
                    target.setPenWidth(source.penWidth())
                else:
                    target.setPenWidth(3)  # Default value
            except AttributeError:
                target.setPenWidth(3)
            
            # Copy and transform position
            center = source.center()
            if center and self.trf_wld2prp and self._is_stereo_projection_active():
                matched_center = self._get_vertex_marker_center_from_synced_rubber_band(source, QgsPointXY(center.x(), center.y()))
                if matched_center is not None:
                    target.setCenter(matched_center)
                    return

                # Apply 3D transformation if available
                z = self._resolve_vertex_marker_z(source, center)
                center_wrl = self._reproject_point_to_world(QgsPointXY(center.x(), center.y()))
                pnt_prj = self._project_world_point_with_expression_math(center_wrl.x(), center_wrl.y(), z)
                if pnt_prj:
                    # Apply dynamic center-of-vertex offset based on symbol size
                    # Offset is proportional to half the symbol width
                    # Formula: offset = iconSize / 20 (iconSize 10 → 0.5, iconSize 20 → 1.0, etc.)
                    offset_value = icon_size / 20.0
                    offset_x = -offset_value
                    offset_y = offset_value
                    
                    adjusted_point = QgsPointXY(pnt_prj.x() + offset_x, pnt_prj.y() + offset_y)
                    target.setCenter(adjusted_point)
                else:
                    target.setCenter(center)
            else:
                target.setCenter(center)
                
        except Exception as e:
            QgsMessageLog.logMessage(f"Error synchronizing vertex marker: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)

    def _get_vertex_marker_center_from_synced_rubber_band(self, source_marker: QgsVertexMarker, center: QgsPointXY) -> Optional[QgsPointXY]:
        """
        Deterministic marker placement: if a marker matches a fixed rubber-band vertex,
        return the already-transformed vertex position from the synced rubber band.
        """
        try:
            match = self._match_vertex_marker_to_rubber_band_vertex(source_marker, center)
            if not match:
                return None

            rb_source, idx = match
            projected_vertices = self.rubber_band_projected_fixed_xy.get(rb_source)
            if not projected_vertices:
                return None
            if idx < 0 or idx >= len(projected_vertices):
                return None

            return projected_vertices[idx]
        except Exception:
            return None

    def _match_vertex_marker_to_rubber_band_vertex(self, source_marker: QgsVertexMarker, center: QgsPointXY) -> Optional[Tuple[QgsRubberBand, int]]:
        """
        Finds/validates stable match of marker XY to fixed rubber-band vertex index.
        """
        try:
            if not self.qgis_main_canvas:
                return None

            tol = max(float(self.qgis_main_canvas.mapUnitsPerPixel()) * 10.0, 1e-7)
            tol2 = tol * tol

            existing = self.vertex_marker_rb_match.get(source_marker)
            if existing:
                rb_item, idx = existing
                fixed_z = self.rubber_band_fixed_z.get(rb_item)
                fixed_xy = self.rubber_band_fixed_xy.get(rb_item)
                if fixed_z and fixed_xy and idx < min(len(fixed_z), len(fixed_xy)):
                    v = fixed_xy[idx]
                    dx = v.x() - center.x()
                    dy = v.y() - center.y()
                    if (dx * dx + dy * dy) <= (tol2 * 4.0):
                        return (rb_item, idx)

            best_d2 = float('inf')
            best_match: Optional[Tuple[QgsRubberBand, int]] = None

            for rb_item, fixed_z in self.rubber_band_fixed_z.items():
                fixed_xy = self.rubber_band_fixed_xy.get(rb_item)
                if not isinstance(rb_item, QgsRubberBand) or not fixed_z or not fixed_xy:
                    continue
                fixed_count = min(len(fixed_z), len(fixed_xy))
                for i in range(fixed_count):
                    v = fixed_xy[i]
                    dx = v.x() - center.x()
                    dy = v.y() - center.y()
                    d2 = dx * dx + dy * dy
                    if d2 < best_d2:
                        best_d2 = d2
                        best_match = (rb_item, i)

            if best_match and best_d2 <= tol2:
                self.vertex_marker_rb_match[source_marker] = best_match
                return best_match

            return None
        except Exception:
            return None

    def _project_world_point_with_expression_math(self, x: float, y: float, z: float) -> Optional[QgsPointXY]:
        """
        Projects one world XYZ point using the same math path as geometry transformation.
        This avoids divergence between marker and rubber-band projection routes.
        """
        try:
            if not self.trf_wld2prp:
                return None

            x0, y0, z0, df, r = read_perspective(self.trf_wld2prp.txt_perspective)
            a, b, c = read_projective(self.trf_wld2prp.txt_projective)

            photo = world_to_photo(x, y, z, x0, y0, z0, df, r)
            if not photo:
                return None
            proj = photo_to_proj(photo[0], photo[1], a, b, c)
            if not proj:
                return None
            return self._reproject_projection_point(QgsPointXY(proj[0], proj[1]))
        except Exception as e:
            QgsMessageLog.logMessage(f"Error projecting SWM marker: {str(e)}", "SWM-3D", Qgis.Warning)
            return None

    def _resolve_vertex_marker_z(self, source: QgsVertexMarker, center: QgsPointXY) -> float:
        """
        Resolves a stable Z for tool-generated vertex markers.
        Clicked vertices keep their capture-time Z instead of following cursor Z.
        """
        try:
            matched_z = self._resolve_vertex_marker_z_from_rubber_band(source, center)
            if matched_z is not None:
                self.vertex_marker_fixed_z[source] = float(matched_z)
                self.vertex_marker_last_center[source] = QgsPointXY(center.x(), center.y())
                return float(matched_z)

            rb_z = self._get_marker_z_from_tracked_rubber_band(center)
            if rb_z is not None:
                self.vertex_marker_fixed_z[source] = float(rb_z)
                self.vertex_marker_last_center[source] = QgsPointXY(center.x(), center.y())
                return float(rb_z)

            # If center has changed, treat as new marker position and refresh fixed Z.
            previous_center = self.vertex_marker_last_center.get(source)
            moved = True
            if previous_center is not None:
                dx = center.x() - previous_center.x()
                dy = center.y() - previous_center.y()
                moved = (dx * dx + dy * dy) > 1e-18

            if moved or source not in self.vertex_marker_fixed_z:
                new_z = float(getattr(self.parent, 'z_cursor', 0.0)) if self.parent else 0.0
                self.vertex_marker_fixed_z[source] = new_z
                self.vertex_marker_last_center[source] = QgsPointXY(center.x(), center.y())

            return float(self.vertex_marker_fixed_z.get(source, 0.0))
        except Exception:
            return float(getattr(self.parent, 'z_cursor', 0.0)) if self.parent else 0.0

    def _resolve_vertex_marker_z_from_rubber_band(self, source: QgsVertexMarker, center: QgsPointXY) -> Optional[float]:
        """
        Stable marker-to-rubber-band matching by geometry (no timing).
        Each marker is matched to a fixed rubber-band vertex index and reuses its Z.
        """
        try:
            if not self.qgis_main_canvas:
                return None

            tol = max(float(self.qgis_main_canvas.mapUnitsPerPixel()) * 10.0, 1e-7)
            tol2 = tol * tol

            # Reuse existing match when still valid.
            existing = self.vertex_marker_rb_match.get(source)
            if existing:
                rb_item, idx = existing
                fixed_z = self.rubber_band_fixed_z.get(rb_item)
                fixed_xy = self.rubber_band_fixed_xy.get(rb_item)
                if fixed_z and fixed_xy and idx < min(len(fixed_z), len(fixed_xy)):
                    v = fixed_xy[idx]
                    dx = v.x() - center.x()
                    dy = v.y() - center.y()
                    if (dx * dx + dy * dy) <= (tol2 * 4.0):
                        return float(fixed_z[idx])

            # Find best new match among all fixed rubber-band vertices.
            best_d2 = float('inf')
            best_rb: Optional[QgsRubberBand] = None
            best_idx = -1
            best_z: Optional[float] = None

            for rb_item, fixed_z in self.rubber_band_fixed_z.items():
                fixed_xy = self.rubber_band_fixed_xy.get(rb_item)
                if not isinstance(rb_item, QgsRubberBand) or not fixed_z or not fixed_xy:
                    continue
                fixed_count = min(len(fixed_z), len(fixed_xy))
                for i in range(fixed_count):
                    v = fixed_xy[i]
                    dx = v.x() - center.x()
                    dy = v.y() - center.y()
                    d2 = dx * dx + dy * dy
                    if d2 < best_d2:
                        best_d2 = d2
                        best_rb = rb_item
                        best_idx = i
                        best_z = float(fixed_z[i])

            if best_rb is not None and best_idx >= 0 and best_z is not None and best_d2 <= tol2:
                self.vertex_marker_rb_match[source] = (best_rb, best_idx)
                return best_z

            return None
        except Exception:
            return None

    def _get_marker_z_from_tracked_rubber_band(self, center: QgsPointXY) -> Optional[float]:
        """
        Returns Z from the nearest fixed rubber-band vertex that matches marker XY.
        """
        try:
            if not self.qgis_main_canvas:
                return None

            tol = max(float(self.qgis_main_canvas.mapUnitsPerPixel()) * 6.0, 1e-7)
            tol2 = tol * tol
            best_d2 = float('inf')
            best_z: Optional[float] = None

            for rb_item, fixed_z in self.rubber_band_fixed_z.items():
                fixed_xy = self.rubber_band_fixed_xy.get(rb_item)
                if not isinstance(rb_item, QgsRubberBand) or not fixed_z or not fixed_xy:
                    continue
                fixed_count = min(len(fixed_z), len(fixed_xy))
                for i in range(fixed_count):
                    v = fixed_xy[i]
                    dx = v.x() - center.x()
                    dy = v.y() - center.y()
                    d2 = dx * dx + dy * dy
                    if d2 <= tol2 and d2 < best_d2:
                        best_d2 = d2
                        best_z = float(fixed_z[i])

            return best_z
        except Exception:
            return None

    def _sync_rubber_band_properties(self, source: QgsRubberBand, target: QgsRubberBand):
        """
        Synchronizes QgsRubberBand properties and geometry.
        """
        try:
            # Copy style properties
            if hasattr(source, 'strokeColor'):
                target.setColor(source.strokeColor())
            elif hasattr(source, 'color'):
                target.setColor(source.color())
                
            if hasattr(source, 'fillColor'):
                target.setFillColor(source.fillColor())
                
            if hasattr(source, 'width'):
                target.setWidth(source.width())
            
            # Copy geometry
            geom = source.asGeometry()
            if geom and not geom.isEmpty():
                geom_for_render = QgsGeometry(geom)
                const_geom = geom_for_render.constGet()
                transformed_geom = None
                output_geom = geom_for_render
                if const_geom:
                    vertex_count = const_geom.vertexCount()
                    if vertex_count > 0 and self.parent:
                        cursor_z = float(getattr(self.parent, 'z_cursor', 0.0))
                        dynamic_last = self._rubber_band_has_dynamic_last_vertex(geom_for_render)
                        fixed_vertex_count = vertex_count - 1 if (dynamic_last and vertex_count > 1) else vertex_count

                        tracked_fixed_z = self.rubber_band_fixed_z.setdefault(source, [])
                        tracked_fixed_xy = self.rubber_band_fixed_xy.setdefault(source, [])

                        # Trim tracker if geometry shrank.
                        if len(tracked_fixed_z) > fixed_vertex_count:
                            tracked_fixed_z[:] = tracked_fixed_z[:fixed_vertex_count]
                        if len(tracked_fixed_xy) > fixed_vertex_count:
                            tracked_fixed_xy[:] = tracked_fixed_xy[:fixed_vertex_count]

                        # Capture Z for newly fixed vertices only.
                        while len(tracked_fixed_z) < fixed_vertex_count:
                            new_idx = len(tracked_fixed_z)
                            pending_click_z = self._get_pending_click_z_for_vertex(new_idx)
                            src_v = geom.vertexAt(new_idx)
                            src_z = src_v.z()
                            if pending_click_z is not None:
                                tracked_fixed_z.append(float(pending_click_z))
                            elif math.isfinite(src_z) and abs(src_z) > 1e-9:
                                tracked_fixed_z.append(float(src_z))
                            elif new_idx > 0 and source in self.rubber_band_last_dynamic_z:
                                tracked_fixed_z.append(float(self.rubber_band_last_dynamic_z[source]))
                            else:
                                tracked_fixed_z.append(cursor_z)
                            tracked_fixed_xy.append(QgsPointXY(src_v.x(), src_v.y()))

                        # Refresh XY tracker for already-known fixed vertices.
                        for i in range(min(fixed_vertex_count, len(tracked_fixed_xy))):
                            src_v = geom.vertexAt(i)
                            tracked_fixed_xy[i] = QgsPointXY(src_v.x(), src_v.y())

                        # Apply fixed-vertex Z values.
                        for i in range(min(fixed_vertex_count, len(tracked_fixed_z))):
                            v = geom_for_render.vertexAt(i)
                            if v.z() != tracked_fixed_z[i]:
                                v.setZ(tracked_fixed_z[i])
                                geom_for_render.moveVertex(v, i)

                        # Keep the in-progress endpoint attached to current cursor Z.
                        if dynamic_last and vertex_count > 1:
                            last_idx = vertex_count - 1
                            v_last = geom_for_render.vertexAt(last_idx)
                            if v_last.z() != cursor_z:
                                v_last.setZ(cursor_z)
                                geom_for_render.moveVertex(v_last, last_idx)
                            self.rubber_band_last_dynamic_z[source] = cursor_z

                        # Publish fixed Z snapshot by geometry hash for final feature interception.
                        if not dynamic_last and fixed_vertex_count > 0:
                            geom_hash = self._geom_xy_hash(geom_for_render)
                            if geom_hash:
                                self.rubber_band_z_by_geom_hash[geom_hash] = tracked_fixed_z[:fixed_vertex_count].copy()
                                if len(self.rubber_band_z_by_geom_hash) > 256:
                                    oldest_key = next(iter(self.rubber_band_z_by_geom_hash.keys()))
                                    del self.rubber_band_z_by_geom_hash[oldest_key]

                geom_world = self._reproject_geometry_to_world(geom_for_render)
                output_geom = geom_world
                
                if self.trf_wld2prp and self._is_stereo_projection_active():
                    transformed_geom = self._transform_geometry(geom_world, source)
                    if transformed_geom:
                        output_geom = transformed_geom
                        target.setToGeometry(transformed_geom, None)
                    else:
                        target.setToGeometry(geom_world, None)
                else:
                    target.setToGeometry(geom_world, None)

                # Keep a deterministic projected-vertex snapshot for marker placement
                # without touching potentially destroyed rubber-band objects.
                try:
                    projected_fixed: List[QgsPointXY] = []
                    source_fixed_xy = self.rubber_band_fixed_xy.get(source, [])
                    out_const = output_geom.constGet() if output_geom else None
                    if out_const and source_fixed_xy:
                        fixed_count = min(len(source_fixed_xy), out_const.vertexCount())
                        for i in range(fixed_count):
                            v = output_geom.vertexAt(i)
                            projected_fixed.append(QgsPointXY(v.x(), v.y()))
                    self.rubber_band_projected_fixed_xy[source] = projected_fixed
                except Exception:
                    self.rubber_band_projected_fixed_xy[source] = []
            
        except Exception as e:
            QgsMessageLog.logMessage(f"Error synchronizing rubber band: {str(e)}", 
                                   "SWM-3D", Qgis.Warning)

    def _get_pending_click_z_for_vertex(self, vertex_index: int) -> Optional[float]:
        """
        Returns the recorded cursor Z for the given vertex index of the active digitizing layer.
        This improves rubber-band rendering so fixed vertices keep their click-time Z.
        """
        try:
            if not self.parent or not hasattr(self.parent, 'iface'):
                return None
            iface = self.parent.iface
            if not iface or not hasattr(iface, 'activeLayer'):
                return None
            active_layer = iface.activeLayer()
            if not active_layer:
                return None
            layer_id = active_layer.id() if hasattr(active_layer, 'id') else None
            if not layer_id:
                return None

            pending_by_layer = getattr(self.parent, '_pending_digitize_z_clicks', None)
            if not isinstance(pending_by_layer, dict):
                return None
            pending = pending_by_layer.get(layer_id)
            if not isinstance(pending, list):
                return None
            if vertex_index < 0 or vertex_index >= len(pending):
                return None

            z_val = pending[vertex_index]
            return float(z_val) if math.isfinite(float(z_val)) else None
        except Exception:
            return None

    def _rubber_band_has_dynamic_last_vertex(self, geom: QgsGeometry) -> bool:
        """
        Heuristic for map-tool rubber bands (e.g., Measure):
        if last vertex is at current mouse map position, treat it as dynamic endpoint.
        """
        try:
            if not self.qgis_main_canvas:
                return False
            const_geom = geom.constGet()
            if not const_geom or const_geom.vertexCount() < 2:
                return False

            last_idx = const_geom.vertexCount() - 1
            last_v = geom.vertexAt(last_idx)

            mouse_px = self.qgis_main_canvas.mouseLastXY()
            mouse_map = self.qgis_main_canvas.getCoordinateTransform().toMapCoordinates(mouse_px)

            dx = last_v.x() - mouse_map.x()
            dy = last_v.y() - mouse_map.y()
            # Tolerance tied to canvas scale: ~4 screen pixels in map units.
            tol = max(float(self.qgis_main_canvas.mapUnitsPerPixel()) * 4.0, 1e-6)
            return (dx * dx + dy * dy) <= (tol * tol)
        except Exception:
            return False

    def _geom_xy_hash(self, geom: QgsGeometry) -> str:
        """
        Stable XY hash for vertex sequence (ignores Z).
        """
        try:
            if not geom or geom.isEmpty():
                return ""
            const_geom = geom.constGet()
            if not const_geom:
                return ""
            parts = []
            for i in range(const_geom.vertexCount()):
                v = geom.vertexAt(i)
                parts.append(f"{v.x():.8f},{v.y():.8f}")
            key = ";".join(parts)
            return hashlib.sha1(key.encode("utf-8")).hexdigest()
        except Exception:
            return ""

    def get_tracked_z_for_geometry(self, geom: QgsGeometry) -> List[float]:
        """
        Returns tracked fixed Z list for a geometry XY signature, if available.
        """
        geom_hash = self._geom_xy_hash(geom)
        if not geom_hash:
            return []
        z_vals = self.rubber_band_z_by_geom_hash.get(geom_hash)
        return z_vals.copy() if z_vals else []

    def _transform_geometry(self, geom: QgsGeometry, source_rubber_band: QgsRubberBand) -> Optional[QgsGeometry]:
        """Projects flight-CRS geometry and converts the plane to canvas coordinates."""
        if not self._is_stereo_projection_active() or not self.trf_wld2prp or not geom or geom.isEmpty():
            return geom
        projected = self._transform_geometry_on_plane(geom, source_rubber_band)
        if projected is None:
            return None
        try:
            transform = self._projection_crs_transform()
            if transform is not None:
                projected = QgsGeometry(projected)
                if projected.transform(transform) != 0:
                    raise ValueError("Could not transform SWM projection geometry to output CRS")
            return projected
        except Exception as e:
            QgsMessageLog.logMessage(f"CRS: Error converting SWM geometry to output CRS: {str(e)}",
                                     "SWM-3D", Qgis.Warning)
            return None

    def _transform_geometry_on_plane(self, geom: QgsGeometry, source_rubber_band: QgsRubberBand) -> Optional[QgsGeometry]:
        """
        Transforms geometry using the 3D perspective projection.
        Uses the same math functions from the expressions module (perspective_swm_transform),
        including the parameter-parsing cache.
        Input geometry must already contain assigned Z values.
        """
        try:
            if not self._is_stereo_projection_active() or not self.trf_wld2prp or not geom or geom.isEmpty():
                return geom

            # Transformation parameters with module-level internal cache
            x0, y0, z0, df, r = read_perspective(self.trf_wld2prp.txt_perspective)
            a, b, c = read_projective(self.trf_wld2prp.txt_projective)

            gtype = QgsWkbTypes.geometryType(geom.wkbType())

            # ---- Point / MultiPoint ----
            if gtype == QgsWkbTypes.PointGeometry:
                transformed_points = []
                const_geom = geom.constGet()
                if const_geom is None:
                    return geom
                vertex_index = 0
                for i in range(const_geom.vertexCount()):
                    p = geom.vertexAt(i)
                    z = self._resolve_rubber_band_vertex_z(source_rubber_band, vertex_index, p.z())
                    vertex_index += 1
                    if not math.isfinite(z):
                        continue
                    res = world_to_photo(p.x(), p.y(), z, x0, y0, z0, df, r)
                    if not res:
                        continue
                    res = photo_to_proj(res[0], res[1], a, b, c)
                    if not res:
                        continue
                    transformed_points.append(QgsPointXY(res[0], res[1]))

                if not transformed_points:
                    return geom

                if QgsWkbTypes.isMultiType(geom.wkbType()) or len(transformed_points) > 1:
                    return QgsGeometry.fromMultiPointXY(transformed_points)

                return QgsGeometry.fromPointXY(transformed_points[0])

            # ---- Line / MultiLine ----
            elif gtype == QgsWkbTypes.LineGeometry:
                if QgsWkbTypes.isMultiType(geom.wkbType()):
                    # Keep each line part independent to avoid bridges between parts.
                    transformed_multi = []
                    source_multi = geom.asMultiPolyline()
                    vertex_index = 0
                    for line in source_multi:
                        transformed_line = []
                        for p in line:
                            z = self._resolve_rubber_band_vertex_z(source_rubber_band, vertex_index, float("nan"))
                            vertex_index += 1
                            if not math.isfinite(z):
                                continue
                            res = world_to_photo(p.x(), p.y(), z, x0, y0, z0, df, r)
                            if not res:
                                continue
                            res = photo_to_proj(res[0], res[1], a, b, c)
                            if not res:
                                continue
                            transformed_line.append(QgsPointXY(res[0], res[1]))
                        if len(transformed_line) >= 2:
                            transformed_multi.append(transformed_line)

                    if not transformed_multi:
                        return geom
                    return QgsGeometry.fromMultiPolylineXY(transformed_multi)

                new_line = []
                const_geom = geom.constGet()
                if const_geom is None:
                    return geom
                vertex_index = 0
                for i in range(const_geom.vertexCount()):
                    p = geom.vertexAt(i)
                    z = self._resolve_rubber_band_vertex_z(source_rubber_band, vertex_index, p.z())
                    vertex_index += 1
                    if not math.isfinite(z):
                        continue
                    res = world_to_photo(p.x(), p.y(), z, x0, y0, z0, df, r)
                    if not res:
                        continue
                    res = photo_to_proj(res[0], res[1], a, b, c)
                    if not res:
                        continue
                    new_line.append(QgsPointXY(res[0], res[1]))
                if len(new_line) < 2:
                    return geom
                return QgsGeometry.fromPolylineXY(new_line)

            # ---- Polygon / MultiPolygon ----
            elif gtype == QgsWkbTypes.PolygonGeometry:
                if QgsWkbTypes.isMultiType(geom.wkbType()):
                    # Preserve polygon and ring boundaries; flattening vertices would join parts.
                    transformed_multi = []
                    source_multi = geom.asMultiPolygon()
                    vertex_index = 0
                    for polygon in source_multi:
                        transformed_polygon = []
                        for ring in polygon:
                            transformed_ring = []
                            for p in ring:
                                z = self._resolve_rubber_band_vertex_z(source_rubber_band, vertex_index, float("nan"))
                                vertex_index += 1
                                if not math.isfinite(z):
                                    continue
                                res = world_to_photo(p.x(), p.y(), z, x0, y0, z0, df, r)
                                if not res:
                                    continue
                                res = photo_to_proj(res[0], res[1], a, b, c)
                                if not res:
                                    continue
                                transformed_ring.append(QgsPointXY(res[0], res[1]))

                            if len(transformed_ring) >= 3 and transformed_ring[0] != transformed_ring[-1]:
                                transformed_ring.append(transformed_ring[0])
                            if len(transformed_ring) >= 4:
                                transformed_polygon.append(transformed_ring)

                        if transformed_polygon:
                            transformed_multi.append(transformed_polygon)

                    if not transformed_multi:
                        return geom
                    return QgsGeometry.fromMultiPolygonXY(transformed_multi)

                transformed_polygon = []
                source_polygon = geom.asPolygon()
                vertex_index = 0
                for ring in source_polygon:
                    transformed_ring = []
                    for p in ring:
                        z = self._resolve_rubber_band_vertex_z(source_rubber_band, vertex_index, float("nan"))
                        vertex_index += 1
                        if not math.isfinite(z):
                            continue
                        res = world_to_photo(p.x(), p.y(), z, x0, y0, z0, df, r)
                        if not res:
                            continue
                        res = photo_to_proj(res[0], res[1], a, b, c)
                        if not res:
                            continue
                        transformed_ring.append(QgsPointXY(res[0], res[1]))

                    if len(transformed_ring) >= 3 and transformed_ring[0] != transformed_ring[-1]:
                        transformed_ring.append(transformed_ring[0])
                    if len(transformed_ring) >= 4:
                        transformed_polygon.append(transformed_ring)

                if not transformed_polygon:
                    return geom
                return QgsGeometry.fromPolygonXY(transformed_polygon)

            return geom

        except Exception as e:
            QgsMessageLog.logMessage(f"Error transforming geometry: {str(e)}", "SWM-3D", Qgis.Warning)
            return geom

    def _resolve_rubber_band_vertex_z(self, source_rubber_band: QgsRubberBand, vertex_index: int, raw_z: float) -> float:
        """
        Resolves Z for rubber-band vertex transformation.
        Rubber-band geometries are frequently 2D, so we prioritize tracked Z values.
        """
        try:
            if math.isfinite(raw_z) and abs(raw_z) > 1e-9:
                return float(raw_z)

            tracked_fixed = self.rubber_band_fixed_z.get(source_rubber_band, [])
            if vertex_index < len(tracked_fixed):
                return float(tracked_fixed[vertex_index])

            if self.parent:
                return float(getattr(self.parent, 'z_cursor', 0.0))
            return 0.0
        except Exception:
            return 0.0

    def force_sync_canvas_items(self):
        """
        Forces immediate synchronization of all map canvas items.
        Public method intended to be called externally when needed.
        """
        # Prevent multiple rapid calls from sync_layers
        if self.sync_in_progress:
            return

        self._canvas_items_sync_timer.stop()
        self._sync_canvas_items()

    def set_canvas_items_sync_enabled(self, enabled: bool):
        """
        Enables or disables automatic map canvas item synchronization.
        """
        if enabled:
            self._canvas_items_sync_active = True
            # Reconnect signals if needed
            self._setup_canvas_items_sync()
        else:
            self._canvas_items_sync_active = False
            self._canvas_items_signals_connected = False
            self._canvas_items_sync_timer.stop()
            # Disconnect signals to disable synchronization
            try:
                if hasattr(self.qgis_main_canvas, 'mapCanvasRefreshed'):
                    self.qgis_main_canvas.mapCanvasRefreshed.disconnect(self._schedule_canvas_items_sync)
                
                if hasattr(self.qgis_main_canvas, 'scene') and self.qgis_main_canvas.scene():
                    scene = self.qgis_main_canvas.scene()
                    if hasattr(scene, 'changed'):
                        scene.changed.disconnect(self._on_scene_changed)
            except (RuntimeError, TypeError):
                pass  # Signals may not be connected

    def cleanup_canvas_items_sync(self):
        """
        Cleans up all resources related to canvas-item synchronization.
        Must be called when closing or destroying the canvas.
        """
        self._canvas_items_sync_active = False
        self._canvas_items_signals_connected = False
        self._canvas_items_sync_timer.stop()

        # Disconnect signals
        try:
            if hasattr(self.qgis_main_canvas, 'mapCanvasRefreshed'):
                self.qgis_main_canvas.mapCanvasRefreshed.disconnect(self._schedule_canvas_items_sync)
            
            if hasattr(self.qgis_main_canvas, 'scene') and self.qgis_main_canvas.scene():
                scene = self.qgis_main_canvas.scene()
                if hasattr(scene, 'changed'):
                    scene.changed.disconnect(self._on_scene_changed)
        except (RuntimeError, TypeError):
            pass  # Signals may not be connected
        
        # Clear all synchronized items
        for synced_item in self.synced_items.values():
            try:
                if hasattr(synced_item, 'hide'):
                    synced_item.hide()
                self._safe_remove_item(synced_item)
            except Exception:
                pass  # Ignore cleanup errors
        
        self.synced_items.clear()
        self.rubber_band_fixed_z.clear()
        self.rubber_band_fixed_xy.clear()
        self.rubber_band_projected_fixed_xy.clear()
        self.rubber_band_last_dynamic_z.clear()
        self.rubber_band_z_by_geom_hash.clear()
        self.vertex_marker_fixed_z.clear()
        self.vertex_marker_last_center.clear()
        self.vertex_marker_rb_match.clear()

        # Cleanup main-extent limits rubber band
        if self.limits:
            try:
                self.limits.hide()
                self._safe_remove_item(self.limits)
            except Exception:
                pass
            self.limits = None
        
        self.sync_in_progress = False

    def _safe_remove_item(self, item):
        """
        Removes an item from the canvas safely, avoiding Qt errors.
        """
        try:
            # Verify item exists and has a valid scene
            if not item:
                return
                
            item_scene = None
            if hasattr(item, 'scene'):
                item_scene = item.scene()
            
            # If item has no scene, there is nothing to remove
            if not item_scene:
                return
                
            # Verify item scene matches our scene
            canvas_scene = self.scene() if hasattr(self, 'scene') else None
            if canvas_scene and item_scene == canvas_scene:
                canvas_scene.removeItem(item)
            elif item_scene:
                # If scenes differ, remove from the item's scene
                item_scene.removeItem(item)
                
        except Exception as e:
            # Silence Qt errors related to scene management
            pass

    # ============================================================================
    # == End of Map Canvas Item Synchronization ==
    # ============================================================================

    def wheelEvent(self, event: QWheelEvent):  # type: ignore[override]
        """
        Ignore mouse wheel events on the stereo canvas. Wheel interaction is handled globally by the main window.
        """
        event.accept()   # consume the event
        return           # do not call super()

    def resizeEvent(self, event):
        """Keeps z_text world anchor in sync with viewport geometry changes."""
        super().resizeEvent(event)
        self._update_z_text_world_anchor()
        if self._render_hold_overlay.isVisible():
            self._render_hold_overlay.setGeometry(self.viewport().rect())

    # ============================================================================
    # == End of cursor handling in stereo canvas ==
    # ============================================================================

    def paintEvent(self, e):
        self._in_paint_event = True
        try:
            if self._is_overlay_mode():
                # Non-compositor eye only acts as a source buffer in overlay mode.
                if not self._is_overlay_compositor():
                    return
                composed = self._compose_overlay_image()
                if composed is None:
                    # Keep previous valid composition to avoid transient blanks/transparent rows.
                    composed = (
                        self._last_composed_overlay_buffer.copy()
                        if self._last_composed_overlay_buffer is not None
                        else self._current_stable_source_buffer().copy()
                    )
                else:
                    self._last_composed_overlay_buffer = composed.copy()
                self._paint_image_to_viewport(composed, replace=True)
            elif self.filter == self.FILTER_NONE:
                super().paintEvent(e)

                # Draw plugin overlays without filter when filter mode is disabled.
                if self.z_text or self._should_show_north_indicator():
                    painter = QPainter(self.viewport())
                    if painter.isActive():
                        self._draw_overlays_with_painter(painter)
                    painter.end()
            else:
                rendered = self._current_stable_source_buffer()
                self._last_rendered_buffer = rendered
                filtered = self.apply_filter(rendered.copy())
                self._draw_overlays_on_image(filtered)
                self._paint_image_to_viewport(filtered)
        finally:
            self._in_paint_event = False

    def _current_stable_source_buffer(self) -> QImage:
        """Returns the most recent stable canvas image for filtered/overlay painting."""
        if self._last_base_buffer is not None:
            return self._last_base_buffer.copy()
        if self._last_rendered_buffer is not None:
            return self._last_rendered_buffer.copy()

        # Never capture viewport pixels while we are inside a paint cycle,
        # otherwise Qt can recurse into repaint on QWidget/QAbstractScrollArea.
        if self._in_paint_event:
            empty = QImage(self.size(), QImage.Format.Format_ARGB32)
            empty.fill(QColor(0, 0, 0, 0))
            return empty

        # Last-resort stable source: current viewport pixels (already on screen).
        try:
            viewport = self.viewport()
            if viewport is not None:
                pix = viewport.grab()
                if pix and not pix.isNull():
                    return pix.toImage().convertToFormat(QImage.Format.Format_ARGB32)
        except Exception:
            pass

        return self._render_canvas_buffer()

    def _draw_overlays_on_image(self, image: QImage):
        """Draw plugin overlays on an already prepared image buffer."""
        if not (self.z_text or self._should_show_north_indicator() or self._should_draw_cursor_overlay()):
            return
        painter = QPainter(image)
        self._draw_overlays_with_painter(painter, include_cursor=True)
        painter.end()

    def _render_canvas_buffer(self) -> QImage:
        """Render this canvas content through the same cursor-safe base-buffer path."""
        buffer = self._render_base_canvas_buffer()
        self._draw_overlays_on_image(buffer)
        return buffer

    def _is_overlay_mode(self) -> bool:
        return bool(self.parent and self.parent.stereo_id <= 2)

    def _is_overlay_compositor(self) -> bool:
        """Only one stacked canvas should compose/draw the final overlay frame."""
        return self is self._overlay_compositor()

    def _overlay_compositor(self):
        """Returns the canvas responsible for composing stacked stereo frames."""
        if not self.parent:
            return self
        right = getattr(self.parent, 'canvas_right', None)
        if right is not None:
            return right
        left = getattr(self.parent, 'canvas_left', None)
        return left

    def _compose_overlay_image(self) -> Optional[QImage]:
        if not self.parent:
            return None

        left_canvas = self.parent.canvas_left
        right_canvas = self.parent.canvas_right
        if not left_canvas or not right_canvas:
            return None

        left_image = left_canvas._compose_source_buffer()
        right_image = right_canvas._compose_source_buffer()

        if left_image is None or right_image is None:
            return None
        if left_image.size() != right_image.size():
            return None

        if left_canvas._last_base_buffer is None:
            left_canvas._last_base_buffer = left_image.copy()
        if right_canvas._last_base_buffer is None:
            right_canvas._last_base_buffer = right_image.copy()

        try:
            left_filtered = left_canvas.apply_filter(left_image.copy()).convertToFormat(QImage.Format.Format_RGBA8888)
            right_filtered = right_canvas.apply_filter(right_image.copy()).convertToFormat(QImage.Format.Format_RGBA8888)

            left_ptr = left_filtered.bits()
            left_ptr.setsize(left_filtered.sizeInBytes())
            left_arr = np.frombuffer(left_ptr, np.uint8).reshape(left_filtered.height(), left_filtered.width(), 4)

            right_ptr = right_filtered.bits()
            right_ptr.setsize(right_filtered.sizeInBytes())
            right_arr = np.frombuffer(right_ptr, np.uint8).reshape(right_filtered.height(), right_filtered.width(), 4)

            if self.parent.stereo_id == 1:
                # Channel assignment follows the anaglyph filters, so inverting the
                # composition swaps the eyes without touching the canvases themselves.
                red_canvas = left_canvas if left_canvas.filter == self.FILTER_RED else right_canvas
                cyan_canvas = right_canvas if red_canvas is left_canvas else left_canvas
                red_source = left_image if red_canvas is left_canvas else right_image
                cyan_source = left_image if cyan_canvas is left_canvas else right_image

                red_rgba = red_source.convertToFormat(QImage.Format.Format_RGBA8888)
                cyan_rgba = cyan_source.convertToFormat(QImage.Format.Format_RGBA8888)

                red_rgba_ptr = red_rgba.bits()
                red_rgba_ptr.setsize(red_rgba.sizeInBytes())
                red_rgba_arr = np.frombuffer(red_rgba_ptr, np.uint8).reshape(red_rgba.height(), red_rgba.width(), 4)

                cyan_rgba_ptr = cyan_rgba.bits()
                cyan_rgba_ptr.setsize(cyan_rgba.sizeInBytes())
                cyan_rgba_arr = np.frombuffer(cyan_rgba_ptr, np.uint8).reshape(cyan_rgba.height(), cyan_rgba.width(), 4)

                composed = np.empty_like(red_rgba_arr)
                composed[:, :, 0] = red_rgba_arr[:, :, 0]
                composed[:, :, 1] = cyan_rgba_arr[:, :, 1]
                composed[:, :, 2] = cyan_rgba_arr[:, :, 2]
                composed[:, :, 3] = 255

                result = QImage(
                    composed.data,
                    red_rgba.width(),
                    red_rgba.height(),
                    composed.strides[0],
                    QImage.Format.Format_RGBA8888,
                )
                return result.copy()
            else:
                # Interlaced overlay: each filtered eye already owns alternate rows.
                left_alpha = left_arr[:, :, 3] > 0
                right_alpha = right_arr[:, :, 3] > 0
                composed = np.zeros_like(left_arr)
                composed[left_alpha] = left_arr[left_alpha]
                composed[right_alpha] = right_arr[right_alpha]

            result = QImage(
                composed.data,
                left_filtered.width(),
                left_filtered.height(),
                composed.strides[0],
                QImage.Format.Format_RGBA8888,
            )
            return result.copy()
        except Exception as e:
            QgsMessageLog.logMessage(f"Error composing stereo overlay: {str(e)}", "SWM-3D", Qgis.Critical)
            return None

    def _paint_image_to_viewport(self, image: QImage, replace: bool = False):
        """Paint one already-composed image to the viewport."""
        viewport_painter = QPainter(self.viewport())
        if not viewport_painter.isActive():
            viewport_painter.end()
            return
        if replace:
            viewport_painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        else:
            viewport_painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        viewport_painter.drawImage(0, 0, image)
        viewport_painter.end()

    def _apply_view_mirror_to_painter(self, painter: QPainter):
        """
        Applies the same mirror transform used by the canvas view.
        """
        try:
            view_transform = self.transform()
            if view_transform.m11() < 0:
                painter.translate(self.width(), 0)
                painter.scale(-1, 1)
            if view_transform.m22() < 0:
                painter.translate(0, self.height())
                painter.scale(1, -1)
        except Exception:
            pass

    def _draw_z_text_with_painter(self, painter: QPainter):
        """
        Draws the Z overlay text using current mirror settings.
        """
        from qgis.PyQt.QtGui import QFont

        painter.save()
        self._apply_view_mirror_to_painter(painter)

        font = QFont()
        font.setPointSize(18)
        font.setBold(True)
        painter.setFont(font)

        metrics = painter.fontMetrics()
        text_x, text_baseline_y = self._project_z_text_baseline(metrics)

        text_top = text_baseline_y - metrics.ascent()
        text_rect_x = text_x
        text_rect_y = text_top
        text_rect_w = metrics.horizontalAdvance(self.z_text)
        text_rect_h = metrics.height()

        pad_x = 10
        pad_y = 6
        bg_x = text_rect_x - pad_x
        bg_y = text_rect_y - pad_y
        bg_w = text_rect_w + pad_x * 2
        bg_h = text_rect_h + pad_y * 2

        text_color = QColor(255, 255, 255, 255)
        halo_color = QColor(0, 0, 0, 230)
        bg_color = QColor(0, 0, 0, 120)

        # Stable high-contrast pill background.
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(bg_color)
        painter.drawRoundedRect(bg_x, bg_y, bg_w, bg_h, 6, 6)

        # Draw an outline via offsets (safer than custom pen hint paths on some Qt builds).
        painter.setPen(halo_color)
        painter.drawText(text_x - 1, text_baseline_y, self.z_text)
        painter.drawText(text_x + 1, text_baseline_y, self.z_text)
        painter.drawText(text_x, text_baseline_y - 1, self.z_text)
        painter.drawText(text_x, text_baseline_y + 1, self.z_text)

        painter.setPen(text_color)
        painter.drawText(text_x, text_baseline_y, self.z_text)
        painter.restore()

    def set_show_z_text_overlay(self, visible: bool):
        """Show or hide the Z label overlay."""
        self.show_z_text_overlay = bool(visible)
        self.update()

    def set_filter(self, filter_id: int):
        """Sets the stereo filter. It belongs to the display slot, not to the canvas eye."""
        if filter_id == self.filter:
            return
        self.filter = filter_id
        self.setCanvasColor(QColor(Qt.GlobalColor.white) if filter_id != self.FILTER_NONE else QColor(0, 0, 0, 0))
        self._last_composed_overlay_buffer = None
        self.update()

    def set_show_main_canvas_limits(self, visible: bool):
        """Show or hide the main canvas extent rectangle drawn on this stereo canvas."""
        self.show_main_canvas_limits = bool(visible)
        if self.limits:
            if self.show_main_canvas_limits:
                self.limits.show()
            else:
                self.limits.hide()

    def _draw_cursor_with_painter(self, painter: QPainter):
        """Draws the stereo cursor marker into an off-screen buffer."""
        if not self._should_draw_cursor_overlay():
            return

        center = self.cursor_marker.center()
        if center is None:
            return

        try:
            coord_transform = self.getCoordinateTransform()
            if not coord_transform:
                return

            canvas_point = coord_transform.transform(QgsPointXY(center.x(), center.y()))
            x = int(canvas_point.x())
            y = int(canvas_point.y())
        except Exception:
            return

        outer_size = max(4, int(getattr(self.cursor_marker, 'iconSize', lambda: 10)() / 2))
        outer_width = max(1, int(getattr(self.cursor_marker, 'penWidth', lambda: 5)()))
        inner_size = max(3, int(getattr(self.cursor_marker_inner, 'iconSize', lambda: 10)() / 2))
        inner_width = max(1, int(getattr(self.cursor_marker_inner, 'penWidth', lambda: 2)()))

        painter.save()
        self._apply_view_mirror_to_painter(painter)

        outer_pen = QPen(self.cursor_marker.color())
        outer_pen.setWidth(outer_width)
        painter.setPen(outer_pen)
        painter.drawLine(x - outer_size, y, x + outer_size, y)
        painter.drawLine(x, y - outer_size, x, y + outer_size)

        inner_pen = QPen(self.cursor_marker_inner.color())
        inner_pen.setWidth(inner_width)
        painter.setPen(inner_pen)
        painter.drawLine(x - inner_size, y, x + inner_size, y)
        painter.drawLine(x, y - inner_size, x, y + inner_size)
        painter.restore()

    def _should_draw_cursor_overlay(self) -> bool:
        try:
            return bool(self.cursor_marker and self.cursor_marker.isVisible())
        except Exception:
            return False

    def _draw_overlays_with_painter(self, painter: QPainter, include_cursor: bool = False):
        """Draws all screen overlays managed by this canvas."""
        if include_cursor:
            self._draw_cursor_with_painter(painter)
        if self.z_text and self.show_z_text_overlay:
            self._draw_z_text_with_painter(painter)
        if self._should_show_north_indicator():
            self._draw_north_indicator_with_painter(painter)

    def _should_show_north_indicator(self) -> bool:
        """Shows north indicator only when canvas rotation is effectively applied."""
        try:
            return abs(float(self.rotation())) >= 0.05
        except Exception:
            return False

    def _draw_north_indicator_with_painter(self, painter: QPainter):
        """Draws a north-arrow image rotated by current map rotation."""
        if self._north_arrow_pixmap.isNull():
            return

        size = 44
        margin = 12
        x = int(self.width() - size - margin)
        y = int(margin)
        rotation_deg = float(self.rotation()) if hasattr(self, 'rotation') else 0.0

        painter.save()
        self._apply_view_mirror_to_painter(painter)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.translate(x + size / 2.0, y + size / 2.0)
        # North on screen rotates opposite to map rotation.
        painter.rotate(-rotation_deg)
        painter.translate(-size / 2.0, -size / 2.0)
        painter.drawPixmap(0, 0, size, size, self._north_arrow_pixmap)
        painter.restore()


    def update_z_text(self, z_value):
        """Updates the Z text shown in the canvas."""
        self.z_text = f"Z={z_value:.1f}"
        self.update()

    def apply_filter(self, image):
        """Apply stereo filter for interlaced and simple per-eye color views."""
        if self.filter == self.FILTER_NONE:
            return image

        # Use explicit RGBA channel order to avoid format-dependent channel ambiguity.
        rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
        ptr = rgba.bits()
        ptr.setsize(rgba.sizeInBytes())
        arr = np.frombuffer(ptr, np.uint8).reshape(rgba.height(), rgba.width(), 4)

        if self.filter == self.FILTER_RED:
            arr[:, :, 1] = 0  # keep R only
            arr[:, :, 2] = 0
        elif self.filter == self.FILTER_CYAN:
            arr[:, :, 0] = 0  # keep G+B
        elif self.filter in [self.FILTER_EVEN, self.FILTER_ODD]:
            # Alternate lines. Non-selected lines become fully transparent.
            mask = np.zeros_like(arr)
            lines = range(0, rgba.height(), 2) if self.filter == self.FILTER_EVEN else range(1, rgba.height(), 2)
            mask[lines, :, :] = arr[lines, :, :]
            arr = mask
 
        # Convert back to QImage
        result = QImage(arr.data, rgba.width(), rgba.height(), rgba.bytesPerLine(), QImage.Format.Format_RGBA8888)
        return result.copy()  # Important: .copy() to avoid memory issues 

    def schedule_limits_update(self):
        """Defers the limits rubber band until the canvas rotation is known and applied."""
        self._pending_limits_update = True
        QTimer.singleShot(0, self._flush_pending_limits_update)

    def _flush_pending_limits_update(self):
        """Draws the deferred limits once no rotation probe/apply pass is in flight."""
        if not self._pending_limits_update:
            return
        parent = self.parent
        if parent is not None and (
            getattr(parent, '_applying_auto_rotation', False)
            or getattr(parent, '_auto_rotation_probe_active', False)
        ):
            QTimer.singleShot(50, self._flush_pending_limits_update)
            return
        self._pending_limits_update = False
        self.render_complete()

    def _main_canvas_limits_polygon(self) -> Optional[List[QgsPointXY]]:
        """
        Closed polygon of the main-canvas viewport expressed in this canvas map CRS.

        The corners are taken after the main canvas rotation, reprojected to the SWM
        world CRS and, when the stereo projection is active, pushed through the
        photogrammetric transform at the projection-plane Z (ZBase). The cursor Z is
        not used here: it moves with the wheel, while the imagery of both canvases is
        rectified onto the fixed projection plane.
        """
        main_transform = self.qgis_main_canvas.getCoordinateTransform()
        main_width = self.qgis_main_canvas.width()
        main_height = self.qgis_main_canvas.height()
        if not main_transform or main_width <= 0 or main_height <= 0:
            return None

        # extent() is an unrotated bounding box. Convert the visible viewport
        # corners after the main canvas rotation to preserve its actual outline.
        main_viewport_polygon = [
            main_transform.toMapCoordinates(0, 0),
            main_transform.toMapCoordinates(main_width, 0),
            main_transform.toMapCoordinates(main_width, main_height),
            main_transform.toMapCoordinates(0, main_height),
            main_transform.toMapCoordinates(0, 0),
        ]
        limits_geometry = self._reproject_geometry_to_world(
            QgsGeometry.fromPolygonXY([main_viewport_polygon])
        )

        const_geometry = limits_geometry.constGet()
        vertex_count = const_geometry.vertexCount() if const_geometry else 0
        if vertex_count < 4:
            return None

        world_points = [
            QgsPointXY(limits_geometry.vertexAt(i).x(), limits_geometry.vertexAt(i).y())
            for i in range(vertex_count)
        ]

        if not self.trf_wld2prp or not self._is_stereo_projection_active():
            return world_points

        try:
            z_base = float(getattr(self.parent, '_z_proj_plane', 0.0)) if self.parent else 0.0
            projected_points: List[QgsPointXY] = []
            for point in world_points:
                photo_point = self.trf_wld2prp.execute_prp_wrl2pht(QgsPoint(point.x(), point.y(), z_base))
                if photo_point is None:
                    QgsMessageLog.logMessage("Could not project SWM viewport corner to photo",
                                             "SWM-3D", Qgis.Warning)
                    return None
                projected_point = self.trf_wld2prp.execute_pht2prp(photo_point)
                if projected_point is None:
                    QgsMessageLog.logMessage("Could not project SWM viewport corner to plane",
                                             "SWM-3D", Qgis.Warning)
                    return None
                projected_points.append(self._reproject_projection_point(projected_point))
            return projected_points
        except Exception as e:
            QgsMessageLog.logMessage(f"Error projecting SWM viewport: {str(e)}", "SWM-3D", Qgis.Warning)
            return None

    def main_canvas_matching_extent(self) -> Optional[QgsRectangle]:
        """
        Extent to apply to this stereo canvas so it covers the same ground as the
        main canvas, once the photogrammetric projection and the canvas rotation
        (applied around the extent centre) are taken into account.
        """
        polygon = self._main_canvas_limits_polygon()
        if not polygon:
            return None

        try:
            unique_points = polygon[:-1] if len(polygon) > 4 and polygon[0] == polygon[-1] else polygon
            if len(unique_points) < 4:
                return None

            center_x = sum(p.x() for p in unique_points) / len(unique_points)
            center_y = sum(p.y() for p in unique_points) / len(unique_points)

            rotation = float(self.rotation()) if hasattr(self, 'rotation') else 0.0
            if abs(rotation) >= 0.05:
                # QgsMapSettings rotates the extent around its centre by the canvas
                # rotation, so un-rotating the visible quad by -rotation recovers it.
                transform = QTransform()
                transform.translate(center_x, center_y)
                transform.rotate(-rotation)
                transform.translate(-center_x, -center_y)
                mapped = [transform.map(p.x(), p.y()) for p in unique_points]
                xs = [x for x, _ in mapped]
                ys = [y for _, y in mapped]
                x_min, y_min, x_max, y_max = min(xs), min(ys), max(xs), max(ys)
            else:
                xs = [p.x() for p in unique_points]
                ys = [p.y() for p in unique_points]
                x_min, y_min, x_max, y_max = min(xs), min(ys), max(xs), max(ys)

            extent = QgsRectangle(x_min, y_min, x_max, y_max)
            if extent.width() <= 0 or extent.height() <= 0:
                return None
            return extent
        except Exception:
            return None

    def apply_main_canvas_matching_extent(self, forced_mupp: Optional[float] = None) -> Optional[bool]:
        """
        Applies the extent matching the main canvas view.
        When forced_mupp is given, the extent is resized (kept centred) to that
        map-units-per-pixel value instead of its own naturally computed one, so
        that both stereo canvases can be forced to the same zoom level even
        though each photo's perspective footprint is a different quadrilateral.
        Returns None when it cannot be computed, False when no change was needed.
        """
        extent = self.main_canvas_matching_extent()
        if extent is None:
            return None

        if forced_mupp is not None and forced_mupp > 0.0 and self.width() > 0 and self.height() > 0:
            center = extent.center()
            half_w = forced_mupp * self.width() / 2.0
            half_h = forced_mupp * self.height() / 2.0
            extent = QgsRectangle(center.x() - half_w, center.y() - half_h, center.x() + half_w, center.y() + half_h)

        # extent() reports the aspect-adjusted rectangle, so equivalence is checked on
        # centre and map units per pixel instead of on the raw rectangle corners.
        current = self.extent()
        if current is not None and not current.isEmpty() and self.width() > 0 and self.height() > 0:
            target_mupp = max(extent.width() / self.width(), extent.height() / self.height())
            current_mupp = float(self.mapUnitsPerPixel())
            tolerance = max(max(current_mupp, target_mupp) * 0.01, 1e-6)
            if (
                abs(current.center().x() - extent.center().x()) <= tolerance
                and abs(current.center().y() - extent.center().y()) <= tolerance
                and abs(current_mupp - target_mupp) <= max(current_mupp, target_mupp) * 0.001
            ):
                return False

        self.setExtent(extent)
        return True

    def render_complete(self):
        """Draws a rectangle corresponding to the main canvas extent in this canvas."""

        if self.parent and not self.parent.isVisible():
            return

        if not self.show_main_canvas_limits:
            if self.limits:
                self.limits.hide()
            return

        limits_polygon = self._main_canvas_limits_polygon()
        if not limits_polygon:
            return
        limits_geometry = QgsGeometry.fromPolygonXY([limits_polygon])

        # Keep and update a single rubber band instance to avoid scene mismatch warnings.
        needs_new_limits = self.limits is None
        if self.limits:
            try:
                limits_scene = self.limits.scene() if hasattr(self.limits, 'scene') else None
                canvas_scene = self.scene() if hasattr(self, 'scene') else None
                if canvas_scene and limits_scene and limits_scene != canvas_scene:
                    self._safe_remove_item(self.limits)
                    self.limits = None
                    needs_new_limits = True
            except Exception:
                self.limits = None
                needs_new_limits = True

        if needs_new_limits:
            self.limits = QgsRubberBand(self, QgsWkbTypes.PolygonGeometry)
            border_color = QColor(200, 200, 200)  # Gray color for the border
            self.limits.setColor(border_color)
            self.limits.setWidth(1)
            self.limits.setFillColor(QColor(0, 0, 0, 0))  # QColor(Qt.GlobalColor.transparent)

        if not self.limits:
            return

        self.limits.setToGeometry(limits_geometry, None)
        self.limits.show()

    def sync_cursor(self, point_xy):
        """
        Cursor movement event sent by the parent.
        Updates the position of the cursor marker in the canvas.
        """
        # Just update position, don't sync properties on every mouse move (too expensive)
        self.update_cursor()

    def _is_layer_visible_at_main_canvas_scale(self, layer) -> bool:
        """
        Evaluates layer scale visibility using the main canvas scale, not this stereo canvas.
        """
        try:
            if not layer or not hasattr(layer, 'hasScaleBasedVisibility'):
                return True
            if not layer.hasScaleBasedVisibility():
                return True

            if not self.qgis_main_canvas or not hasattr(self.qgis_main_canvas, 'scale'):
                return True

            main_scale = float(self.qgis_main_canvas.scale())
            if not math.isfinite(main_scale) or main_scale <= 0.0:
                return True

            if hasattr(layer, 'isInScaleRange'):
                return bool(layer.isInScaleRange(main_scale))

            # Fallback for API variants where isInScaleRange is unavailable.
            minimum_scale = float(layer.minimumScale()) if hasattr(layer, 'minimumScale') else 0.0
            maximum_scale = float(layer.maximumScale()) if hasattr(layer, 'maximumScale') else 0.0

            if minimum_scale > 0.0 and main_scale < minimum_scale:
                return False
            if maximum_scale > 0.0 and main_scale > maximum_scale:
                return False
            return True
        except Exception:
            return True

    @staticmethod
    def _is_hidden_by_unchecked_parent_group(node) -> bool:
        """Returns True when a layer-tree node has any unchecked parent group."""
        try:
            parent_node = node.parent() if hasattr(node, 'parent') else None
            while parent_node is not None:
                checked_getter = getattr(parent_node, 'itemVisibilityChecked', None)
                if callable(checked_getter):
                    try:
                        if not bool(checked_getter()):
                            return True
                    except Exception:
                        pass
                parent_getter = getattr(parent_node, 'parent', None)
                parent_node = parent_getter() if callable(parent_getter) else None
        except Exception:
            return False
        return False

    def sync_layers(self):
        # Get visible layers from the project layer tree (canonical visibility state).
        # This avoids stale snapshots that can happen around legend toggle events.
        layers_main = []

        tree_lookup_available = False
        project = QgsProject.instance()
        if project:
            root = project.layerTreeRoot()
            if root is not None:
                tree_lookup_available = True
                for node in root.findLayers():
                    layer = node.layer()
                    if not layer:
                        continue

                    tree_visible = bool(node.isVisible())
                    hidden_by_parent_group = self._is_hidden_by_unchecked_parent_group(node)

                    # Stereo overrides are independent from the main tree toggle.
                    # This allows layers hidden in main canvas to remain visible in stereo.
                    stereo_visible = tree_visible
                    if self.parent and hasattr(self.parent, 'is_layer_visible_in_stereo'):
                        stereo_visible = bool(self.parent.is_layer_visible_in_stereo(layer, tree_visible))
                    # Parent/group visibility is authoritative only for unchecked groups.
                    # A layer unchecked in main tree may still be explicitly visible in stereo.
                    if hidden_by_parent_group:
                        stereo_visible = False
                    stereo_visible = bool(stereo_visible)

                    if stereo_visible and self._is_layer_visible_at_main_canvas_scale(layer):
                        layers_main.append(layer)

        if not tree_lookup_available:
            # Fallback to canvas layers if tree lookup is unavailable.
            layers_main = [
                layer
                for layer in self.qgis_main_canvas.layers()
                if self._is_layer_visible_at_main_canvas_scale(layer)
            ]

        layers_self = []  # Get the layers from this canvas
        swm_layer_found = False
        self.layers_z = []
        active_z_layer_ids = set()

        # Loop through the layers to short them properly in ONE SWM layer, several vector layers with Z (with geometry generator) 
        # and other layers without Z (copied as they are)
        for layer_main in layers_main:
            if is_sgd_swm_layer(layer_main):
                # TODO: Assign to layer default CRS service
                # Set own styles for canvas URL
                # Styles in uppercase <==> problems :-(
                if swm_layer_found:
                    # Only first swm layer is used
                    continue
                swm_layer_found = True
                sigrid_layer_main_url = layer_main.source()
                style_value = 'PhotoLeft' if self.is_left else 'PhotoRight'
                if self.parent and bool(getattr(self.parent, 'false_color_cir', False)):
                    # False color (Cir) option requests CirPhotoLeft/CirPhotoRight styles.
                    style_value = f'Cir{style_value}'
                sigrid_layer_self_url = re.sub(r'styles(=[^&]*)?', f'styles={style_value}', sigrid_layer_main_url, flags=re.IGNORECASE)
                cached_swm = self._swm_layer_cache.get(sigrid_layer_self_url)
                if cached_swm and cached_swm.isValid():
                    # Reuse existing WMS layer instance to avoid new service requests.
                    self.layer_swm = cached_swm
                else:
                    # https://gis.stackexchange.com/questions/467847/creating-qgsrasterlayer-from-wms-layer-using-pyqgis-in-qgis-3-28
                    # This triggers an initial server request (GETCAPABILITIES)
                    self.layer_swm = QgsRasterLayer(sigrid_layer_self_url, style_value, 'wms')
                    self._swm_layer_cache[sigrid_layer_self_url] = self.layer_swm
                # Visibility by scale is evaluated against the main canvas above.
                # Disable local stereo-canvas scale checks to avoid VR/device drift.
                self.layer_swm.setScaleBasedVisibility(False)
                layers_self.append(self.layer_swm)  
            elif is_z_layer(layer_main):
                active_z_layer_ids.add(layer_main.id())
                # Layer has Z values. Must apply Geometry Generator
                # Copy layer_main to apply Geometry Generator. Ensure the CRS and other properties are the same
                # 1) Create an independent logical view for the secondary canvas.
                layer_copy = None

                # Editable layers keep unsaved features in edit buffers. Use a materialized
                # snapshot so stereo canvases render those in-progress edits immediately.
                if layer_main.isEditable():
                    try:
                        layer_copy = layer_main.materialize(QgsFeatureRequest())
                        if layer_copy and layer_copy.isValid():
                            layer_copy.setName(layer_main.name())
                            self._z_layer_cache[layer_main.id()] = layer_copy
                    except Exception as e:
                        QgsMessageLog.logMessage(
                            f"SYNC_LAYER: Error materializing editable layer '{layer_main.name()}': {str(e)}",
                            "SWM-3D",
                            Qgis.Warning,
                        )
                        layer_copy = None

                if layer_copy is None:
                    layer_copy = self._z_layer_cache.get(layer_main.id())
                    if layer_copy is None or not layer_copy.isValid() or layer_copy.source() != layer_main.source():
                        layer_copy = QgsVectorLayer(layer_main.source(), layer_main.name(), layer_main.providerType())
                        self._z_layer_cache[layer_main.id()] = layer_copy
                source_crs = layer_main.crs()
                if source_crs and source_crs.isValid():
                    layer_copy.setCustomProperty("swm_source_authid", source_crs.authid())
                    # Keep declared CRS aligned with source layer so feature filtering by extent works correctly.
                    layer_copy.setCrs(source_crs)
                # Update (only once: is_left). Not sure if required. Disabled for now.
                # if self.is_left:
                #     layer_main.rendererChanged.connect(lambda: self.parent.trigger_sync_renderer_layerz(layer_copy.name()))
                # 2) Copy all styles from the original layer
                symbol = layer_main.renderer().symbol().clone()
                if symbol is None:
                    QgsMessageLog.logMessage(f"SYNC_LAYER Layer: {layer_main.name()}-{'LEFT' if self.is_left else 'RIGHT'}. "
                                             f"Style could not be interpreted.", "SWM-3D", Qgis.Error)
                    continue
                # 3) Create an initial placeholder Geometry Generator since perspective/projection is not known yet
                # A new expression will be created later once transformation data is available.
                # This dummy expression renders the layer in 2D without transformation (points render too, but without Z)
                symbol_layer = QgsGeometryGeneratorSymbolLayer.create({'geometryModifier': '$geometry'})
                if symbol_layer is None:
                    continue
                symbol_layer.setSubSymbol(symbol)
                # 4) Replace symbol layer (layer 0)
                final_symbol = QgsSymbol.defaultSymbol(layer_main.geometryType())
                if final_symbol is None:
                    continue
                final_symbol.changeSymbolLayer(0, symbol_layer) 
                # 5) Assign renderer
                renderer = QgsSingleSymbolRenderer(final_symbol)
                layer_copy.setRenderer(renderer) 
                # Scale visibility is resolved with the main canvas scale in sync_layers.
                # Keep stereo copies independent from their local render-context scale.
                layer_copy.setScaleBasedVisibility(False)
                self.layers_z.append(layer_copy)
                layers_self.append(layer_copy)
            else:
                # Keep layers that are neither SWM nor Z-enabled
                layers_self.append(layer_main)

        if not swm_layer_found:
            self.layer_swm = None

        # Remove stale cached Z copies from layers no longer present.
        for layer_id in list(self._z_layer_cache.keys()):
            if layer_id not in active_z_layer_ids:
                del self._z_layer_cache[layer_id]

        if self._layer_stack_changed(layers_self):
            self.setLayers(layers_self)

        # Re-apply current 3D transform expression after any visibility/order sync.
        # Without this, toggling a Z layer can leave it in 2D ($geometry)
        # until another SWM WMS reply arrives.
        self._apply_current_transform_to_z_layers()
        
        # Force map canvas item synchronization after changing layers
        self.force_sync_canvas_items()

    def _layer_stack_changed(self, layers) -> bool:
        """Returns True when the canvas layer stack differs by identity/order."""
        try:
            current = self.layers()
            if len(current) != len(layers):
                return True
            for current_layer, new_layer in zip(current, layers):
                current_id = current_layer.id() if hasattr(current_layer, 'id') else id(current_layer)
                new_id = new_layer.id() if hasattr(new_layer, 'id') else id(new_layer)
                if current_id != new_id:
                    return True
            return False
        except Exception:
            return True

    def _build_current_geometry_expression(self, layer: QgsVectorLayer) -> str:
        """
        Builds the current Geometry Generator expression for a Z layer.
        Returns a 2D passthrough when no photogrammetric transform is available.
        """
        geometry_input_expr = "$geometry"

        if not self._is_stereo_projection_active() or not self.trf_wld2prp:
            return geometry_input_expr

        flight_crs = self._get_world_crs()
        if not flight_crs or not flight_crs.isValid():
            raise ValueError("Missing valid flight CRS for SWM geometry expression")
        flight_definition = flight_crs.authid() or flight_crs.toWkt()

        layer_authid = str(layer.customProperty("swm_source_authid", "")).strip()
        if not layer_authid:
            layer_crs = layer.crs()
            layer_authid = layer_crs.authid() if layer_crs and layer_crs.isValid() else ""

        layer_definition = layer_authid or layer.crs().toWkt()
        flight_literal = flight_definition.replace("'", "''")
        layer_literal = layer_definition.replace("'", "''")
        if flight_definition != layer_definition:
            geometry_input_expr = f"transform($geometry,'{layer_literal}','{flight_literal}')"

        side = 'left' if self.is_left else 'right'
        perspective_expr = (
            f"perspective_swm_transform({geometry_input_expr},'{side}','{self.trf_wld2prp.txt_perspective}','{self.trf_wld2prp.txt_projective}')"
        )

        if flight_definition != layer_definition:
            # The plane is in flight CRS. QGIS expects layer CRS here and then
            # transforms the generated geometry to the destination canvas CRS.
            return f"transform({perspective_expr},'{flight_literal}','{layer_literal}')"

        return perspective_expr

    def _apply_current_transform_to_z_layers(self) -> bool:
        """
        Applies the current Geometry Generator expression to all cached Z layers.
        Returns True when at least one layer expression changed.
        """
        expressions_updated = False

        for layer in self.layers_z:
            symbol_layer = layer.renderer().symbol().symbolLayer(0)
            if not isinstance(symbol_layer, QgsGeometryGeneratorSymbolLayer):
                QgsMessageLog.logMessage(
                    f"Unexpected SymbolLayer type in layer {layer.name()}: {type(symbol_layer)}",
                    "SWM-3D",
                    Qgis.Warning,
                )
                continue

            expression = self._build_current_geometry_expression(layer)
            current_expression = symbol_layer.geometryExpression()
            if current_expression != expression:
                symbol_layer.setGeometryExpression(expression)
                layer.triggerRepaint()
                expressions_updated = True

        return expressions_updated

    def _on_own_canvas_refreshed(self):
        """
        Called when this stereo canvas finishes a render cycle (mapCanvasRefreshed).
        At this point the WMS layer image is already cached, so calling
        triggerRepaint() on Z layers will NOT trigger a new WMS GetMap request.
        This prevents the duplicate-request cascade caused by processing WMS reply
        headers (update_data_from_wms_header) and immediately calling triggerRepaint().
        """
        if self._pending_z_update:
            self._pending_z_update = False
            self._apply_current_transform_to_z_layers()
        self._flush_pending_limits_update()
        # Let the window recompute extents if this render cycle delivered a new
        # photogrammetric transform (see _on_stereo_canvas_render_finished).
        parent = self.parent
        if parent is not None:
            notifier = getattr(parent, '_on_stereo_canvas_render_finished', None)
            if callable(notifier):
                notifier(self)

    def update_data_from_wms_header(self, reply) -> bool:
        """
        Update photogrammetric transformation parameters from a SWM WMS reply.
        Returns True when the transform differs from the previously applied one
        (e.g. the view moved onto a different photo model), so the parent window
        can recompute the stereo extents that were derived from the old transform.
        """
        flight_definition = reply.rawHeader(b'sigrid_crssrc').data().decode('utf-8').strip()
        if flight_definition.isdecimal():
            flight_definition = f"EPSG:{flight_definition}"
        flight_crs = QgsCoordinateReferenceSystem(flight_definition)
        if not flight_crs.isValid():
            transform_signature = ('invalid', flight_definition)
            transform_changed = transform_signature != self._last_wms_transform_signature
            self._last_wms_transform_signature = transform_signature
            self.trf_wld2prp = None
            self._flight_crs = None
            QgsMessageLog.logMessage(
                f"CRS: Missing or invalid sigrid_crssrc header ({flight_definition!r}); "
                "SWM photogrammetric projection disabled.",
                "SWM-3D", Qgis.Warning,
            )
            # Defer Z-layer expression update to _on_own_canvas_refreshed so the
            # in-flight render is not cancelled (no extra WMS GetMap request).
            self._pending_z_update = True
            return transform_changed
        trf = TrfWldToPrjPln()
            
        # Get transform perspective point Z to photo from the reply headers
        txt_trf_wrl2pht = reply.rawHeader(b'SIGRID_PhtTransWorld3DToPhoto').data().decode('utf-8')
        trf.read_perspective(txt_trf_wrl2pht)

        # Get transform photo to projection plane from the reply headers
        txt_trf_pht2prp = reply.rawHeader(b'SIGRID_PhtTransPhotoToCanvas').data().decode('utf-8')
        trf.read_projective(txt_trf_pht2prp)

        transform_signature = (flight_definition, txt_trf_wrl2pht, txt_trf_pht2prp)
        transform_changed = transform_signature != self._last_wms_transform_signature
        self._last_wms_transform_signature = transform_signature
        
        self._flight_crs = flight_crs
        self.trf_wld2prp = trf
        self._update_z_text_world_anchor()

        # Update Geometry Generator for Z layers.
        # Do NOT call _apply_current_transform_to_z_layers() here: this handler runs
        # while the WMS render job is still in flight, so triggerRepaint() would
        # cancel it and re-render ALL layers BEFORE the WMS image is cached,
        # issuing a second identical GetMap request on every zoom/pan.
        # Defer it to _on_own_canvas_refreshed (mapCanvasRefreshed), where the WMS
        # image is already cached and the repaint is free of network requests.
        self._pending_z_update = True
        self.schedule_limits_update()
        return transform_changed
