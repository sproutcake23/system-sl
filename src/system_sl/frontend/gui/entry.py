"""Entry point for the ``system-sl`` command.

This module stays deliberately tiny. The GUI lives in
:mod:`system_sl.frontend.gui.main`, which pulls in the chat panel, the icon
font and the priority engine's NLP model. The background notifier
(``--bg``) needs none of that, so the dispatch happens here, before the GUI
module is ever imported.
"""

import sys

from system_sl.utils.logging_setup import configure_logging


def main() -> int:
    """Run the background notifier or the full GUI, depending on the flags."""
    if "--check-activitywatch" in sys.argv:
        configure_logging()
        from system_sl.services.aw_check import main as check_main

        return check_main(sys.argv)

    if "--aw-bg" in sys.argv:
        # aw_bg_main points the log at the ActivityWatch config directory, so
        # it must configure logging itself rather than inheriting this call.
        from system_sl.frontend.gui.aw_bg_main import main as aw_bg_main

        return aw_bg_main()

    if "--process-links" in sys.argv:
        configure_logging()
        from system_sl.knowledge.cli import main as links_main

        return links_main(sys.argv)

    if "--summarize-chats" in sys.argv:
        configure_logging()
        from system_sl.knowledge.chat_summary import summarize_cli

        return summarize_cli(sys.argv)

    configure_logging()
    # Repair installs that created the ActivityWatch database world-readable.
    # This runs before any window or tracker starts, and is a no-op when the
    # directory does not exist.
    from system_sl.utils.private_paths import harden_permissions

    harden_permissions()
    # Old pip/editable installs still have the retired spaCy packages. Remove
    # them before any GUI or model import; frozen builds skip this internally.
    # The scan walks package metadata (~50 ms), so it runs beside start-up
    # instead of delaying the window.
    import threading

    from system_sl.utils.nlp_migration import cleanup_legacy_nlp

    threading.Thread(
        target=cleanup_legacy_nlp, name="nlp-cleanup", daemon=True
    ).start()
    args = sys.argv[1:]
    if "--cli" in args or (args and args[0] == "cli"):
        from system_sl.frontend.cli import main as cli_main
        return cli_main()

    from system_sl.utils.audio_manager import initialize_audio

    # Warm the SQLite checkpointer while the rest of start-up runs. Opening it
    # on the first chat paint would otherwise pay the LangGraph SQLite import
    # (~0.5 s) on the GUI thread. The saver is created once under a lock with
    # ``check_same_thread=False``, so building it here is safe. The notifier
    # path does not use conversation memory, so skip it there.
    if "--bg" not in sys.argv:
        def _warm_checkpointer() -> None:
            try:
                from system_sl.chatbot.memory import get_checkpointer

                get_checkpointer()
            except Exception:
                pass

        threading.Thread(
            target=_warm_checkpointer, name="checkpointer-warmup", daemon=True
        ).start()

    if "--profile-startup" in sys.argv:
        import os as _os
        import time as _time

        _os.environ["SYSTEM_SL_STARTUP_T0"] = str(_time.perf_counter())

    initialize_audio()
    if "--bg" in sys.argv:
        from system_sl.frontend.gui.notifier import main as notifier_main
        return notifier_main()

    from system_sl.frontend.gui.main import main as app_main
    return app_main()


if __name__ == "__main__":
    sys.exit(main())
