# Houdini runs every pythonX.Ylibs/uiready.py on the Houdini path once the UI
# is ready, in graphical sessions only. This starts the Claude bridge.
# Set HOUDINI_BRIDGE_DISABLE=1 to skip it. It must never break startup, so
# failures go to the status bar and the bridge's log folder, not an exception.
def _start_houdini_bridge():
    import os
    if os.environ.get("HOUDINI_BRIDGE_DISABLE"):
        return
    try:
        import hou
        if not hou.isUIAvailable():
            return
        import houdini_bridge
        houdini_bridge.start()
    except Exception as error:
        try:
            hou.ui.setStatusMessage("Claude bridge failed to start: %s" % error,
                                    severity=hou.severityType.ImportantMessage)
        except Exception:
            pass
        try:
            import traceback
            from houdini_bridge import protocol
            protocol.append_log("startup-errors.log", traceback.format_exc())
        except Exception:
            pass


_start_houdini_bridge()
del _start_houdini_bridge
