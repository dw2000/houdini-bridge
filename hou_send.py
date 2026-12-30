"""Run Python in a live Houdini session and print what it outputs.

    python hou_send.py --list                          sessions, and the scene each has open
    python hou_send.py -s ID --scene SCENE script.py   run a file
    echo "print(1)" | python hou_send.py -s ID --scene SCENE
    python hou_send.py -s ID --undo JOB                undo that job, if nothing came after it
    python hou_send.py -s ID --ping                    flash a message in that Houdini window
    python hou_send.py --result JOB [--wait SECONDS]   what became of a job
    python hou_send.py --cancel JOB                    stop a job that is stuck
    python hou_send.py -s ID --esc                     press Esc in that Houdini, to stop a cook
    python hou_send.py --jobs                          recent jobs

ID and SCENE come from --list. Both are always required, so code can't land in
another Houdini, or in a scene that was opened since you looked.

Only the code's own output goes to stdout. stderr names the job before it is
sent, then the session, hip file and scene that ran it.

Exit codes:
    0   ran without error
    1   the code raised in Houdini (traceback on stdout) or called sys.exit()
        with an error, or the undo was refused
    2   bad arguments, unreadable or empty script, or unknown job. Nothing ran.
    3   no Houdini is open with the bridge
    4   --session or --scene is missing, or no such session. Nothing ran.
    5   Houdini was busy and the code was withdrawn. It did NOT run and never will.
    6   still running. Do not send it again. Collect it with --result JOB.
    7   another scene is open than the one in --scene. Nothing ran.
    8   Houdini quit or crashed. The message says whether the code had started.
    9   the artist paused the bridge. Nothing ran.
    10  that Houdini is open but not answering, probably busy. This call did
        nothing.
    11  the bridge in that Houdini is stopped, failed to start, or is an older
        version. Nothing ran.
    12  hou_send.py itself failed. If it had named a job, check --result JOB.
"""
import argparse
import concurrent.futures
import math
import os
import secrets
import sys
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "houdini", "scripts", "python"))
from houdini_bridge import protocol  # noqa: E402

REPLY_MARGIN = 3.0      # seconds past the timeouts to wait for the reply itself


def err(*lines):
    print(*lines, sep="\n", file=sys.stderr, flush=True)


# --- sessions ---------------------------------------------------------------

def open_houdinis():
    """Session files whose Houdini is still running. Removes the others."""
    entries = []
    for entry in protocol.read_sessions():
        if protocol.owner_alive(entry):
            entries.append(entry)
        else:
            protocol.remove_file(entry["_path"])
    return entries


def connect(entry):
    """Returns (socket, info). The socket is None if the session can't take a
    request, and info["state"] then says why."""
    if entry.get("state"):
        return None, dict(entry)
    try:
        return protocol.open_session(entry, connect_timeout=2.0, io_timeout=3.0)
    except protocol.VersionError as error:
        return None, dict(entry, state="outdated", error=str(error))
    except (OSError, protocol.BridgeError, ValueError) as error:
        return None, dict(entry, state="no answer", error=str(error) or repr(error))


def look(entry):
    sock, info = connect(entry)
    if sock is not None:
        sock.close()
    return info


def table(rows):
    rows = [["-" if cell in (None, "") else str(cell) for cell in row] for row in rows]
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)) + "  " + row[-1]
        for row in rows)


def session_table(entries):
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(look, entries))
    rows = [("SESSION", "SCENE", "STATE", "JOB", "PID", "HOUDINI", "HIP FILE")]
    for info in infos:
        state = info.get("state")
        detail = info.get("hip")
        if state in ("no answer", "failed", "outdated"):
            detail = "%s (%s)" % (detail or "?", info.get("error"))
        rows.append((info["id"], info.get("scene"), state, info.get("current_job"),
                     info["pid"], info.get("houdini"), detail))
    return table(rows)


def find_session(wanted):
    """Returns (entry, None), or (None, exit code) after explaining."""
    entries = open_houdinis()
    if not entries:
        err("No Houdini is open with the bridge.",
            "If Houdini is open, it may have been started before the bridge was installed.")
        return None, 3
    for entry in entries:
        if wanted and entry["id"] == wanted:
            return entry, None
    if wanted:
        err("There is no session %r now. That Houdini was closed, or the id is wrong." % wanted,
            "Nothing was sent. Don't switch to another session without checking the hip file.")
    else:
        err("Say which session with --session ID. Nothing was sent.")
    err(session_table(entries))
    return None, 4


def explain_unreachable(info):
    state = info["state"]
    if state == "stopped":
        err("The bridge in session %s is stopped. Nothing ran." % info["id"],
            "Houdini is open. Ask the user to click Stop / Start on the DW Bridge shelf.")
        return 11
    if state == "failed":
        err("The bridge failed to start in session %s: %s" % (info["id"], info.get("error")),
            "Houdini is open. Details: %s" % os.path.join(
                protocol.home(), "logs", "startup-errors.log"))
        return 11
    if state == "outdated":
        err("Session %s runs a different version of the bridge. Nothing ran." % info["id"],
            "Ask the user to restart that Houdini when it suits them.")
        return 11
    err("Session %s is open but did not answer (%s). Nothing ran." % (
            info["id"], info.get("error")),
        "Houdini is probably busy, for example cooking. Try again later.")
    return 10


# --- jobs -------------------------------------------------------------------

def job_status(job):
    """What the job's records on disk say: a full result, or a dict with a
    status of running, died or unknown."""
    done = protocol.read_record(job, "done")
    if done:
        return done
    start = protocol.read_record(job, "start")
    if not start:
        return {"status": "unknown", "job": job}
    if protocol.owner_alive(start):
        return dict(start, status="running")
    # Houdini may have finished the job just before it closed.
    return protocol.read_record(job, "done") or dict(start, status="died")


def settle(job, entry, start_by):
    """The reply did not arrive. Find out what became of the job."""
    patience = time.time() + 2.0    # a crashed process takes a moment to go
    while True:
        found = job_status(job)
        if found["status"] == "unknown":
            if not protocol.owner_alive(entry):
                # Look again: it may have started the job and then died.
                found = job_status(job)
                return dict(entry, **found) if found["status"] != "unknown" else dict(
                    entry, status="died_before", job=job)
            # Houdini refuses to start a job after start_by.
            if time.time() > start_by + 2.0:
                return dict(entry, status="not_started", job=job)
        elif found["status"] != "running" or time.time() > patience:
            return found
        time.sleep(0.1)


def submit(entry, op, args, **request):
    """Send one job and return its reply, or an exit code if it wasn't sent."""
    sock, info = connect(entry)
    if sock is None:
        return explain_unreachable(info)
    job = secrets.token_hex(4)
    err("Sending job %s to session %s" % (job, entry["id"]))
    start_by = time.time() + args.start_timeout
    request.update(op=op, job=job, start_by=start_by, run_timeout=args.run_timeout)
    try:
        protocol.send_msg(sock, request)
        sock.settimeout(args.start_timeout + args.run_timeout + REPLY_MARGIN)
        return protocol.recv_msg(sock)
    except (OSError, protocol.BridgeError, ValueError):
        return settle(job, entry, start_by)
    finally:
        sock.close()


def report(reply):
    """Print a reply and return the exit code."""
    status, job = reply.get("status"), reply.get("job")
    parts = ["session %s" % (reply.get("id")), "Houdini %s" % reply.get("houdini"),
             str(reply.get("hip")), "scene %s" % reply.get("scene"), "job %s" % job]
    if status in ("ok", "error") and "seconds" in reply:
        parts.append("%ss" % reply["seconds"])
        if reply.get("kind") == "run":
            parts.append("undo entry: %s" % ("yes" if reply.get("can_undo") else "none"))
    err("[" + " | ".join(parts) + "]")

    if status in ("ok", "error"):
        if reply.get("backup"):
            err("Backup saved: %s" % reply["backup"])
        print(reply.get("output", ""), end="", flush=True)
        if reply.get("truncated"):
            err("Output was %d characters; the middle was cut. Full text: %s"
                % (reply["truncated"], reply.get("full_output")))
        return 0 if status == "ok" else 1
    if status == "not_started":
        err("Houdini was busy (cooking, or a dialog is open), so the job was withdrawn.",
            "It did NOT run and never will. Safe to send again later.")
        return 5
    if status == "running":
        err("Still running in Houdini. Do not send it again.",
            "  Collect the result:  hou_send.py --result %s --wait 60" % job,
            "  Stop it if stuck:    hou_send.py --cancel %s" % job)
        return 6
    if status == "scene_changed":
        err("Another scene is open in this session than the one you named. Nothing ran.",
            "Open now: scene %s, %s" % (reply.get("scene"), reply.get("hip")),
            "Variables from earlier calls may point at deleted nodes. Look at this scene before",
            "you go on, and make sure it is the one the user means.")
        return 7
    if status == "died":
        err("Houdini quit or crashed while this job was running.",
            "The code had started, so it may have caused this. Don't send it again as it is.")
        return 8
    if status == "died_before":
        err("Houdini quit or crashed before the job started. It did NOT run.")
        return 8
    if status == "paused":
        err("The artist paused the bridge in this session. Nothing ran, and it won't later.")
        return 9
    if status == "stopped":
        err("The bridge in this session was stopped. Nothing ran, and it won't later.")
        return 11
    err("The bridge refused the request: %s" % (reply.get("output") or status))
    return 2


def show_result(job, wait):
    deadline = time.time() + wait
    while True:
        found = job_status(job)
        if found["status"] != "running" or time.time() >= deadline:
            break
        time.sleep(0.2)
    if found["status"] == "unknown":
        err("There is no record that job %s started." % job,
            "If it was sent longer ago than its --start-timeout, it did not run and never will.")
        return 2
    return report(found)


def press_escape(entry):
    """Has that Houdini post Esc to its own windows, which interrupts a cook.
    Returns how many windows got it, or None if the session did not answer."""
    sock, info = connect(entry)
    if sock is None:
        return None
    try:
        protocol.send_msg(sock, {"op": "esc"})
        reply = protocol.recv_msg(sock) or {}
        return reply.get("windows", 0) if reply.get("status") == "esc" else None
    except (OSError, protocol.BridgeError, ValueError):
        return None
    finally:
        sock.close()


def escape(entry):
    sock, info = connect(entry)
    if sock is None:
        return explain_unreachable(info)
    sock.close()
    windows = press_escape(entry)
    if not windows:
        err("Esc was not sent: session %s %s." % (entry["id"], (
            "did not take the request. If its bridge is older than this file, send "
            "houdini_bridge.restart()" if windows is None else "has no window to take it")))
        return 10 if windows is None else 1
    err("Esc sent to session %s. A cook there stops within about a second;" % entry["id"],
        "if nothing was cooking, Houdini's interface gets the keypress instead.")
    return 0


def cancel(job):
    start = protocol.read_record(job, "start")
    reply, silent, session = None, [], None
    for entry in open_houdinis():
        # A job that is still waiting has no record, so ask every session.
        if start and entry["id"] != start.get("id"):
            continue
        sock, info = connect(entry)
        if sock is None:
            if info["state"] == "no answer":
                silent.append(entry["id"])
            continue
        try:
            protocol.send_msg(sock, {"op": "cancel", "job": job})
            reply = protocol.recv_msg(sock)
        except (OSError, protocol.BridgeError, ValueError):
            reply = None
        finally:
            sock.close()
        if reply and reply.get("status") != "not_running":
            session = entry
            break
    status = reply.get("status") if reply else None
    if status == "withdrawn":
        err("Job %s had not started. It is withdrawn and will never run." % job)
        return 0
    if status == "cancelling":
        # Python code stops at once. A job that is still running after a
        # second is inside one Houdini operation, usually a cook, and Esc is
        # what stops that. It is held back until then because an Esc that no
        # cook takes goes to Houdini's interface.
        started, pressed, tries = time.time(), None, 0
        while time.time() < started + 8.0:
            found = job_status(job)
            if found["status"] != "running":
                report(found)
                err("Job %s has ended%s. Edits it made before that are still in the scene." % (
                    job, ", after Esc was sent to Houdini" if pressed else ""))
                return 0
            if not pressed and tries < 3 and time.time() > started + 1.0:
                pressed, tries = press_escape(session), tries + 1
            time.sleep(0.1)
        err("Job %s was told to stop%s but has not reacted yet." % (
                job, ", and Esc was sent to Houdini," if pressed else ""),
            "It is probably inside one long Houdini operation that does not check for Esc,",
            "and will stop when that returns to Python. Check with --result %s." % job)
        return 6
    found = job_status(job)
    if found["status"] == "running":
        err("Job %s is running, but it could not be told to stop." % job,
            "It is inside a Houdini operation that has not returned to Python, or its bridge",
            "was stopped. Try --cancel again later, or wait: --result %s --wait 60" % job)
        return 6
    if found["status"] == "unknown" and silent:
        err("Nothing was cancelled. No session that answered knows job %s," % job,
            "but it may be waiting in session %s, which did not answer." % ", ".join(silent),
            "Try again. A job that waits past its --start-timeout never runs.")
        return 10
    err("Job %s is not running." % job)
    return 2


def job_table(session, limit=20):
    rows = [("JOB", "SESSION", "STATUS", "STARTED", "KIND", "LABEL")]
    for job in protocol.job_ids()[::-1]:
        start = protocol.read_record(job, "start")
        if not start or (session and start.get("id") != session):
            continue
        rows.append((job, start.get("id"), job_status(job)["status"],
                     time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start.get("time", 0))),
                     start.get("kind"), start.get("label")))
        if len(rows) > limit:
            break
    return table(rows) if len(rows) > 1 else "No recent jobs."


# --- command line -----------------------------------------------------------

def seconds(text):
    value = float(text)
    if not math.isfinite(value) or not 0 <= value <= 3600:
        raise argparse.ArgumentTypeError("must be between 0 and 3600 seconds")
    return value


def characters(text):
    value = int(text)
    if value < 200:
        raise argparse.ArgumentTypeError("must be at least 200")
    return value


def job_id(text):
    if not protocol.valid_job_id(text):
        raise argparse.ArgumentTypeError("%r is not a job id (8 hex digits)" % text)
    return text


def parse_arguments():
    parser = argparse.ArgumentParser(
        description="Run Python in a live Houdini session.",
        epilog="Exit codes are listed at the top of this file.")
    parser.add_argument("script", nargs="?", help="file to run; reads stdin if omitted")
    parser.add_argument("-s", "--session", help="session id from --list")
    parser.add_argument("--scene", help="scene from --list: the scene the code is meant for")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--list", action="store_true", help="list sessions and exit")
    action.add_argument("--jobs", action="store_true", help="list recent jobs and exit")
    action.add_argument("--ping", action="store_true",
                        help="show a message in the session's status bar")
    action.add_argument("--undo", metavar="JOB", type=job_id,
                        help="undo that job, only if it is the next thing Houdini would undo")
    action.add_argument("--result", metavar="JOB", type=job_id,
                        help="show what became of a job")
    action.add_argument("--cancel", metavar="JOB", type=job_id,
                        help="stop a running job, or withdraw a waiting one")
    action.add_argument("--esc", action="store_true",
                        help="press Esc in the session, to interrupt a cook")
    parser.add_argument("--wait", type=seconds, default=0.0,
                        help="with --result: seconds to wait for the job to finish")
    parser.add_argument("--backup", action="store_true",
                        help="save a timestamped copy of the scene before running or undoing")
    parser.add_argument("--label", help="short description, shown in Houdini's undo history")
    parser.add_argument("--start-timeout", type=seconds, default=10.0,
                        help="seconds to wait for Houdini to become idle (default 10)")
    parser.add_argument("--run-timeout", type=seconds, default=100.0,
                        help="seconds to wait for the code to finish (default 100)")
    parser.add_argument("--max-output", type=characters, default=20000,
                        help="characters of output to return (default 20000)")
    args = parser.parse_args()
    if args.script and (args.list or args.jobs or args.ping or args.undo or args.result
                        or args.cancel or args.esc):
        parser.error("a script can't be combined with that option")
    return args


def main():
    # Windows gives piped streams the ANSI code page. The bridge is UTF-8
    # both ways, and utf-8-sig drops the BOM that PowerShell 5.1 writes.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    args = parse_arguments()

    if args.list:
        entries = open_houdinis()
        print(session_table(entries) if entries else "No Houdini is open with the bridge.")
        return 0
    if args.jobs:
        print(job_table(args.session))
        return 0
    if args.result:
        return show_result(args.result, args.wait)
    if args.cancel:
        return cancel(args.cancel)

    code = None
    if not args.ping and not args.undo and not args.esc:
        try:
            if args.script:
                with open(args.script, encoding="utf-8-sig") as f:
                    code = f.read()
            else:
                code = sys.stdin.buffer.read().decode("utf-8-sig")
        except (OSError, UnicodeDecodeError) as error:
            err("Can't read the script: %s" % error)
            return 2
        if not code.strip():
            err("The script is empty. Nothing was sent.")
            return 2

    entry, problem = find_session(args.session)
    if entry is None:
        return problem
    if args.esc:
        return escape(entry)
    if args.ping:
        reply = submit(entry, "ping", args)
    elif args.undo:
        reply = submit(entry, "undo", args, target=args.undo, backup=args.backup)
    else:
        if not args.scene:
            err("Say which scene the code is meant for with --scene. Nothing was sent.",
                session_table([entry]))
            return 4
        reply = submit(entry, "run", args, code=code, label=args.label, scene=args.scene,
                       backup=args.backup, max_output=args.max_output)
    return reply if isinstance(reply, int) else report(reply)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(12)
