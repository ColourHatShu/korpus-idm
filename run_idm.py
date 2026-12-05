"""Desktop entry point for NexusDM (IDM Clone)."""

from __future__ import annotations

import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from idm_clone import __version__
from idm_clone.install_native_host import install_native_messaging_host, uninstall_native_messaging_host
from idm_clone.media_engine import find_ffmpeg, find_safe_js_runtimes, sanitize_environment_path
from idm_clone.ui.app_controller import AppController
from idm_clone.ui.main_window import MainWindow
from idm_clone.utils import get_app_logger


def main() -> int:
    sanitize_environment_path()
    if "--install-host" in sys.argv:
        install_native_messaging_host()
        return 0
    if "--uninstall-host" in sys.argv:
        uninstall_native_messaging_host()
        return 0

    try:
        import yt_dlp
        yt_ver = getattr(yt_dlp.version, "__version__", "unknown")
    except Exception:
        yt_ver = "missing"
    get_app_logger().info(
        "Korpus IDM v%s startup frozen=%s exe=%s yt-dlp=%s js_runtimes=%s ffmpeg=%s",
        __version__,
        getattr(sys, "frozen", False),
        sys.executable,
        yt_ver,
        list(find_safe_js_runtimes().keys()) or ["NONE"],
        find_ffmpeg() or "NONE",
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Korpus IDM")
    app.setQuitOnLastWindowClosed(False)

    controller = AppController(enable_ipc=True)
    window = MainWindow(controller, enable_tray=True)
    window.show()

    if "--setup-extension" in sys.argv or "--with-extension-wizard" in sys.argv:
        QTimer.singleShot(250, window.open_extension_setup)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
