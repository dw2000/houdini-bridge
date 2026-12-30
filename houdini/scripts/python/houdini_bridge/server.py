"""The Houdini side of the bridge.

Accepts authenticated connections from this machine and runs the code they
send on Houdini's main thread, one job at a time.

Network threads never call hou. They put jobs in a queue, and an idle callback
registered once on the main thread takes them out. (Calling hou, or
hdefereval, from a network thread can block for as long as Houdini is busy.)
Nothing here writes to Houdini's console; diagnostics go to a log file.
"""
import atexit
import collections
import contextlib
import ctypes
import io
import os
import secrets
import select
import socket
import sys
import threading
import time
import traceback

import hdefereval
import hou

from . import protocol

DEFAULT_MAX_OUTPUT = 20000
MAX_CONNECTIONS = 32


def press_escape():
    """Posts an Esc keypress to every visible top-level window of this
    process, which is how a cook is interrupted from outside: Houdini looks
    for Esc in its window messages while it cooks. Returns how many windows
    got it. Safe on any thread; it calls nothing in hou."""
    if os.name != "nt":
        return 0
    from ctypes import wintypes
    user32 = ctypes.WinDLL("user32")
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM,
                                    wintypes.LPARAM]
    pid, windows = os.getpid(), []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(window, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(window, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(window):
            windows.append(window)
        return True

    user32.EnumWindows(collect, 0)
    key_down, key_up, escape = 0x0100, 0x0101, 0x1B
    scan = user32.MapVirtualKeyW(escape, 0) << 16
    for window in windows:
        user32.PostMessageW(window, key_down, escape, 1 | scan)
        user32.PostMessageW(window, key_up, escape, 1 | scan | (0xC0 << 24))
    return len(windows)


class Job(object):
    """One request for the main thread: run code, undo a job, or ping.

    queued -> running -> done, or queued -> withdrawn. A withdrawn job never
    runs. State changes happen under the bridge's lock.
    """

    def __init__(self, request):
        self.id = request.get("job")
        if not protocol.valid_job_id(self.id):
            raise ValueError("bad job id %r" % (self.id,))
        self.kind = request["op"]
        self.code = str(request.get("code") or "")
        self.target = str(request.get("target") or "")   # undo: the job to undo
        self.label = " ".join(str(request.get("label") or "edit").split())[:60]
        self.scene = str(request.get("scene") or "")
        self.backup = bool(request.get("backup"))
        self.max_output = max(200, int(request.get("max_output") or DEFAULT_MAX_OUTPUT))
        # Both ends are on one machine, so the sender's clock is our clock.
        # Past this moment the sender may report "did not run".
        self.start_by = float(request["start_by"])
        self.run_timeout = min(max(float(request["run_timeout"]), 0.0), 3600.0)
        self.state = "queued"
        self.why = None                     # status to report if withdrawn
        self.cancellable = False            # its code is on the main thread now
        self.settled = threading.Event()    # done or withdrawn
        self.result = None


def save_backup():
    """Write a timestamped copy of the scene as it is now, unsaved changes
    included, and return its path. Main thread only.

    Uses hscript `mwrite -n`, which saves a copy without renaming the open
    scene or clearing its unsaved state. hou.hipFile.saveAsBackup() is not
    used because it fails on a scene that has never been saved.
    """
    scene = hou.hipFile.path()
    name, extension = os.path.splitext(hou.hipFile.basename())
    saved = os.path.isfile(scene)
    folder = hou.text.expandString(hou.getenv("HOUDINI_BACKUP_DIR") or "").strip() or "backup"
    if not os.path.isabs(folder):
        # Beside the scene file. A never-saved scene has no folder of its own.
        folder = (os.path.join(os.path.dirname(scene), folder) if saved
                  else os.path.join(protocol.home(), "backups"))
    os.makedirs(folder, exist_ok=True)
    stem = os.path.join(folder, "%s_bridge_%s" % (name, time.strftime("%Y%m%d-%H%M%S")))
    target, count = stem + (extension or ".hip"), 1
    while os.path.exists(target):  # two backups in one second must not collide
        count += 1
        target = "%s-%d%s" % (stem, count, extension or ".hip")
    target = target.replace("\\", "/")
    quote = '"' if "'" in target else "'"   # single quotes stop hscript expanding $
    _, errors = hou.hscript("mwrite -n %s%s%s" % (quote, target, quote))
    if errors.strip() or not os.path.isfile(target):
        raise RuntimeError(errors.strip() or "Houdini did not write %s" % target)
    return target


def _peer_closed(sock):
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class Bridge(object):
    def __init__(self, namespace=None, session_id=None, paused=False, scene=None):
        self.id = session_id or secrets.token_hex(3)
        self.namespace = namespace if namespace is not None else {"hou": hou}
        # So that a script's `if __name__ == "__main__":` block runs.
        self.namespace["__name__"] = "__main__"
        self.running = False
        self.paused = bool(paused)
        # Names the scene that is open. Random, and new whenever the scene is
        # replaced or the bridge was off for a while, so a value a caller has
        # seen can never come to mean another scene.
        self.scene = scene or secrets.token_hex(3)
        self._lock = threading.Lock()
        self._stopping = threading.Event()
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        self._queue = collections.deque()
        self._current = None        # job the main thread is dealing with
        self._last_tick = time.time()   # when Houdini was last seen idle
        self._hip = ""
        self._sock = None
        self._port = None
        self._token = None
        self._static = {}
        self._owns_file = False     # the session file is ours to change
        self._main_thread = None
        self._guard = None
        # hou removes a callback only if it gets the same object back.
        self._tick_callback = self._tick
        self._hip_callback = self._on_hip_event

    # --- lifecycle (main thread) -------------------------------------------

    def start(self):
        try:
            self._start()
        except BaseException:
            self._shut_down()
            raise

    def _start(self):
        self._main_thread = threading.get_ident()
        self._token = secrets.token_hex(32)
        self._hip = hou.hipFile.path()
        self._static = {
            "id": self.id,
            "pid": os.getpid(),
            "process_created": protocol.process_created(os.getpid()),
            "houdini": hou.applicationVersionString(),
            "python": "%d.%d.%d" % sys.version_info[:3],
            "protocol": protocol.PROTOCOL,
        }
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock = sock
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Loopback only, and a port the OS picks, so sessions never collide.
        sock.bind(("127.0.0.1", 0))
        sock.listen(64)
        sock.settimeout(0.5)
        self._port = sock.getsockname()[1]
        self.running = True
        hou.hipFile.addEventCallback(self._hip_callback)
        hou.ui.addEventLoopCallback(self._tick_callback)
        self.install_guard()
        threading.Thread(target=self._accept_loop, name="houdini-bridge", daemon=True).start()
        # Last, because from here on senders come to this bridge.
        protocol.write_session(dict(self._static, port=self._port, token=self._token,
                                    started=time.time()))
        self._owns_file = True
        atexit.register(self._at_exit)
        protocol.prune_old_files()
        self._log("started on port %d (Houdini %s, Python %s, pid %d)%s" % (
            self._port, self._static["houdini"], self._static["python"], self._static["pid"],
            ", paused" if self.paused else ""))
        self._status("Claude bridge on (session %s)%s" % (
            self.id, ", still PAUSED" if self.paused else ""))

    def stop(self):
        """Stop accepting code and withdraw waiting jobs. A running job still
        finishes and its caller still gets the reply. The session file stays,
        marked stopped, so senders can tell this from a closed Houdini."""
        if not self.running:
            return
        self._shut_down()
        if self._owns_file:
            try:
                protocol.write_session(dict(self._static, state="stopped", hip=self._hip))
            except OSError:
                protocol.remove_file(protocol.session_path(self.id))
        self._log("stopped")

    def release(self):
        """Hand the session over to the bridge that replaces this one."""
        self._owns_file = False
        atexit.unregister(self._at_exit)
        if self.running:
            self._shut_down("not_started")
            self._log("replaced by a restarted bridge")

    def _shut_down(self, why="stopped"):
        with self._lock:
            self.running = False
            self._withdraw_all(why)
        self._stopping.set()
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        with contextlib.suppress(Exception):
            hou.ui.removeEventLoopCallback(self._tick_callback)
        with contextlib.suppress(Exception):
            hou.hipFile.removeEventCallback(self._hip_callback)
        self._remove_guard()

    def _at_exit(self):
        """Houdini is quitting. Makes no hou calls: it is half gone by now."""
        with self._lock:
            was_running, self.running = self.running, False
            self._withdraw_all("stopped")
        self._stopping.set()
        if self._owns_file:
            protocol.remove_file(protocol.session_path(self.id))
        if was_running:
            self._log("Houdini closed")

    def set_paused(self, paused):
        with self._lock:
            self.paused = bool(paused)
            if self.paused:
                self._withdraw_all("paused")
        self._log("paused" if self.paused else "resumed")

    def _withdraw_all(self, why):
        """With the lock held: withdraw every job that has not started."""
        waiting = list(self._queue)
        if self._current is not None:
            waiting.append(self._current)
        for job in waiting:
            if job.kind != "ping" or why != "paused":
                self._withdraw(job, why)

    def _withdraw(self, job, why):
        """With the lock held: make sure `job` never runs, if it hasn't yet."""
        if job.state != "queued":
            return False
        job.state, job.why = "withdrawn", why
        with contextlib.suppress(ValueError):
            self._queue.remove(job)
        job.settled.set()
        return True

    def describe(self):
        return "Bridge session %(id)s on 127.0.0.1 port %(port)s, %(state)s, scene %(scene)s" % (
            dict(self._info(), port=self._port))

    # --- main-thread helpers -----------------------------------------------

    def _status(self, message):
        with contextlib.suppress(Exception):
            hou.ui.setStatusMessage(message)

    def _on_hip_event(self, event_type):
        try:
            kinds = hou.hipFileEventType
            if event_type in (kinds.AfterLoad, kinds.AfterClear):
                self.scene = secrets.token_hex(3)
            if event_type in (kinds.AfterLoad, kinds.AfterClear, kinds.AfterSave):
                self._hip = hou.hipFile.path()
        except Exception:
            self._log("hip event callback failed:\n" + traceback.format_exc())

    def install_guard(self):
        """Calling hdefereval.executeInMainThreadWithResult from the main
        thread waits on itself forever and freezes Houdini. Code sent through
        the bridge already runs on the main thread, so run such calls directly."""
        original = hdefereval.executeInMainThreadWithResult
        if getattr(original, "_houdini_bridge_original", None) is not None:
            original = original._houdini_bridge_original
        main_thread = self._main_thread

        def guarded(code, *args, **kwargs):
            if threading.get_ident() != main_thread:
                return original(code, *args, **kwargs)
            if callable(code):
                return code(*args, **kwargs)
            return eval(code, __import__("__main__").__dict__)

        guarded._houdini_bridge_original = original
        self._guard = guarded
        hdefereval.executeInMainThreadWithResult = guarded
        hdefereval.execute_in_main_thread_with_result = guarded

    def _remove_guard(self):
        guard, self._guard = self._guard, None
        if guard is not None and hdefereval.executeInMainThreadWithResult is guard:
            hdefereval.executeInMainThreadWithResult = guard._houdini_bridge_original
            hdefereval.execute_in_main_thread_with_result = guard._houdini_bridge_original

    # --- running jobs (main thread) ----------------------------------------

    def _tick(self):
        """Houdini calls this about every 50 ms while it is idle."""
        self._last_tick = time.time()
        if not self._queue:
            return
        try:
            with self._lock:
                # _current is set if a running job is showing a dialog and
                # Houdini is idling inside it. Jobs must not nest.
                if self._current is not None or not self._queue:
                    return
                job = self._current = self._queue.popleft()
            try:
                self._run_job(job)
            finally:
                self._current = None
        except BaseException:
            self._log("job failed inside the bridge:\n" + traceback.format_exc())

    def _run_job(self, job):
        owner = dict(self._static, job=job.id, kind=job.kind, label=job.label)
        with contextlib.suppress(Exception):
            self._hip = hou.hipFile.path()
        try:
            # On disk before the code runs. From then on the sender, or anyone
            # with the job id, can find out what became of it.
            protocol.write_record(job.id, "start", dict(
                owner, scene=self.scene, hip=self._hip, time=time.time()))
            problem = None
        except OSError as error:
            problem = "The bridge could not write its job record, so nothing ran: %s\n" % error

        with self._lock:
            if time.time() > job.start_by:
                self._withdraw(job, "not_started")
            started = job.state == "queued"
            if started:
                job.state = "running"
        began = time.time()
        if not started:
            result = {"status": job.why}
        elif problem:
            result = {"status": "error", "output": problem}
        else:
            self._log_code(job)
            try:
                result = self._execute(job)
            except BaseException:
                result = {"status": "error", "output": traceback.format_exc()}
        result["seconds"] = round(time.time() - began, 3)
        with self._lock:
            self._current = None
            result = dict(owner, **dict(self._info_locked(), **result))
        try:
            protocol.write_record(job.id, "done", result)
        except OSError:
            self._log("could not write the result of job %s" % job.id)
        self._log("job %s: %s in %.3fs" % (job.id, result["status"], result["seconds"]))
        with self._lock:
            job.result = result
            if job.state == "running":
                job.state = "done"
        job.settled.set()

    def _execute(self, job):
        if job.kind == "ping":
            self._status("Claude bridge: this is session %s" % self.id)
            return {"status": "ok", "output": ""}
        if job.kind == "run" and job.scene != self.scene:
            return {"status": "scene_changed"}
        extra = {}
        if job.backup:
            try:
                extra["backup"] = save_backup()
            except Exception as error:
                return {"status": "error",
                        "output": "Backup failed, so nothing ran: %s\n" % (error,)}
        if job.kind == "undo":
            return dict(extra, **self._undo(job.target))
        return dict(extra, **self._run_code(job))

    def _run_code(self, job):
        undo_label = "Claude: %s [%s]" % (job.label, job.id)
        out = io.StringIO()
        status = "ok"
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = compile(job.code, "<hou_send>", "exec")
                with hou.undos.group(undo_label):
                    # Cancelling ends inside the group, so that it can't
                    # interrupt Houdini while the group is being closed.
                    try:
                        job.cancellable = True
                        exec(code, self.namespace)
                    finally:
                        self._end_cancellable(job)
        except BaseException:
            # BaseException too: KeyboardInterrupt or SystemExit from sent
            # code must not escape into Houdini's event loop.
            kind, value, tb = sys.exc_info()
            # A script that ends with sys.exit() or sys.exit(0) succeeded.
            if kind is not SystemExit or value.code not in (None, 0):
                status = "error"
                out.write("".join(traceback.format_exception(kind, value, tb.tb_next)))
        with contextlib.suppress(Exception):
            self._hip = hou.hipFile.path()
        try:
            labels = hou.undos.undoLabels()
            can_undo = bool(labels) and labels[0] == undo_label
        except Exception:
            can_undo = False
        return dict(self._cap_output(job, out.getvalue()), status=status, can_undo=can_undo)

    def _undo(self, target):
        """Undo one job, only if its entry is the next one Houdini would undo."""
        labels = hou.undos.undoLabels()
        newest = labels[0] if labels else None
        if not (protocol.valid_job_id(target) and newest
                and newest.startswith("Claude: ") and newest.endswith("[%s]" % target)):
            return {"status": "error", "output": (
                "Not undone: job %s is not the next thing Houdini would undo.\n"
                "Either it changed nothing, it was undone already, or something was done after it.\n"
                "Next undo entry: %s\n" % (target, newest or "none"))}
        hou.undos.performUndo()
        return {"status": "ok", "output": "Undid %r\n" % newest}

    def _cap_output(self, job, text):
        if len(text) <= job.max_output:
            return {"output": text}
        path = None
        try:
            folder = os.path.join(protocol.home(), "output")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, "%s-%s.txt" % (self.id, job.id))
            with open(path, "w", encoding="utf-8", errors="replace") as f:
                f.write(text)
        except OSError:
            path = None
        half = job.max_output // 2
        cut = len(text) - 2 * half
        shown = "%s\n... [%d characters cut] ...\n%s" % (text[:half], cut, text[-half:])
        return {"output": shown, "truncated": len(text), "full_output": path}

    # --- cancelling --------------------------------------------------------

    def _interrupt(self, exception):
        """Have Python raise `exception` on the main thread at its next
        bytecode. None withdraws one that was not raised yet."""
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(self._main_thread),
            None if exception is None else ctypes.py_object(exception))

    def _end_cancellable(self, job):
        """After this returns, no cancel can reach the main thread any more,
        so none can go off inside Houdini's own Python code."""
        while True:
            try:
                with self._lock:
                    job.cancellable = False
                    self._interrupt(None)
                return
            except KeyboardInterrupt:
                continue  # it arrived just now, which is as good as withdrawn

    def _op_cancel(self, request):
        """Runs on a network thread, because the main thread is the stuck one."""
        job_id = request.get("job")
        with self._lock:
            for job in list(self._queue) + [self._current]:
                if job is None or job.id != job_id:
                    continue
                if self._withdraw(job, "not_started"):
                    status = "withdrawn"
                elif job.cancellable:
                    self._interrupt(KeyboardInterrupt)
                    status = "cancelling"
                else:
                    status = "not_running"
                break
            else:
                status = "not_running"
        self._log("cancel job %s: %s" % (job_id, status))
        return dict(self._info(), status=status, job=job_id)

    def _op_esc(self, request):
        """Runs on a network thread. Works with or without a job: the cook
        may be one the user started."""
        try:
            windows = press_escape()
        except Exception:
            self._log("esc failed:\n" + traceback.format_exc())
            windows = 0
        self._log("esc: posted to %d windows" % windows)
        return dict(self._info(), status="esc", windows=windows)

    # --- network threads ---------------------------------------------------

    def _accept_loop(self):
        while not self._stopping.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self._stopping.is_set():
                    self._log("accept failed:\n" + traceback.format_exc())
                    time.sleep(0.5)
                continue
            if not self._slots.acquire(blocking=False):
                conn.close()
                continue
            # One thread per connection, so a slow or silent client can't
            # hold up anyone else.
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            conn.settimeout(5)
            protocol.server_handshake(conn, self._token, self._info())
            try:
                request = protocol.recv_msg(conn)
            except ConnectionError:
                return  # a discovery probe: handshake only
            conn.settimeout(30)
            protocol.send_msg(conn, self._dispatch(conn, request))
        except BaseException as error:
            self._log("connection dropped: %r" % (error,))
        finally:
            with contextlib.suppress(OSError):
                conn.close()
            self._slots.release()

    def _dispatch(self, conn, request):
        op = request.get("op")
        if op == "cancel":
            return self._op_cancel(request)
        if op == "esc":
            return self._op_esc(request)
        if op not in ("run", "undo", "ping"):
            return dict(self._info(), status="bad_request", output="unknown op %r" % (op,))
        try:
            job = Job(request)
        except (KeyError, TypeError, ValueError) as error:
            return dict(self._info(), status="bad_request", output=repr(error))
        return self._submit(conn, job)

    def _submit(self, conn, job):
        with self._lock:
            # Checked and queued in one step, so that after pause() or stop()
            # returns, nothing that was not already running can run.
            if not self.running:
                return dict(self._info_locked(), status="stopped", job=job.id)
            if self.paused and job.kind != "ping":
                return dict(self._info_locked(), status="paused", job=job.id)
            self._queue.append(job)
        started = None
        while not job.settled.wait(0.05):
            now = time.time()
            if job.state == "queued":
                if now > job.start_by or _peer_closed(conn):
                    with self._lock:
                        self._withdraw(job, "not_started")
            elif started is None:
                started = now
            elif now >= started + job.run_timeout:
                return dict(self._info(), status="running", job=job.id)
        if job.state == "withdrawn":
            self._log("job %s withdrawn before it started: %s" % (job.id, job.why))
            return dict(self._info(), status=job.why, job=job.id)
        return job.result

    # --- shared ------------------------------------------------------------

    def _info(self):
        with self._lock:
            return self._info_locked()

    def _info_locked(self):
        if self.paused:
            state = "paused"
        elif self._current is not None or time.time() - self._last_tick > 1.5:
            state = "busy"      # with a job of ours, or with something else
        else:
            state = "idle"
        info = dict(self._static, hip=self._hip, scene=self.scene, state=state)
        if self._current is not None:
            info["current_job"] = self._current.id
        return info

    def _log(self, text):
        protocol.append_log(self.id + ".log", text)

    def _log_code(self, job):
        """Before the code runs: if it takes Houdini down, this is the trace."""
        what = "undo of job %s" % job.target if job.kind == "undo" else "%s %r" % (
            job.kind, job.label)
        code = "".join("\n    | " + line for line in job.code.splitlines())
        self._log("job %s starting in %s, scene %s: %s%s" % (
            job.id, self._hip, self.scene, what, code))
