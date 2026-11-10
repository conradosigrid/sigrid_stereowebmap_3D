"""
quadbuffer.py

OpenGL quad-buffer stereo output, the same mechanism used by photogrammetric
workstations (SOCET SET, etc.). The graphics driver routes the left buffer to one
eye and the right buffer to the other, so stereo displays configured for those
applications need no reconfiguration.

Both eye canvases stay mounted under the OpenGL widget and keep all their logic;
the widget only copies each eye frame into its stereo buffer. Requires Qt >= 6.5.
"""

from contextlib import contextmanager
from importlib import import_module

from qgis.PyQt.QtCore import QT_VERSION_STR, QTimer, Qt
from qgis.PyQt.QtGui import QPainter, QSurfaceFormat

if int(QT_VERSION_STR.split(".")[0]) >= 6:
    from PyQt6.QtOpenGLWidgets import QOpenGLWidget
else:
    QOpenGLWidget = import_module("qgis.PyQt.QtWidgets").QOpenGLWidget

QUAD_BUFFER_STEREO_ID = 4
QUAD_BUFFER_MODE_LABEL = "4 QuadBuffer"


@contextmanager
def stereo_default_format():
    """Qt only gives stereo buffers to windows created while the default format requests them."""
    previous = QSurfaceFormat.defaultFormat()
    stereo_format = QSurfaceFormat(previous)
    stereo_format.setStereo(True)
    QSurfaceFormat.setDefaultFormat(stereo_format)
    try:
        yield
    finally:
        QSurfaceFormat.setDefaultFormat(previous)


class QuadBufferStereoWidget(QOpenGLWidget):
    """Shows the left eye canvas in GL_BACK_LEFT and the right eye canvas in GL_BACK_RIGHT."""

    _FRAME_INTERVAL_MS = 40
    # Overlays repainted with update() emit no signal; recapture periodically anyway.
    _FORCED_REFRESH_TICKS = 6

    def __init__(self, on_stereo_unavailable, parent=None, on_stereo_available=None):
        super().__init__(parent)
        # Without a stereo widget format Qt calls paintGL once and copies it to both eyes.
        widget_format = QSurfaceFormat(self.format())
        widget_format.setStereo(True)
        self.setFormat(widget_format)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._on_stereo_unavailable = on_stereo_unavailable
        self._on_stereo_available = on_stereo_available
        self._sources = (None, None)
        self._frames = (None, None)
        self._watched = []
        self._dirty = True
        self._stereo_unavailable = False
        self._ticks_since_capture = 0
        self._timer = QTimer(self)
        self._timer.setInterval(self._FRAME_INTERVAL_MS)
        self._timer.timeout.connect(self._tick)

    def set_sources(self, left_eye, right_eye):
        """Sets the canvas shown to each eye."""
        self._sources = (left_eye, right_eye)
        for canvas in self._sources:
            if canvas is None or any(canvas is watched for watched in self._watched):
                continue
            self._watched.append(canvas)
            canvas.mapCanvasRefreshed.connect(self.mark_dirty)
            canvas.scene().changed.connect(self.mark_dirty)
        self.mark_dirty()

    def mark_dirty(self, *_args):
        self._dirty = True

    def _tick(self):
        if self._stereo_unavailable:
            return
        context = self.context()
        if self.isVisible() and (context is None or not context.isValid()):
            self._queue_stereo_unavailable()
            return
        self._ticks_since_capture += 1
        if not self._dirty and self._ticks_since_capture < self._FORCED_REFRESH_TICKS:
            return
        self._frames = tuple(canvas.grab() if canvas is not None else None for canvas in self._sources)
        self._dirty = False
        self._ticks_since_capture = 0
        self.update()

    def initializeGL(self):
        handle = self.window().windowHandle()
        context = self.context()
        stereo = (handle is not None and handle.format().stereo() and self.format().stereo()
                  and context is not None and context.isValid() and context.format().stereo())
        if not stereo or not hasattr(self, "currentTargetBuffer"):
            self._queue_stereo_unavailable()
        elif not self._stereo_unavailable and self._on_stereo_available is not None:
            QTimer.singleShot(0, self._on_stereo_available)

    def _queue_stereo_unavailable(self):
        if not self._stereo_unavailable:
            self._stereo_unavailable = True
            self._timer.stop()
            QTimer.singleShot(0, self._on_stereo_unavailable)

    def shutdown(self):
        self._timer.stop()
        for canvas in self._watched:
            try:
                canvas.mapCanvasRefreshed.disconnect(self.mark_dirty)
                canvas.scene().changed.disconnect(self.mark_dirty)
            except (RuntimeError, TypeError):
                pass
        self._watched.clear()
        self._sources = (None, None)
        self._frames = (None, None)

    def paintGL(self):
        index = 0
        if hasattr(self, "currentTargetBuffer"):
            if self.currentTargetBuffer() == QOpenGLWidget.TargetBuffer.RightBuffer:
                index = 1
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        frame = self._frames[index]
        if frame is not None and not frame.isNull():
            painter.drawPixmap(self.rect(), frame)
        painter.end()

    def showEvent(self, event):
        super().showEvent(event)
        self.mark_dirty()
        if not self._stereo_unavailable:
            self._timer.start()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)
