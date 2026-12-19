import sys
from pathlib import Path


def _fix_windowed_streams():
    # In the windowed .exe there is no console: stdout/stderr are None and
    # libraries that print would crash. Send them to a log file instead.
    if sys.stdout is None or sys.stderr is None:
        from .config import app_data_dir
        f = open(app_data_dir() / "app.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f


def main():
    _fix_windowed_streams()
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QIcon
    from PySide6.QtWidgets import QApplication

    from .ui import MainWindow
    from .version import APP_TITLE

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Salsabeel.Downloader")
        except Exception:
            pass

    app = QApplication(sys.argv)
    app.setApplicationName(APP_TITLE)
    app.setLayoutDirection(Qt.RightToLeft)
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    icon_path = base / "assets" / "icon.ico"
    icon = QIcon(str(icon_path)) if icon_path.exists() else None
    if icon:
        app.setWindowIcon(icon)
    w = MainWindow(icon)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
