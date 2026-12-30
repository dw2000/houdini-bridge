"""End-to-end tests of the bridge against fake Houdini sessions.

    python tests/run_tests.py              everything
    python tests/run_tests.py undo pause   only cases with these words in the name

Needs no Houdini and no licence. The sender runs under this Python. The fake
sessions run under this Python and, when supported Houdini installs are found,
under each version's bundled python.exe with that install's real hdefereval.py.

Every case has its own sessions and its own temp folder for session files,
logs and results, so cases run side by side and never touch the real ones.
"""
import concurrent.futures
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SEND = os.path.join(ROOT, "hou_send.py")
FAKE = os.path.join(HERE, "fake_session.py")
PACKAGE_DIR = os.path.join(ROOT, "houdini", "scripts", "python")
BRIDGE_CASES, LOCAL_CASES = [], []
sys.path.insert(0, PACKAGE_DIR)
sys.dont_write_bytecode = True
from houdini_bridge import protocol  # noqa: E402


def case(function):
    BRIDGE_CASES.append(function)
    return function


def local_case(function):
    """Needs no fake session, so it runs once, under this Python only."""
    LOCAL_CASES.append(function)
    return function


class Session(object):
    def __init__(self, t, env):
        self.t = t
        self.control = tempfile.mkdtemp(dir=t.home)
        self.console = open(os.path.join(self.control, "console.txt"), "w+", encoding="utf-8")
        self.proc = subprocess.Popen([t.python, "-B", FAKE, self.control], env=env,
                                     stdout=subprocess.PIPE, stderr=self.console, text=True)
        line = self.proc.stdout.readline()
        assert line.startswith("READY"), line + self.console_text()
        self.id = line.split()[1]
        self.last_scene = None

    def console_text(self):
        self.console.flush()
        with open(self.console.name, encoding="utf-8") as f:
            return f.read()

    def flag(self, name, text=""):
        path = os.path.join(self.control, name)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)

    def unflag(self, name):
        os.remove(os.path.join(self.control, name))

    def artist(self, code, wait=True):
        """The artist does something in Houdini."""
        self.flag("artist.py", code)
        while wait and os.path.exists(os.path.join(self.control, "artist.py")):
            assert self.proc.poll() is None, "session died: " + self.console_text()
            time.sleep(0.02)

    def click(self, tool, wait=True):
        self.artist("houdini_bridge.%s()" % tool, wait)

    @property
    def file(self):
        return os.path.join(self.t.home, "sessions", self.id + ".json")

    def info(self):
        with open(self.file, encoding="utf-8") as f:
            return json.load(f)

    def scene(self):
        for line in self.t.send(None, "--list")[1].splitlines():
            if line.startswith(self.id):
                self.last_scene = line.split()[1]
                return self.last_scene
        raise AssertionError("session %s is not listed" % self.id)

    def run(self, code, *args, scene=None):
        """Without `scene`, whatever scene is open. Asks again if it changed."""
        known = scene or self.last_scene or self.scene()
        result = self.t.send(code, "-s", self.id, "--scene", known, *args)
        if result[0] == 7 and not scene:
            result = self.t.send(code, "-s", self.id, "--scene", self.scene(), *args)
        return result

    def value(self, expression):
        rc, out, errtext = self.run("print(%s)" % expression)
        assert rc == 0, (rc, out, errtext)
        return out.strip()


class T(object):
    """One case: its temp home, its sessions and its checks."""

    def __init__(self, name, python, hdefereval):
        self.name, self.python = name, python
        self.home = tempfile.mkdtemp(prefix="bridge-test-")
        self.env = dict(os.environ, HOUDINI_BRIDGE_HOME=self.home)
        for key in ("FAKE_HDEFEREVAL", "HOUDINI_BRIDGE_DISABLE"):
            self.env.pop(key, None)
        if hdefereval:
            self.env["FAKE_HDEFEREVAL"] = hdefereval
        self.sessions, self.count, self.failures = [], 0, []
        self.quiet_console = True

    def session(self, **env):
        session = Session(self, dict(self.env, **env))
        self.sessions.append(session)
        return session

    def popen(self, code, *args):
        proc = subprocess.Popen([sys.executable, "-B", SEND, *args], env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        proc.stdin.write((code or "").encode("utf-8"))
        proc.stdin.close()
        proc.stdin = None
        return proc

    def waiting(self, code, *args):
        """popen(), once Houdini has the job in its queue."""
        proc = self.popen(code, *args)
        assert b"Sending job" in proc.stderr.readline()
        time.sleep(0.5)
        return proc

    @staticmethod
    def finish(proc, timeout=60):
        out, errtext = proc.communicate(timeout=timeout)
        return (proc.returncode, out.decode("utf-8").replace("\r\n", "\n"),
                errtext.decode("utf-8").replace("\r\n", "\n"))

    def send(self, code, *args):
        return self.finish(self.popen(code, *args))

    def check(self, what, ok, detail=""):
        self.count += 1
        if not ok:
            self.failures.append("%s: %s\n        %s" % (
                self.name, what, str(detail).replace("\\n", "\n        ")[:1500]))

    def close(self):
        for session in self.sessions:
            session.flag("quit")
        for session in self.sessions:
            try:
                session.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                session.proc.kill()
                session.proc.wait()
            if self.quiet_console:
                self.check("nothing was printed to Houdini's console",
                           not session.console_text().strip(), session.console_text())
            session.proc.stdout.close()
            session.console.close()
        shutil.rmtree(self.home, ignore_errors=True)


def job_of(errtext):
    return re.search(r"Sending job (\w{8})", errtext).group(1)


def wait_for(condition, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


# --- running code -----------------------------------------------------------

@case
def basics(t):
    t.check("no session: exit 3", t.send("print(1)", "-s", "abc", "--scene", "x")[0] == 3)
    a = t.session()
    rc, out, errtext = a.run("print(6*7)")
    t.check("print returns output", rc == 0 and out == "42\n", (rc, out, errtext))
    t.check("stderr names job and session", job_of(errtext) and "session %s" % a.id in errtext)
    a.run("x = 5")
    t.check("variables persist", a.value("x") == "5")
    rc, out, _ = a.run("raise ValueError('boom')")
    t.check("error: exit 1 with traceback", rc == 1 and "ValueError: boom" in out, (rc, out))
    t.check("traceback hides bridge internals", "server.py" not in out, out)
    rc, out, _ = a.run("def (")
    t.check("syntax error: exit 1", rc == 1 and "SyntaxError" in out, (rc, out))
    for name in ("KeyboardInterrupt", "SystemExit(3)", "SystemExit('no')"):
        rc, out, _ = a.run("raise " + name)
        t.check(name + ": exit 1, bridge survives", rc == 1 and name.split("(")[0] in out, (rc, out))
    for name in ("sys.exit()", "sys.exit(0)"):
        rc, out, _ = a.run("import sys; print('done'); " + name)
        t.check(name + " is a normal end: exit 0", rc == 0 and out == "done\n", (rc, out))
    rc, out, _ = a.run("print('\\u2713 caf\\u00e9 \\u4e2d'); print('é' == '\\u00e9')")
    t.check("UTF-8 both ways", rc == 0 and out == "✓ café 中\nTrue\n", (rc, out))
    rc, out, _ = a.run("import hdefereval\n"
                       "print(hdefereval.executeInMainThreadWithResult(lambda: 41 + 1))",
                       "--run-timeout", "5")
    t.check("nested main-thread call doesn't freeze", rc == 0 and out == "42\n", (rc, out))


@case
def scripts_and_arguments(t):
    a = t.session()
    scene = a.scene()
    where = ("-s", a.id, "--scene", scene)
    script = os.path.join(t.home, "script.py")
    with open(script, "w", encoding="utf-8-sig") as f:
        f.write("if __name__ == '__main__':\n    print('main ran')\n")
    rc, out, _ = t.send(None, script, *where)
    t.check("BOM file and __main__ block run", rc == 0 and out == "main ran\n", (rc, out))
    t.check("missing script: exit 2", t.send(None, script + "x", *where)[0] == 2)
    t.check("empty code: exit 2", t.send("  \n", *where)[0] == 2)
    for bad in ("inf", "nan", "1e10", "-1"):
        rc = t.send("hou.edit('bad')", *where, "--run-timeout", bad)[0]
        t.check("--run-timeout %s: exit 2" % bad, rc == 2, rc)
    t.check("--max-output 0: exit 2", t.send("print(1)", *where, "--max-output", "0")[0] == 2)
    t.check("two actions: exit 2", t.send(None, "--ping", "--list")[0] == 2)
    t.check("no refused call ran", a.value("hou.nodes") == "[]")


@case
def output_budget(t):
    a = t.session()
    rc, out, errtext = a.run("print('x' * 100000)", "--max-output", "1000")
    match = re.search(r"Full text: (.+)", errtext)
    full = match and match.group(1).strip()
    t.check("long output is capped", rc == 0 and len(out) < 1200 and "characters cut" in out)
    t.check("full output is on disk",
            bool(full) and os.path.exists(full) and os.path.getsize(full) >= 100000, full)


# --- the right session ------------------------------------------------------

@case
def target_is_required(t):
    a = t.session()
    scene = a.scene()
    for args in ((), ("--session", ""), ("--scene", scene), ("--session", a.id)):
        rc, _, errtext = t.send("hou.edit('guessed')", *args)
        t.check("missing target %r: exit 4 and the list" % (args,),
                rc == 4 and a.id in errtext, (rc, errtext))
    t.check("--undo without a session: exit 4", t.send(None, "--undo", "0" * 8)[0] == 4)
    t.check("an id prefix is not enough",
            t.send("hou.edit('guessed')", "-s", a.id[:3], "--scene", scene)[0] == 4)
    t.check("nothing was guessed", a.value("hou.nodes") == "[]")


@case
def other_session_never_steps_in(t):
    a, b = t.session(FAKE_HIP="C:/fake/A.hip"), t.session(FAKE_HIP="C:/fake/B.hip")
    scene = a.scene()
    a.run("only_in_a = 1")
    rc, out, _ = b.run("print(only_in_a)")
    t.check("code lands only in the chosen session", rc == 1 and "NameError" in out, (rc, out))
    a.click("toggle_running")
    rc, _, errtext = t.send("hou.edit('stray')", "-s", a.id, "--scene", scene)
    t.check("A stopped: exit 11, says Houdini is open",
            rc == 11 and "Houdini is open" in errtext, (rc, errtext))
    t.check("A stopped: --list says so", "stopped" in t.send(None, "--list")[1])
    a.flag("quit")
    a.proc.wait(timeout=5)
    rc, _, errtext = t.send("hou.edit('stray')", "-s", a.id, "--scene", scene)
    t.check("A closed: exit 4", rc == 4 and "closed" in errtext, (rc, errtext))
    t.check("A closed: its session file is gone", not os.path.exists(a.file))
    t.check("nothing ran in B", b.value("hou.nodes") == "[]")


@case
def houdini_not_answering(t):
    a, b = t.session(), t.session()
    scene = a.scene()
    a.flag("gil", "7")
    time.sleep(0.5)
    rc, _, errtext = t.send("hou.edit('stray')", "-s", a.id, "--scene", scene)
    t.check("GIL held: exit 10, not 'no Houdini'", rc == 10 and "open" in errtext, (rc, errtext))
    t.check("nothing ran in B", b.value("hou.nodes") == "[]")
    t.check("A recovers and did not run it", wait_for(
        lambda: t.send("print(hou.nodes)", "-s", a.id, "--scene", scene)[1] == "[]\n", 15))


@case
def reused_pid(t):
    a = t.session()
    ghost = dict(a.info(), id="0000aa", process_created=12345)
    path = os.path.join(t.home, "sessions", "0000aa.json")
    with open(path, "w") as f:
        json.dump(ghost, f)
    out = t.send(None, "--list")[1]
    t.check("a session file whose PID was reused is dropped",
            "0000aa" not in out and a.id in out and not os.path.exists(path), out)


@case
def failed_start_is_visible(t):
    a = t.session(FAKE_BREAK_START="1")
    rc, out, _ = t.send(None, "--list")
    t.check("--list shows the failed session and why", "failed" in out and "TypeError" in out, out)
    session_id = out.splitlines()[1].split()[0]
    rc, _, errtext = t.send("print(1)", "-s", session_id, "--scene", "x")
    t.check("exit 11, not 'start Houdini'", rc == 11 and "failed to start" in errtext,
            (rc, errtext))
    a.artist("del hou.hipFile.addEventCallback")
    a.click("toggle_running")
    out = t.send(None, "--list")[1]
    t.check("Stop / Start recovers it, with no stale entry",
            len(out.splitlines()) == 2 and session_id in out and "idle" in out, out)


@case
def outdated_bridge(t):
    package_dir = os.path.join(t.home, "package")
    shutil.copytree(PACKAGE_DIR, package_dir, ignore=shutil.ignore_patterns("__pycache__"))
    path = os.path.join(package_dir, "houdini_bridge", "protocol.py")
    with open(path, encoding="utf-8") as f:
        source = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(re.sub(r"(?m)^PROTOCOL = \d+", "PROTOCOL = 1", source))
    a = t.session(FAKE_PACKAGE_DIR=package_dir)
    rc, _, errtext = t.send("print(1)", "-s", a.id, "--scene", "x")
    t.check("a Houdini still running an older bridge: exit 11, says so",
            rc == 11 and "different version" in errtext, (rc, errtext))


@case
def ping(t):
    a = t.session()
    t.check("ping: exit 0", t.send(None, "--ping", "-s", a.id)[0] == 0)
    t.check("ping reached the status bar", "this is session" in a.value("hou.ui.statuses[-1]"))
    a.flag("busy")
    t.check("ping while busy: exit 5",
            t.send(None, "--ping", "-s", a.id, "--start-timeout", "0.5")[0] == 5)
    a.unflag("busy")


# --- the right scene --------------------------------------------------------

@case
def scene_guard(t):
    a = t.session()
    first = a.scene()
    a.artist("hou.open_scene('C:/fake/client.hip')")
    rc, _, errtext = a.run("hou.edit('stray')", scene=first)
    t.check("scene opened between --list and the first call: exit 7",
            rc == 7 and "client.hip" in errtext, (rc, errtext))
    second = a.scene()
    t.check("the scene has a new name", second != first)
    t.check("the first caller goes on in the new scene", a.run("pass", scene=second)[0] == 0)
    t.check("a second caller is still refused",
            a.run("hou.edit('stray')", scene=first)[0] == 7)
    a.artist("hou.new_scene()")
    t.check("File > New renames it too", a.run("hou.edit('stray')", scene=second)[0] == 7)
    second = a.scene()
    a.click("toggle_running")
    a.artist("hou.open_scene('C:/fake/other.hip')")
    a.click("toggle_running")
    t.check("scene opened while the bridge was stopped: exit 7",
            a.run("hou.edit('stray')", scene=second)[0] == 7)
    t.check("no refused call ran", a.value("hou.nodes") == "[]")
    before = a.scene()
    rc, _, errtext = a.run("hou.open_scene('C:/fake/by_job.hip')")
    after = a.scene()
    t.check("a job that opens a scene reports its new name",
            rc == 0 and after != before and "scene %s" % after in errtext, errtext)


# --- jobs that wait ---------------------------------------------------------

@case
def busy(t):
    a = t.session()
    scene = a.scene()
    where = ("-s", a.id, "--scene", scene)
    t.check("--list says idle", " idle " in t.send(None, "--list")[1])
    a.flag("busy")
    began = time.time()
    rc, _, errtext = t.send("hou.edit('late')", *where, "--start-timeout", "1")
    t.check("busy: exit 5, promptly", rc == 5 and time.time() - began < 6, (rc, errtext))
    time.sleep(0.7)
    out = t.send(None, "--list")[1]
    t.check("--list says busy, though no job is running", " busy " in out, out)
    killed = t.popen("hou.edit('late')", *where, "--start-timeout", "60")
    time.sleep(1.5)
    killed.kill()
    t.finish(killed)
    waiting = t.popen("hou.edit('late')", *where, "--start-timeout", "60")
    line = waiting.stderr.readline().decode()
    time.sleep(0.5)
    rc, _, errtext = t.send(None, "--cancel", job_of(line))
    t.check("--cancel withdraws a waiting job", rc == 0 and "never run" in errtext, errtext)
    t.check("its sender gets exit 5", t.finish(waiting)[0] == 5)
    time.sleep(0.5)
    a.unflag("busy")
    time.sleep(0.5)
    t.check("withdrawn, killed and cancelled jobs never ran", a.value("hou.nodes") == "[]")


@case
def lock_held_by_houdini(t):
    a = t.session()
    scene = a.scene()
    where = ("-s", a.id, "--scene", scene, "--start-timeout", "1", "--run-timeout", "1")
    a.flag("homlock")
    time.sleep(0.3)
    began = time.time()
    rc, _, errtext = t.send("hou.edit('late')", *where)
    t.check("HOM lock held: exit 5 on time", rc == 5 and time.time() - began < 5,
            (rc, time.time() - began, errtext))
    t.check("--list still answers", a.id in t.send(None, "--list")[1])
    a.unflag("homlock")
    time.sleep(0.5)
    t.check("it never ran", a.value("hou.nodes") == "[]")


@case
def pause_button(t):
    a = t.session()
    scene = a.scene()
    a.flag("busy")
    waiting = t.waiting("hou.edit('late')", "-s", a.id, "--scene", scene, "--start-timeout", "30")
    a.click("toggle_pause", wait=False)
    a.unflag("busy")
    t.check("a job that was waiting when Pause was clicked: exit 9", t.finish(waiting)[0] == 9)
    t.check("a new job: exit 9", a.run("hou.edit('late')")[0] == 9)
    t.check("undo is paused too", t.send(None, "-s", a.id, "--undo", "0" * 8)[0] == 9)
    t.check("--ping still works", t.send(None, "-s", a.id, "--ping")[0] == 0)
    a.click("toggle_running")
    a.click("toggle_running")
    t.check("Stop / Start does not lift the pause", a.run("hou.edit('late')")[0] == 9)
    a.click("toggle_pause")
    t.check("resumed, and nothing had run", a.value("hou.nodes") == "[]")
    statuses = a.value("hou.ui.statuses")
    t.check("the status bar showed both", "PAUSED" in statuses and "resumed" in statuses, statuses)


@case
def stop_button(t):
    a = t.session()
    scene = a.scene()
    a.run("kept = 'yes'")
    a.flag("busy")
    waiting = t.waiting("hou.edit('late')", "-s", a.id, "--scene", scene, "--start-timeout", "30")
    a.click("toggle_running", wait=False)
    a.unflag("busy")
    t.check("a job that was waiting when Stop was clicked: exit 11",
            t.finish(waiting)[0] == 11)
    a.artist("open(r'%s', 'w').write(str(hou.callbacks()))" % os.path.join(t.home, "cb"))
    with open(os.path.join(t.home, "cb")) as f:
        callbacks = f.read()
    t.check("Stop leaves no callbacks in Houdini", callbacks == "(0, 0)", callbacks)
    a.click("toggle_running")
    t.check("start: same id, variables kept", a.value("kept") == "yes")
    t.check("the waiting job never ran", a.value("hou.nodes") == "[]")
    with open(os.path.join(t.home, "logs", a.id + ".log"), encoding="utf-8") as f:
        t.check("button clicks are logged", "shelf button: Stop / Start" in f.read())


@case
def dialogs_do_not_nest_jobs(t):
    a = t.session()
    scene = a.scene()
    where = ("-s", a.id, "--scene", scene)
    first = t.popen("hou.edit('A start'); hou.ui.displayMessage('hi'); hou.edit('A end')", *where)
    time.sleep(0.7)
    second = t.popen("hou.edit('B')", *where)
    t.check("both ran", t.finish(first)[0] == 0 and t.finish(second)[0] == 0)
    order = a.value("hou.nodes")
    t.check("one after the other", order == "['A start', 'A end', 'B']", order)


# --- results ----------------------------------------------------------------

@case
def results_stay_collectable(t):
    a = t.session()
    rc, _, errtext = a.run("import time; time.sleep(2); print('slow done')", "--run-timeout", "0.3")
    job = job_of(errtext)
    t.check("long job: exit 6", rc == 6 and "--result " + job in errtext, (rc, errtext))
    t.check("not finished yet: exit 6", t.send(None, "--result", job)[0] == 6)
    rc, out, _ = t.send(None, "--result", job, "--wait", "10")
    t.check("collected", rc == 0 and out == "slow done\n", (rc, out))

    killed = t.popen("import time; time.sleep(1); print('nobody listened')",
                     "-s", a.id, "--scene", a.scene(), "--label", "orphan")
    job2 = job_of(killed.stderr.readline().decode())
    time.sleep(0.5)
    killed.kill()
    t.finish(killed)
    rc, out, _ = t.send(None, "--result", job2, "--wait", "10")
    t.check("sender killed mid-run: result is still there",
            rc == 0 and out == "nobody listened\n", (rc, out))
    out = t.send(None, "--jobs")[1]
    t.check("--jobs lists both", job in out and job2 in out and "orphan" in out, out)

    a.click("toggle_running")
    t.check("after Stop", t.send(None, "--result", job)[1] == "slow done\n")
    a.click("toggle_running")
    t.check("after Start", t.send(None, "--result", job)[1] == "slow done\n")
    a.flag("quit")
    a.proc.wait(timeout=5)
    t.check("after Houdini closed", t.send(None, "--result", job)[1] == "slow done\n")
    t.check("unknown job: exit 2", t.send(None, "--result", "f" * 8)[0] == 2)


@case
def job_holding_the_gil(t):
    a = t.session()
    code = "import ctypes; ctypes.PyDLL('kernel32').Sleep(9000); print('woke')"
    rc, _, errtext = a.run(code, "--start-timeout", "1", "--run-timeout", "0.2")
    t.check("exit 6, not 'crashed'", rc == 6, (rc, errtext))
    rc, out, _ = t.send(None, "--result", job_of(errtext), "--wait", "15")
    t.check("result collected", rc == 0 and out == "woke\n", (rc, out))


@case
def cancel_out_of_reach(t):
    a = t.session()
    scene = a.scene()
    code = "import ctypes; hou.edit('x'); ctypes.PyDLL('kernel32').Sleep(9000)"
    running = t.popen(code, "-s", a.id, "--scene", scene)
    job = job_of(running.stderr.readline().decode())
    t.check("(it started)", wait_for(lambda: glob.glob(
        os.path.join(t.home, "results", job + ".start.json"))))
    time.sleep(0.3)
    known, unknown = t.popen(None, "--cancel", job), t.popen(None, "--cancel", "0" * 8)
    rc, _, errtext = t.finish(known)
    t.check("cancelling a job that can't be reached: exit 6, says it is running",
            rc == 6 and "is running" in errtext and "othing ran" not in errtext, (rc, errtext))
    rc, _, errtext = t.finish(unknown)
    t.check("a job no session knows, while one does not answer: exit 10, says which",
            rc == 10 and a.id in errtext and "Nothing was cancelled" in errtext, (rc, errtext))
    t.check("the job ends as usual", t.finish(running)[0] == 0 and a.value("hou.nodes") == "['x']")
    a.run("import time\nfrom houdini_bridge import server\nkept = server.save_backup\n"
          "def slow():\n    end = time.time() + 2\n    while time.time() < end: time.sleep(0.01)\n"
          "    return kept()\nserver.save_backup = slow")
    saving = t.popen("print('ran')", "-s", a.id, "--scene", scene, "--backup")
    job = job_of(saving.stderr.readline().decode())
    time.sleep(0.8)
    rc, _, errtext = t.send(None, "--cancel", job)
    t.check("cancelling while the backup is saved: exit 6", rc == 6, (rc, errtext))
    rc, out, _ = t.finish(saving)
    t.check("and the backup is not cut short", rc == 0 and out == "ran\n", (rc, out))


@case
def crash(t):
    a = t.session()
    rc, _, errtext = a.run("import os; os._exit(3)  # culprit")
    t.check("Houdini dies mid-job: exit 8, says it had started",
            rc == 8 and "had started" in errtext, (rc, errtext))
    t.check("--result agrees", t.send(None, "--result", job_of(errtext))[0] == 8)
    with open(os.path.join(t.home, "logs", a.id + ".log"), encoding="utf-8") as f:
        log = f.read()
    t.check("the log holds the code and the hip file",
            "# culprit" in log and "C:/fake/untitled.hip" in log, log)
    b = t.session()
    b.flag("busy")
    waiting = t.waiting("print(1)", "-s", b.id, "--scene", b.scene(), "--start-timeout", "30")
    b.proc.kill()
    rc, _, errtext = t.finish(waiting)
    t.check("Houdini dies before the job starts: exit 8, says it did not run",
            rc == 8 and "did NOT run" in errtext, (rc, errtext))


@case
def cancel_runaway(t):
    a = t.session()
    rc, _, errtext = a.run("hou.edit('partial')\nwhile True: pass", "--run-timeout", "0.3")
    job = job_of(errtext)
    t.check("runaway: exit 6, offers --cancel", rc == 6 and "--cancel " + job in errtext)
    rc, out, errtext = t.send(None, "--cancel", job)
    t.check("cancelled: exit 0 with the traceback",
            rc == 0 and "KeyboardInterrupt" in out, (rc, out, errtext))
    t.check("its partial edit can be undone", t.send(None, "-s", a.id, "--undo", job)[0] == 0)
    t.check("the session is usable again", a.value("hou.nodes") == "[]")
    t.check("cancelling a finished job: exit 2", t.send(None, "--cancel", job)[0] == 2)

    # Many cancels against code that swallows them. None may go off later.
    stubborn = ("import time\nend = time.time() + 1.5\n"
                "while time.time() < end:\n    try: time.sleep(0.001)\n"
                "    except BaseException: pass\nprint('finished')")
    running = t.popen(stubborn, "-s", a.id, "--scene", a.scene())
    job = job_of(running.stderr.readline().decode())
    time.sleep(0.5)
    senders = [t.popen(None, "--cancel", job) for _ in range(4)]
    rc, out, errtext = t.finish(running)
    for sender in senders:
        t.finish(sender)
    t.check("stubborn code ends", rc in (0, 1), (rc, out, errtext))
    t.check("the event loop was not hit", a.value("1 + 1") == "2" and a.proc.poll() is None)
    a.run("bridge = __import__('houdini_bridge')._state['bridge']; sent = []\n"
          "real = bridge._interrupt\n"
          "bridge._interrupt = lambda error: (sent.append(error), real(error))")
    t.check("every job ends by withdrawing a cancel that has not gone off yet",
            a.value("sent[-1:]") == "[None]", a.value("sent"))


@case
def esc(t):
    a = t.session()
    a.run("from houdini_bridge import server\npressed = []\n"
          "server.press_escape = lambda: (pressed.append(1), 2)[1]")
    rc, _, errtext = t.send(None, "--esc", "-s", a.id)
    t.check("--esc: exit 0, says it was sent", rc == 0 and "Esc sent" in errtext, (rc, errtext))
    t.check("the session pressed it once", a.value("len(pressed)") == "1")
    t.check("--esc needs a session: exit 4", t.send(None, "--esc")[0] == 4)
    t.check("--esc with a script: exit 2", t.send("print(1)", "--esc", "-s", a.id, "x.py")[0] == 2)
    a.flag("busy")
    rc, _, errtext = t.send(None, "--esc", "-s", a.id)
    a.unflag("busy")
    t.check("--esc while Houdini is busy: still sent",
            rc == 0 and a.value("len(pressed)") == "2", (rc, errtext))

    # A Python loop stops by itself: no Esc. A call outside Python does not,
    # so Esc follows after a second.
    scene = a.scene()
    running = t.popen("while True: pass", "-s", a.id, "--scene", scene)
    job = job_of(running.stderr.readline().decode())
    time.sleep(0.5)
    rc, _, errtext = t.send(None, "--cancel", job)
    t.finish(running)
    t.check("cancelling Python code sends no Esc",
            rc == 0 and "Esc" not in errtext and a.value("len(pressed)") == "2", (rc, errtext))
    stuck = "import ctypes; ctypes.WinDLL('kernel32').Sleep(3000)"
    running = t.popen(stuck, "-s", a.id, "--scene", scene)
    job = job_of(running.stderr.readline().decode())
    time.sleep(0.5)
    rc, _, errtext = t.send(None, "--cancel", job)
    t.finish(running)
    t.check("cancelling a job outside Python sends Esc once, and says so",
            rc == 0 and "after Esc was sent" in errtext and a.value("len(pressed)") == "3",
            (rc, errtext, a.value("len(pressed)")))
    a.run("server.press_escape = lambda: 0")
    rc, _, errtext = t.send(None, "--esc", "-s", a.id)
    t.check("no window: exit 1, says so", rc == 1 and "no window" in errtext, (rc, errtext))


# --- undo and backup --------------------------------------------------------

@case
def undo(t):
    a = t.session()
    undo_job = lambda job: t.send(None, "-s", a.id, "--undo", job)
    rc, _, good_err = a.run("hou.edit('good')", "--label", "make good")
    good = job_of(good_err)
    t.check("an edit reports its undo entry", "undo entry: yes" in good_err, good_err)
    label = a.value("hou.undos.undoLabels()[0]")
    t.check("the undo label names call and job", label == "Claude: make good [%s]" % good, label)
    rc, _, failed_err = a.run("syntax error here")
    t.check("a call that changed nothing says so", "undo entry: none" in failed_err, failed_err)
    rc, out, _ = undo_job(job_of(failed_err))
    t.check("undoing it is refused", rc == 1 and "Not undone" in out, (rc, out))
    t.check("the earlier edit is still there", a.value("hou.nodes") == "['good']")

    half = job_of(a.run("hou.edit('half'); raise RuntimeError('stop')")[2])
    rc = undo_job(good)[0]
    t.check("only the newest entry can be undone", rc == 1, rc)
    t.check("undo of a half-finished call", undo_job(half)[0] == 0)
    t.check("only that was undone", a.value("hou.nodes") == "['good']")

    later = job_of(a.run("hou.edit('later')")[2])
    a.artist("hou.undos.performUndo()")
    t.check("already undone by the artist: refused", undo_job(later)[0] == 1)
    a.artist("with hou.undos.group('Mine [%s]'): hou.edit('mine')" % ("d" * 8))
    t.check("an entry of the artist's that looks like a job's: refused", undo_job("d" * 8)[0] == 1)
    a.artist("hou.undos.performUndo()")
    a.artist("hou.edit('artist')")
    rc, out, _ = undo_job(good)
    t.check("artist worked since: refused", rc == 1 and "Artist: artist" in out, (rc, out))
    t.check("both are still there", a.value("hou.nodes") == "['good', 'artist']")


@case
def backup(t):
    a = t.session()
    find = lambda text: (re.search(r"Backup saved: (.+_bridge_[^']+\.hip)", text) or [None, ""])[1]
    rc, out, errtext = a.run("print('ran')", "--backup")
    path = find(errtext)
    t.check("--backup saves, then runs", rc == 0 and out == "ran\n" and os.path.isfile(path), errtext)
    t.check("never-saved scene: the bridge's own folder", os.path.normcase(
        os.path.abspath(path)).startswith(os.path.normcase(os.path.join(t.home, "backups"))), path)
    a.click("backup_tool")
    t.check("the button saves and says where", os.path.isfile(find(a.value("hou.ui.statuses"))))
    count = a.value("len({__import__('houdini_bridge').backup() for _ in range(3)})")
    t.check("backups in one second get distinct files", count == "3", count)
    job = job_of(a.run("hou.edit('x')")[2])
    rc, _, errtext = t.send(None, "-s", a.id, "--undo", job, "--backup")
    t.check("--undo --backup saves too", rc == 0 and os.path.isfile(find(errtext)), errtext)


@case
def backup_of_saved_scene(t):
    folder = os.path.join(t.home, "job").replace("\\", "/")
    os.makedirs(folder)
    hip = folder + "/shot.hip"
    open(hip, "w").close()
    for variable, expected in (("", folder + "/backup"), ("$HIP/bk", folder + "/bk"),
                               ("mine", folder + "/mine")):
        a = t.session(FAKE_HIP=hip, FAKE_BACKUP_DIR=variable)
        path = a.value("__import__('houdini_bridge').backup()")
        t.check("HOUDINI_BACKUP_DIR=%r" % variable,
                os.path.isfile(path) and os.path.dirname(path) == expected, path)
    odd = os.path.join(t.home, "job", "it's").replace("\\", "/")
    os.makedirs(odd)
    for path in (folder + "/shot$F4.hip", odd + "/shot.hip"):
        open(path, "w").close()
        a = t.session(FAKE_HIP=path)
        saved = a.value("__import__('houdini_bridge').backup()")
        t.check("a $ or a quote in the path: %s" % os.path.basename(path), os.path.isfile(saved)
                and saved.startswith(os.path.dirname(path) + "/backup/"), saved)
    a = t.session(FAKE_HIP=hip, FAKE_BACKUP_DIR=hip + "/not_a_folder")
    rc, out, _ = a.run("hou.edit('stray')", "--backup")
    t.check("the backup fails: exit 1 and nothing runs", rc == 1 and "nothing ran" in out
            and a.value("hou.nodes") == "[]", (rc, out))


# --- security and robustness ------------------------------------------------

@case
def strangers(t):
    a = t.session()
    port = a.info()["port"]
    silent = [socket.create_connection(("127.0.0.1", port)) for _ in range(3)]
    began = time.time()
    t.check("silent connections stall nobody", a.value("1") == "1" and time.time() - began < 4)
    for sock in silent:
        sock.close()
    saved = a.info()
    scene = a.scene()
    with open(a.file, "w") as f:
        json.dump(dict(saved, token="0" * 64), f)
    rc, out, _ = t.send("hou.edit('stray')", "-s", a.id, "--scene", scene)
    t.check("wrong token: refused", rc == 10, (rc, out))
    with open(a.file, "w") as f:
        json.dump(saved, f)
    t.check("right token: works, and nothing had run", a.value("hou.nodes") == "[]")
    held = []
    for folder, _, names in os.walk(t.home):
        for name in names:
            path = os.path.join(folder, name)
            if path != a.file:
                with open(path, encoding="utf-8", errors="replace") as f:
                    if saved["token"] in f.read():
                        held.append(path)
    t.check("the token is in no log or record", not held, held)


@case
def security(t):
    a = t.session()
    scene, entry = a.scene(), a.info()
    port = entry["port"]
    t.check("it listens on this machine only", a.value(
        "__import__('houdini_bridge')._state['bridge']._sock.getsockname()[0]") == "127.0.0.1")
    thief = socket.socket()
    thief.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        thief.bind(("127.0.0.1", port))
        taken = True
    except OSError:
        taken = False
    thief.close()
    t.check("no other program can take over its port", not taken and a.value(
        "(lambda s: __import__('houdini_bridge')._state['bridge']._sock.getsockopt("
        "s.SOL_SOCKET, s.SO_EXCLUSIVEADDRUSE) != 0)(__import__('socket'))") == "True")

    request = {"op": "run", "job": "0" * 8, "scene": scene, "code": "hou.edit('stray')",
               "start_by": time.time() + 20, "run_timeout": 5}
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        protocol.recv_msg(sock)
        protocol.send_msg(sock, {"nonce": "1", "mac": "0" * 64})
        protocol.send_msg(sock, request)
        try:
            answer = protocol.recv_msg(sock)
        except OSError:
            answer = None
    t.check("a client without the token gets no answer", answer is None, answer)
    time.sleep(0.3)
    t.check("and its code does not run", a.value("hou.nodes") == "[]")

    sock, _ = protocol.open_session(entry)
    with sock:
        protocol.send_msg(sock, dict(request, job="../../../stray"))
        answer = protocol.recv_msg(sock)
    t.check("a job id that is not one is refused", answer["status"] == "bad_request"
            and a.value("hou.nodes") == "[]", answer)
    for _ in range(40):     # more than it takes at once
        protocol.open_session(entry)[0].close()
    t.check("connections that ended make room for others", a.value("1") == "1")

    received = []
    with socket.create_server(("127.0.0.1", 0)) as fake:
        fake.settimeout(10)

        def listen():
            conn, _ = fake.accept()
            with conn:
                conn.settimeout(3)
                protocol.send_msg(conn, {"bridge": protocol.PROTOCOL, "nonce": "1"})
                protocol.recv_msg(conn)
                protocol.send_msg(conn, {"mac": "0" * 64, "info": {"id": "0000bb"}})
                try:
                    received.append(protocol.recv_msg(conn))
                except OSError:
                    pass
        thread = threading.Thread(target=listen)
        thread.start()
        path = os.path.join(t.home, "sessions", "0000bb.json")
        with open(path, "w") as f:
            json.dump(dict(entry, id="0000bb", port=fake.getsockname()[1]), f)
        rc = t.send("secret = 1", "-s", "0000bb", "--scene", scene)[0]
        thread.join()
        os.remove(path)
    t.check("a listener that can't prove it is the session is sent no code",
            rc == 10 and not received, (rc, received))


@case
def main_thread_checks(t):
    a = t.session()
    a.artist("""
import time
from houdini_bridge import server
job = server.Job({"op": "run", "job": "a" * 8, "code": "hou.edit('late')", "run_timeout": 5,
                  "start_by": time.time() - 0.1, "scene": houdini_bridge._state["bridge"].scene})
houdini_bridge._state["bridge"]._run_job(job)
hou.late = job.state, job.result["status"]
""")
    t.check("a job whose time to start has passed is refused on the main thread too",
            a.value("hou.late, hou.nodes") == "('withdrawn', 'not_started') []",
            a.value("hou.late, hou.nodes"))
    a.artist("""
from houdini_bridge import protocol
hou.write_record = protocol.write_record
def failing(job, kind, record):
    if kind == "start": raise OSError("disk full")
    return hou.write_record(job, kind, record)
protocol.write_record = failing
""")
    rc, out, _ = a.run("hou.edit('stray')")
    t.check("no start record, no run: exit 1", rc == 1 and "disk full" in out
            and "nothing ran" in out, (rc, out))
    a.artist("from houdini_bridge import protocol; protocol.write_record = hou.write_record")
    t.check("and nothing did run", a.value("hou.nodes") == "[]")
    a.flag("quit")
    a.proc.wait(timeout=5)
    t.check("a normal quit removes the session file", not os.path.exists(a.file))


@case
def restart(t):
    package_dir = os.path.join(t.home, "package")
    shutil.copytree(PACKAGE_DIR, package_dir, ignore=shutil.ignore_patterns("__pycache__"))
    server = os.path.join(package_dir, "houdini_bridge", "server.py")
    with open(server, encoding="utf-8") as f:
        source = f.read()

    def edit(text):
        with open(server, "w", encoding="utf-8") as f:
            f.write(source + text)

    a = t.session(FAKE_PACKAGE_DIR=package_dir)
    reload_code = "import houdini_bridge as hb; hb.restart(); from houdini_bridge import server"
    job = job_of(a.run("x = 5; import houdini_bridge; old = houdini_bridge")[2])
    scene = a.scene()

    edit("\nMARK = 'v2'\n")
    t.check("restart: exit 0", a.run(reload_code)[0] == 0)
    t.check("new code is loaded",
            a.value("__import__('houdini_bridge.server').server.MARK") == "v2")
    t.check("scene name and variables are kept", a.run("print(x)", scene=scene)[1] == "5\n")
    t.check("old references still control the bridge", a.value("old.is_running()") == "True")
    t.check("no callbacks pile up", a.value("hou.callbacks()[1]") == "1")
    t.check("earlier results are kept", t.send(None, "--result", job)[0] == 0)

    for name, text in (("a syntax error", "\ndef (\n"),
                       ("code that fails half-way", "\nMARK = 'broken'\nprotocol = None\n1 / 0\n"),
                       ("a bridge that can't start", "\nBridge._start = None\n")):
        edit(text)
        rc = a.run(reload_code)[0]
        t.check("restart with %s: exit 1" % name, rc == 1, rc)
        t.check("%s: the old bridge carries on" % name,
                a.value("__import__('houdini_bridge.server').server.MARK") == "v2")
        rc, out, _ = a.run("import hdefereval\n"
                           "print(hdefereval.executeInMainThreadWithResult(lambda: 'ok'))",
                           "--run-timeout", "3")
        t.check("%s: the freeze guard is back" % name, out == "ok\n", (rc, out))

    edit("\nMARK = 'v3'\n")
    blocker = subprocess.Popen(
        [sys.executable, "-c", "import sys, time\nf = open(sys.argv[1])\nprint('open', flush=True)\n"
         "time.sleep(0.8)", a.file], stdout=subprocess.PIPE, text=True)
    blocker.stdout.readline()
    rc, out, _ = t.send(reload_code, "-s", a.id, "--scene", scene)
    blocker.communicate()
    t.check("restart while something reads the session file", rc == 0, (rc, out))
    t.check("reachable, new code", a.value("__import__('houdini_bridge.server').server.MARK") == "v3")

    a.click("toggle_pause")
    a.artist("__import__('houdini_bridge').restart()")
    t.check("restart keeps a pause", a.run("hou.edit('stray')", scene=scene)[0] == 9)
    a.artist("__import__('houdini_bridge').toggle_pause()")
    a.artist("__import__('houdini_bridge').toggle_running()")
    a.artist("__import__('houdini_bridge').restart()")
    t.check("restart of a stopped bridge renames the scene", a.run("pass", scene=scene)[0] == 7)


# --- without a session ------------------------------------------------------

@local_case
def install(t):
    import importlib.util
    spec = importlib.util.spec_from_file_location("install_under_test",
                                                  os.path.join(ROOT, "install.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name in ("houdini22.0", "houdini19.5", "2024.1", "21.0", "houdini22.0.bak"):
        os.makedirs(os.path.join(t.home, name))
    target = os.path.join(t.home, "houdini22.0", "packages", "houdini_bridge.json")

    def files():
        return [os.path.join(folder, name) for folder, _, names in os.walk(t.home)
                for name in names]

    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        module.main(["--dry-run"], roots=[t.home])
        t.check("a dry run writes nothing", not files(), files())
        module.main([], roots=[t.home])
        t.check("only real, supported prefs folders are used", files() == [target], files())
        with open(target) as f:
            hpath = json.load(f)["hpath"]
        t.check("it points at this repo's houdini folder", os.path.isfile(
            os.path.join(hpath, "scripts", "python", "houdini_bridge", "server.py")), hpath)
        module.main(["--uninstall"], roots=[t.home])
    t.check("uninstall removes it", not files(), files())


@local_case
def startup_hook(t):
    hooks = [os.path.join(ROOT, "houdini", "python3.%dlibs" % minor, "uiready.py")
             for minor in (11, 13)]
    texts = []
    for hook in hooks:
        with open(hook, encoding="utf-8") as f:
            texts.append(f.read())
    t.check("both hooks are identical", texts[0] == texts[1])
    program = """
import os, runpy, sys, types
hou = types.ModuleType("hou")
hou.isUIAvailable = lambda: sys.argv[2] == "ui"
sys.modules["hou"] = hou
calls = []
bridge = types.ModuleType("houdini_bridge")
bridge.start = lambda: calls.append(1)
if sys.argv[3] == "ok":
    sys.modules["houdini_bridge"] = bridge
else:
    sys.path.insert(0, sys.argv[4])
runpy.run_path(sys.argv[1])
print("started" if calls else "not started")
"""
    def run(ui, mode, **env):
        proc = subprocess.run([sys.executable, "-B", "-c", program, hooks[1], ui, mode, PACKAGE_DIR],
                              env=dict(t.env, **env), capture_output=True, text=True)
        return proc.returncode, proc.stdout.strip(), proc.stderr
    t.check("graphical session: starts", run("ui", "ok")[:2] == (0, "started"), run("ui", "ok"))
    t.check("no UI: does not", run("noui", "ok")[:2] == (0, "not started"))
    t.check("disabled: does not", run("ui", "ok", HOUDINI_BRIDGE_DISABLE="1")[1] == "not started")
    result = run("ui", "broken")
    t.check("a failure never reaches Houdini", result == (0, "not started", ""), result)
    t.check("it is logged", os.path.isfile(os.path.join(t.home, "logs", "startup-errors.log")))


@local_case
def tools_errors(t):
    program = """
import sys, types
class Node(object):
    def __init__(self, path, errors=(), warnings=(), children=()):
        self.path = lambda: path
        self.errors = lambda: errors
        self.warnings = lambda: warnings
        self.allSubChildren = lambda recurse_in_locked_nodes=True: children
bad = Node("/obj/geo1/file1", errors=("Unable to read\\n  file",))
warn = Node("/obj/geo1/wrangle1", warnings=("slow",))
clean = Node("/obj/geo1/box1")
geo = Node("/obj/geo1", children=(bad, warn, clean))
hou = types.ModuleType("hou")
hou.Error = Exception
hou.node = lambda path: geo if path == "/obj/geo1" else None
sys.modules["hou"] = hou
sys.path.insert(0, sys.argv[1])
from houdini_bridge import tools
error = ("/obj/geo1/file1", "ERROR", "Unable to read file")
assert tools.errors("/obj/geo1") == [error, ("/obj/geo1/wrangle1", "WARNING", "slow")]
assert tools.errors(geo, warnings=False) == [error]
assert tools.errors(clean) == []
try:
    tools.errors("/obj/missing")
except ValueError:
    print("all good")
"""
    proc = subprocess.run([sys.executable, "-B", "-c", program, PACKAGE_DIR],
                          capture_output=True, text=True)
    t.check("tools.errors()", proc.stdout.strip().endswith("all good"), proc.stderr)


@case
def reload_python_button(t):
    """The button hands over to DW_pyreload, which lives in the pipeline."""
    a = t.session()
    a.run("kept = 1")
    a.click("reload_python_tool")
    t.check("without DW_pyreload on the path it says so",
            "not on this session's Python path" in a.value("hou.ui.statuses[-1]"),
            a.value("hou.ui.statuses[-1]"))
    library = tempfile.mkdtemp(dir=t.home)
    with open(os.path.join(library, "DW_pyreload.py"), "w", encoding="utf-8") as f:
        f.write("calls = []\ndef tool():\n    calls.append(1)\n    return ['x']\n")
    a.run("import sys; sys.path.insert(0, %r)" % library)
    a.click("reload_python_tool")
    t.check("with it, the button runs DW_pyreload.tool() once", a.value(
        "len(__import__('DW_pyreload').calls)") == "1")
    t.check("variables kept between calls are where DW_pyreload looks for them",
            a.value("'__builtins__' in globals()") == "True")
    with open(os.path.join(t.home, "logs", a.id + ".log"), encoding="utf-8") as f:
        t.check("the clicks are logged", f.read().count("shelf button: Reload Python") == 2)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "bridge_init", os.path.join(PACKAGE_DIR, "houdini_bridge", "__init__.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    t.check("the bridge asks DW_pyreload to leave it alone", "restart()" in module.__no_reload__)


@local_case
def shelf_file(t):
    import xml.etree.ElementTree as xml
    root = xml.parse(os.path.join(ROOT, "houdini", "toolbar", "DW_bridge.shelf")).getroot()
    members = [m.get("name") for m in root.find("toolshelf")]
    tools = {tool.get("name"): tool.find("script").text for tool in root.findall("tool")}
    t.check("every button has a tool", set(members) == set(tools), (members, list(tools)))
    with open(os.path.join(PACKAGE_DIR, "houdini_bridge", "__init__.py"), encoding="utf-8") as f:
        source = f.read()
    for name, script in tools.items():
        function = re.search(r"houdini_bridge\.(\w+)\(\)", script).group(1)
        t.check("%s calls a function that exists" % name, "def %s(" % function in source)


# --- runner -----------------------------------------------------------------

def interpreters():
    found = [("Python %d.%d" % sys.version_info[:2], sys.executable, None)]
    root = r"C:\Program Files\Side Effects Software"
    newest = {}
    for install_dir in glob.glob(os.path.join(root, "Houdini *")):
        match = re.search(r"Houdini (\d+)\.(\d+)\.(\d+)$", install_dir)
        if match:
            major, minor, build = map(int, match.groups())
            if (major, minor) >= (20, 5):
                newest[major, minor] = max(newest.get((major, minor), (0, "")), (build, install_dir))
    for version in sorted(newest):
        install_dir = newest[version][1]
        for exe in glob.glob(os.path.join(install_dir, "python3*", "python.exe")):
            python = os.path.basename(os.path.dirname(exe)).replace("python3", "3.")
            real = os.path.join(install_dir, "houdini", "python%slibs" % python, "hdefereval.py")
            if os.path.exists(real):
                found.append((os.path.basename(install_dir), exe, real))
    return found


def run_case(function, label, python, hdefereval):
    t = T("%s [%s]" % (function.__name__, label), python, hdefereval)
    began = time.time()
    try:
        function(t)
    except Exception as error:
        import traceback
        t.quiet_console = False
        t.check("case crashed", False, traceback.format_exc() or error)
    finally:
        t.close()
    return t, time.time() - began


def main():
    words = sys.argv[1:]
    wanted = lambda f: not words or any(word in f.__name__ for word in words)
    pythons = interpreters()
    plan = [(f, "local", sys.executable, None) for f in LOCAL_CASES if wanted(f)]
    plan += [(f, label, exe, real) for f in BRIDGE_CASES if wanted(f)
             for label, exe, real in pythons]
    print("%d cases under: %s" % (len(plan), ", ".join(label for label, _, _ in pythons)))
    began, checks, failures, slowest = time.time(), 0, [], []
    # Cases mostly wait on timeouts, so this many keep the cores half busy.
    workers = max(2, min(14, (os.cpu_count() or 4) - 2))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for t, took in pool.map(lambda job: run_case(*job), plan):
            checks += t.count
            failures += t.failures
            slowest.append((took, t.name))
            print("%s %-60s %3d checks %5.1fs" % (
                "FAIL" if t.failures else "ok  ", t.name, t.count, took), flush=True)
    for failure in failures:
        print("\nFAIL  " + failure)
    print("\n%d checks, %d failed, %.0fs with %d at a time" % (
        checks, len(failures), time.time() - began, workers))
    return 1 if failures or not plan else 0


if __name__ == "__main__":
    sys.exit(main())
