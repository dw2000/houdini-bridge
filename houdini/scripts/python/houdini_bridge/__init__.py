"""Bridge that lets hou_send.py run Python in this Houdini session.

Started by uiready.py in graphical sessions. The DW Bridge shelf has buttons
for the common controls. From Houdini's Python Shell:

    import houdini_bridge
    houdini_bridge.status()     what is running
    houdini_bridge.pause()      refuse new code until resume()
    houdini_bridge.resume()
    houdini_bridge.stop()
    houdini_bridge.start()
    houdini_bridge.restart()    reload the bridge code from disk, keep variables
    houdini_bridge.backup()     save a timestamped copy of the scene as it is now

After editing other Python modules on disk, `import DW_pyreload` and
`DW_pyreload.reload()` make the session run the new code. DW_pyreload is in
the pipeline's library, not here. The Reload Python shelf button runs it.

Nothing here imports hou at module level, so hou_send.py can import
houdini_bridge.protocol outside Houdini.
"""
# The running (or last) server.Bridge. restart() hands this same dict to the
# new copy of the package, so older references to the package keep working.
_state = {"bridge": None, "failed_id": None}

# Read by DW_pyreload: reloading this package in place would pull the code
# out from under the running bridge.
__no_reload__ = "the bridge reloads itself with houdini_bridge.restart()."


def _say(message, important=False):
    """Show a message in Houdini's status bar."""
    try:
        import hou
        severity = hou.severityType.ImportantMessage if important else hou.severityType.Message
        hou.ui.setStatusMessage(message, severity=severity)
    except Exception:
        pass


def is_running():
    bridge = _state["bridge"]
    return bridge is not None and bridge.running


def is_paused():
    bridge = _state["bridge"]
    return bridge is not None and bridge.paused


def start():
    """Start the bridge. Call on Houdini's main thread."""
    if is_running():
        return _state["bridge"]
    old = _state["bridge"]
    # Reusing the id of a failed start replaces its session file.
    session_id = old.id if old else _state["failed_id"]
    try:
        from . import server
        # After a stop, keep the session id, the variables from earlier calls
        # and the pause. The scene gets a new name, because nobody was
        # watching whether it was replaced in the meantime.
        bridge = server.Bridge(namespace=old.namespace if old else None,
                               session_id=session_id,
                               paused=old.paused if old else False)
        bridge.start()
    except Exception as error:
        _report_failed_start(session_id, error)
        raise
    if old is not None:
        old.release()
    _state["bridge"] = bridge
    return bridge


def _report_failed_start(session_id, error):
    """Let the artist and hou_send.py see that the bridge is not up."""
    import os
    import secrets
    from . import protocol
    _say("Claude bridge failed to start: %s" % error, important=True)
    _state["failed_id"] = session_id or secrets.token_hex(3)
    try:
        import hou
        protocol.write_session({
            "id": _state["failed_id"], "pid": os.getpid(),
            "process_created": protocol.process_created(os.getpid()),
            "houdini": hou.applicationVersionString(), "hip": hou.hipFile.path(),
            "state": "failed", "error": "%s: %s" % (type(error).__name__, error)})
    except Exception:
        pass


def stop():
    if is_running():
        _state["bridge"].stop()


def restart():
    """Load the bridge code from disk again and switch to it, keeping the
    session id, scene name, pause and variables from earlier calls.

    The new code is loaded beside the old code and its bridge is started
    before the old one stops. If either step fails, the old bridge carries on
    untouched and the error goes back to the caller.
    """
    import importlib
    import sys
    package = "houdini_bridge"
    old_modules = {name: module for name, module in sys.modules.items()
                   if name == package or name.startswith(package + ".")}
    for name in old_modules:
        del sys.modules[name]
    old = _state["bridge"]
    try:
        importlib.invalidate_caches()
        new_package = importlib.import_module(package)
        server = importlib.import_module(package + ".server")
        importlib.import_module(package + ".tools")
        bridge = server.Bridge(namespace=old.namespace if old else None,
                               session_id=old.id if old else None,
                               paused=old.paused if old else False,
                               scene=old.scene if old and old.running else None)
        bridge.start()
    except BaseException:
        for name in list(sys.modules):
            if name == package or name.startswith(package + "."):
                del sys.modules[name]
        sys.modules.update(old_modules)
        if old is not None and old.running:
            old.install_guard()     # the failed bridge may have taken it down
        raise
    if old is not None:
        old.release()
    new_package._state = _state
    _state["bridge"] = bridge
    return bridge


def pause():
    """Refuse new code, and withdraw code that is waiting, until resume()."""
    if _state["bridge"] is not None:
        _state["bridge"].set_paused(True)


def resume():
    if _state["bridge"] is not None:
        _state["bridge"].set_paused(False)


def status():
    if not is_running():
        print("Bridge is not running")
    else:
        print(_state["bridge"].describe())


def backup():
    """Save a timestamped copy of the scene as it is now, unsaved changes
    included, and return its path.

    The copy goes to $HOUDINI_BACKUP_DIR, or a `backup` folder beside the
    scene file, or the bridge's own backups folder for a never-saved scene.
    The open scene keeps its name and its unsaved state.
    """
    from . import server
    return server.save_backup()


# --- shelf tools -----------------------------------------------------------

def _log_click(text):
    bridge = _state["bridge"]
    if bridge is not None:
        from . import protocol
        protocol.append_log(bridge.id + ".log", "shelf button: " + text)


def toggle_pause():
    """Pause the bridge, or resume it if paused."""
    _log_click("Pause / Resume")
    if not is_running():
        _say("Claude bridge is stopped. Use Stop / Start to start it.", important=True)
    elif is_paused():
        resume()
        _say("Claude bridge resumed: Claude can run code in this session again.")
    else:
        pause()
        _say("Claude bridge PAUSED: Claude cannot run code in this session.", important=True)


def toggle_running():
    """Stop the bridge, or start it if stopped."""
    _log_click("Stop / Start")
    if is_running():
        stop()
        _say("Claude bridge STOPPED: Claude cannot reach this session.", important=True)
    else:
        start()


def backup_tool():
    """Save a backup copy and say where it went."""
    _log_click("Backup Scene")
    try:
        path = backup()
    except Exception as error:
        _say("Backup failed: %s" % error, important=True)
        raise
    _say("Backup saved: %s" % path)
    return path


def reload_python_tool():
    """Reload every Python module whose file changed on disk, with the
    pipeline's DW_pyreload module, and say which in the status bar."""
    _log_click("Reload Python")
    try:
        import DW_pyreload
    except ImportError:
        _say("Reload Python needs DW_pyreload.py, which is not on this session's "
             "Python path.", important=True)
        return []
    return DW_pyreload.tool()
