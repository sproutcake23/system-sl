"""The guided tour renders inside the main window — no top-level windows."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton, QVBoxLayout, QWidget  # noqa: E402

from system_sl.frontend.gui.tour import GuidedTour, TourStep  # noqa: E402


def _top_level_count() -> int:
    return len(QApplication.topLevelWidgets())


def test_tour_creates_no_top_level_windows():
    app = QApplication.instance() or QApplication([])
    window = QWidget()
    layout = QVBoxLayout(window)
    button = QPushButton("Target")
    layout.addWidget(button)
    window.resize(800, 600)
    window.show()
    app.processEvents()

    before = _top_level_count()
    steps = [
        TourStep("Welcome", "hello", lambda: None),
        TourStep("Button", "the button", lambda: button),
    ]
    tour = GuidedTour(window, steps)
    tour.start()
    app.processEvents()

    # Card and spotlight overlay are children of the main window, and
    # stepping through the tour opens no new top-level widgets.
    assert tour.card.window() is window
    assert tour.card.parent() is window
    assert tour._overlay.parent() is window
    assert not tour.card.isWindow()
    assert _top_level_count() == before

    tour.next()
    app.processEvents()
    assert _top_level_count() == before
    assert tour._index == 1
    # Spotlight is aimed at the button (window-local), inside the window.
    target = tour._overlay._target
    assert target is not None
    assert target.intersects(window.rect())
    # Card stays inside the window too.
    assert window.rect().contains(tour.card.geometry().center())

    tour.finish()
    app.processEvents()
    assert _top_level_count() == before
    window.close()
    app.processEvents()
