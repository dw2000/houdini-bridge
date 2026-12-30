"""A stand-in for a graphical Houdini session, for testing without Houdini.

    python fake_session.py <control_dir>

Runs the real houdini_bridge package against a fake `hou` module whose event
loop is this process's main thread. If FAKE_HDEFEREVAL points at a real
hdefereval.py from a Houdini install, that file is used unmodified.

What it imitates on purpose, because the bridge depends on it:
  - an undo group that changes nothing leaves no undo entry
  - undo is refused inside an undo group, and loading a scene clears the stack
  - adding or removing an event-loop callback needs a lock (the "HOM lock")
    that the main thread holds while it works
  - callbacks are removed by identity
  - a dialog keeps the idle callbacks going while it blocks its caller (this
    is a guess about Houdini: the bad case for the bridge)

Sent code and artist code change the scene with hou.edit("name").

Control files, created by the test runner inside <control_dir>:
    busy        while it exists the event loop does not run
    homlock     while it exists the main thread sits in a call holding the lock
    gil         the main thread holds Python's GIL for that many seconds
    artist.py   run on the main thread as the artist, then deleted
    quit        exits
"""
import contextlib
import ctypes
import importlib.util
import os
import re
import sys
import threading
import time
import types

sys.dont_write_bytecode = True
control = sys.argv[1]

hou = types.ModuleType("hou")
_hom_lock = threading.RLock()
_loop_callbacks = []
_hip_callbacks = []
_hip = {"path": os.environ.get("FAKE_HIP") or "C:/fake/untitled.hip"}


def _remove(callbacks, callback):
    for index, known in enumerate(callbacks):
        if known is callback:
            del callbacks[index]
            return
    raise RuntimeError("callback was not previously registered")


def _run_loop_callbacks():
    with _hom_lock:
        for callback in list(_loop_callbacks):
            callback()


class _UI(object):
    statuses = []

    def addEventLoopCallback(self, callback):
        with _hom_lock:
            _loop_callbacks.append(callback)

    def removeEventLoopCallback(self, callback):
        with _hom_lock:
            _remove(_loop_callbacks, callback)

    def setStatusMessage(self, message, severity=None):
        self.statuses.append(message)

    def displayMessage(self, message):
        end = time.time() + 1.5
        while time.time() < end:
            _run_loop_callbacks()
            time.sleep(0.02)


class _Undos(object):
    def __init__(self):
        self.stack = []
        self.open = None

    @contextlib.contextmanager
    def group(self, label):
        outer, self.open = self.open, []
        try:
            yield
        finally:
            edits, self.open = self.open, outer
            if edits:
                self.stack.append((label, edits))

    def undoLabels(self):
        return tuple(label for label, _ in reversed(self.stack))

    def performUndo(self):
        if self.open is not None:
            raise RuntimeError("Cannot undo within an undo group")
        for name in self.stack.pop()[1]:
            hou.nodes.remove(name)


class _HipFile(object):
    def path(self):
        return _hip["path"]

    def basename(self):
        return os.path.basename(_hip["path"])

    def addEventCallback(self, callback):
        _hip_callbacks.append(callback)

    def removeEventCallback(self, callback):
        _remove(_hip_callbacks, callback)


class _Text(object):
    def expandString(self, text, expand_tilde=True):
        return text.replace("$HIP", os.path.dirname(_hip["path"]))


class _Severity(object):
    Message, ImportantMessage = "Message", "ImportantMessage"


class _EventType(object):
    BeforeClear, AfterClear, BeforeLoad, AfterLoad, BeforeSave, AfterSave = (
        "BeforeClear", "AfterClear", "BeforeLoad", "AfterLoad", "BeforeSave", "AfterSave")


def _edit(name):
    hou.nodes.append(name)
    if hou.undos.open is not None:
        hou.undos.open.append(name)
    else:
        hou.undos.stack.append(("Artist: " + name, [name]))


def _open_scene(path):
    """File > Open."""
    _hip["path"] = path
    del hou.nodes[:], hou.undos.stack[:]
    for event in (_EventType.AfterClear, _EventType.AfterLoad):
        for callback in list(_hip_callbacks):
            callback(event)


def _new_scene():
    """File > New, which only clears."""
    _hip["path"] = "C:/fake/untitled.hip"
    del hou.nodes[:], hou.undos.stack[:]
    for callback in list(_hip_callbacks):
        callback(_EventType.AfterClear)


def _hscript(command):
    """Only `mwrite -n '<path>'`, which is all the bridge uses."""
    assert command.startswith("mwrite -n "), command
    quoted = command[len("mwrite -n "):].strip()
    quote, target = quoted[0], quoted[1:-1]
    assert quote in "'\"" and quoted[-1] == quote and quote not in target, command
    if quote == '"':
        target = re.sub(r"\$\w+", "", target)   # hscript expands variables here
    try:
        with open(target, "w") as f:
            f.write("fake hip")
    except OSError as error:
        return "", "Error creating file: %s\n" % error
    return "", ""


hou.ui = _UI()
hou.undos = _Undos()
hou.hipFile = _HipFile()
hou.text = _Text()
hou.hipFileEventType = _EventType
hou.severityType = _Severity
hou.nodes = []
hou.edit = _edit
hou.open_scene = _open_scene
hou.new_scene = _new_scene
hou.callbacks = lambda: (len(_loop_callbacks), len(_hip_callbacks))
hou.hscript = _hscript
hou.getenv = lambda name, default=None: (
    os.environ.get("FAKE_BACKUP_DIR", default) if name == "HOUDINI_BACKUP_DIR" else default)
hou.isUIAvailable = lambda: True
hou.applicationVersionString = lambda: "99.0.fake"
sys.modules["hou"] = hou

real = os.environ.get("FAKE_HDEFEREVAL")
if real:
    future = types.ModuleType("future")
    aliases = types.ModuleType("future.standard_library")
    aliases.install_aliases = lambda: None
    future.standard_library = aliases
    sys.modules["future"] = future
    sys.modules["future.standard_library"] = aliases
    spec = importlib.util.spec_from_file_location("hdefereval", real)
    hdefereval = importlib.util.module_from_spec(spec)
    sys.modules["hdefereval"] = hdefereval
    spec.loader.exec_module(hdefereval)
else:
    # The bridge only wraps this one function, to keep it off the main thread.
    def _would_freeze(code, *args, **kwargs):
        raise AssertionError("the real function would freeze Houdini here")

    hdefereval = types.ModuleType("hdefereval")
    hdefereval.executeInMainThreadWithResult = _would_freeze
    hdefereval.execute_in_main_thread_with_result = _would_freeze
    sys.modules["hdefereval"] = hdefereval

package = os.environ.get("FAKE_PACKAGE_DIR") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "houdini", "scripts", "python")
sys.path.insert(0, package)
import houdini_bridge  # noqa: E402


def flag(name):
    return os.path.exists(os.path.join(control, name))


try:
    if os.environ.get("FAKE_BREAK_START"):
        hou.hipFile.addEventCallback = None     # the artist can `del` this
    bridge = houdini_bridge.start()
    print("READY %s" % bridge.id, flush=True)
except Exception:
    print("READY failed", flush=True)

end = time.time() + 120
while time.time() < end and not flag("quit"):
    if not flag("busy"):
        if flag("artist.py"):
            with open(os.path.join(control, "artist.py"), encoding="utf-8") as f:
                exec(f.read(), {"hou": hou, "houdini_bridge": houdini_bridge})
            os.remove(os.path.join(control, "artist.py"))
        if flag("gil"):
            with open(os.path.join(control, "gil")) as f:
                duration = float(f.read())
            os.remove(os.path.join(control, "gil"))
            ctypes.PyDLL("kernel32").Sleep(int(duration * 1000))   # PyDLL keeps the GIL
        if flag("homlock"):
            with _hom_lock:
                while flag("homlock"):
                    time.sleep(0.02)
        _run_loop_callbacks()
    time.sleep(0.02)
