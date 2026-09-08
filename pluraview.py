"""
pluraview.py

Support for beam-splitter stereo displays of the 3D PluraView family.

These displays are normally driven through OpenGL quad-buffer by photogrammetric
workstations. This plugin does not use quad-buffer at all: the stereo pair is
composed by software, sending one full-resolution eye image to each panel of the
display.

Two hardware configurations are supported:

- Dual screen: both panels are exposed as two independent screens. The stereo
  window spans both and each eye canvas is placed exactly over one panel.
- Spanned screen: both panels are exposed as a single tall screen. This module
  reports "not-dual" and the caller falls back to the generic top/bottom split.
"""

from typing import List, Optional

from qgis.PyQt.QtCore import QRect, Qt
from qgis.PyQt.QtGui import QTransform
from qgis.PyQt.QtWidgets import QInputDialog

# Stereo mode id and label used by the stereo mode selection dialog.
PLURAVIEW_STEREO_ID = 4
PLURAVIEW_MODE_LABEL = "4 PluraView"

# Returned by resolve_screens when the display is not exposed as two screens.
NOT_DUAL_SCREEN = "not-dual"


class PluraViewLayout:
    """Resolves the PluraView panels and keeps one eye canvas over each of them."""

    def __init__(self, window):
        self._window = window
        self._screen_rects: List[QRect] = []
        self._container = None

    @property
    def is_dual_screen(self) -> bool:
        """True when PluraView is driven as two independent screens (one per eye)."""
        return self._window.stereo_id == PLURAVIEW_STEREO_ID and len(self._screen_rects) == 2

    def resolve_screens(self, screens, current_screen) -> Optional[str]:
        """
        Resolves the two panels of the display and sizes the stereo window over them.

        Returns None when both panels were resolved, NOT_DUAL_SCREEN when the display
        is exposed as a single screen, or an error message.
        """
        candidates = [screen for screen in screens if screen != current_screen]
        if len(candidates) < 2:
            self._screen_rects = []
            return NOT_DUAL_SCREEN

        if len(candidates) > 2:
            panels = self._ask_panels(candidates)
            if isinstance(panels, str):
                return panels
        else:
            # Upper panel first, so the first stereo slot always feeds the same eye.
            panels = sorted(candidates, key=lambda s: (s.geometry().top(), s.geometry().left()))

        self._screen_rects = [QRect(panel.geometry()) for panel in panels]
        window_rect = self._screen_rects[0].united(self._screen_rects[1])
        self._window.swm_screen_geometry = window_rect
        # Decorations would offset the panels and break the 1:1 screen mapping.
        self._window.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self._window.setGeometry(window_rect)
        return None

    def _ask_panels(self, candidates):
        selected = []
        for slot in ("first (upper) panel", "second (lower) panel"):
            names = [screen.name() for screen in candidates if screen not in selected]
            choice, ok = QInputDialog.getItem(
                self._window.iface.mainWindow(),
                "PluraView screens",
                f"Select the PluraView {slot}:",
                names,
                0,
                False,
            )
            if not ok:
                return "canceled"
            screen = next((s for s in candidates if s.name() == choice and s not in selected), None)
            if screen is None:
                return "Error: Selected screen not found."
            selected.append(screen)
        return selected

    def place(self, container, first, second):
        """Puts each eye canvas over one PluraView panel, at full panel resolution."""
        if container is None:
            return
        self._container = container
        for canvas, screen_rect in zip((first, second), self._screen_rects):
            if canvas is None:
                continue
            if canvas.parentWidget() is not container:
                canvas.setParent(container)
            canvas.setTransform(QTransform())
            canvas.setGeometry(QRect(container.mapFromGlobal(screen_rect.topLeft()), screen_rect.size()))
            canvas.show()

    def refresh(self):
        """Recomputes the panel placement after the stereo window moved or resized."""
        if self.is_dual_screen and self._container is not None:
            self._window._apply_stereo_composition()
