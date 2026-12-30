"""Wire protocol and session registry shared by Houdini and hou_send.py.

Standard library only and no `hou` import, so the sender can use it too.

Transport: TCP on 127.0.0.1, length-prefixed JSON frames, mutual HMAC-SHA256
handshake with a per-session token. Each Houdini session advertises itself
with one small file in sessions_dir(), and every job that starts leaves a
start record and a done record in results/, so a result can be read even when
the session is busy, stopped or gone.
"""
import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import struct
import time

PROTOCOL = 2
MAX_FRAME = 64 * 1024 * 1024
HANDSHAKE_FRAME = 64 * 1024


class BridgeError(Exception):
    pass


class AuthError(BridgeError):
    pass


class VersionError(BridgeError):
    """The session runs a different version of the bridge than this one."""


# --- where runtime state lives ---------------------------------------------

def home():
    """Folder for session files, logs and spilled output.

    Local to this machine and private to the user. Never a synced folder.
    """
    override = os.environ.get("HOUDINI_BRIDGE_HOME")
    if override:
        return override
    base = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "houdini-bridge")


def sessions_dir():
    return os.path.join(home(), "sessions")


def write_json(path, obj):
    """Write a JSON file in one step, so a reader never sees half of it."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%s.tmp" % (path, secrets.token_hex(4))
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        for attempt in range(60):
            try:
                os.replace(tmp, path)
                return path
            except PermissionError:
                # Windows refuses while another process has the file open: a
                # sender reading it, or a virus scanner. That passes quickly.
                if attempt == 59:
                    raise
                time.sleep(0.025)
    except BaseException:
        remove_file(tmp)
        raise


def read_json(path):
    """The object in a JSON file, or None if it is missing or unreadable."""
    for _ in range(5):
        try:
            with open(path, encoding="utf-8") as f:
                obj = json.load(f)
            return obj if isinstance(obj, dict) else None
        except PermissionError:
            time.sleep(0.02)  # being replaced right now
        except (OSError, ValueError):
            return None
    return None


def remove_file(path):
    try:
        os.remove(path)
    except OSError:
        pass


def session_path(session_id):
    return os.path.join(sessions_dir(), session_id + ".json")


def write_session(entry):
    """`entry` has a port and token for a running bridge, or a "state" of
    "stopped" or "failed" for a Houdini that is open but can't be reached."""
    return write_json(session_path(entry["id"]), entry)


def read_sessions():
    """Every valid session file, with its path under "_path"."""
    entries = []
    try:
        names = sorted(os.listdir(sessions_dir()))
    except OSError:
        return entries
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(sessions_dir(), name)
        entry = read_json(path)
        try:
            int(entry["pid"]), entry["id"]
            if not entry.get("state"):
                int(entry["port"]), entry["token"]
        except (ValueError, KeyError, TypeError):
            continue
        entry["_path"] = path
        entries.append(entry)
    return entries


def process_created(pid):
    """When the process started, as an opaque number. 0 if it exists but the
    time is unknown, None if there is no such process. Never signals it."""
    pid = int(pid)
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except OSError:
            pass
        return 0
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_ulonglong)] * 4
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        return 0 if ctypes.get_last_error() == 5 else None  # access denied: it exists
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value != 259:
            return None  # not STILL_ACTIVE
        times = [ctypes.c_ulonglong() for _ in range(4)]
        if not kernel32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return 0
        return times[0].value
    finally:
        kernel32.CloseHandle(handle)


def owner_alive(entry):
    """True if the Houdini that wrote this session file or job record is still
    running. Windows reuses PIDs, so the start time has to match too."""
    created = process_created(entry["pid"])
    recorded = entry.get("process_created")
    return created is not None and not (created and recorded and created != recorded)


# --- job records -----------------------------------------------------------

def valid_job_id(job_id):
    return isinstance(job_id, str) and re.fullmatch(r"[0-9a-f]{8}", job_id) is not None


def _record_path(job_id, kind):
    return os.path.join(home(), "results", "%s.%s.json" % (job_id, kind))


def write_record(job_id, kind, obj):
    """`kind` is "start", written before the code runs, or "done"."""
    return write_json(_record_path(job_id, kind), obj)


def read_record(job_id, kind):
    return read_json(_record_path(job_id, kind))


def job_ids():
    """Ids of every job with a start record, oldest first."""
    folder = os.path.join(home(), "results")
    found = []
    try:
        names = os.listdir(folder)
    except OSError:
        return found
    for name in names:
        job_id = name[:-len(".start.json")]
        if name.endswith(".start.json") and valid_job_id(job_id):
            try:
                found.append((os.path.getmtime(os.path.join(folder, name)), job_id))
            except OSError:
                pass
    return [job_id for _, job_id in sorted(found)]


def prune_old_files(days=14):
    """Delete logs, job records and spilled output older than `days`. Scene
    backups are never deleted."""
    cutoff = time.time() - days * 86400
    for sub in ("logs", "output", "results"):
        folder = os.path.join(home(), sub)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            try:
                if os.path.getmtime(path) < cutoff:
                    os.remove(path)
            except OSError:
                pass


def append_log(name, text):
    """Append to a log file under home()/logs. Never raises."""
    try:
        folder = os.path.join(home(), "logs")
        os.makedirs(folder, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(os.path.join(folder, name), "a", encoding="utf-8", errors="replace") as f:
            f.write("%s  %s\n" % (stamp, text))
    except Exception:
        pass


# --- framing ---------------------------------------------------------------

def _recv_exact(sock, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(min(size - len(buf), 1 << 20))
        if not chunk:
            raise ConnectionError("connection closed")
        buf += chunk
    return bytes(buf)


def send_msg(sock, obj):
    data = json.dumps(obj).encode("utf-8")
    sock.sendall(struct.pack(">I", len(data)) + data)


def recv_msg(sock, limit=MAX_FRAME):
    (size,) = struct.unpack(">I", _recv_exact(sock, 4))
    if size > limit:
        raise BridgeError("frame of %d bytes exceeds the limit" % size)
    obj = json.loads(_recv_exact(sock, size).decode("utf-8"))
    if not isinstance(obj, dict):
        raise BridgeError("frame is not an object")
    return obj


# --- handshake -------------------------------------------------------------

def _mac(token, role, server_nonce, client_nonce):
    text = "%s:%s:%s" % (role, server_nonce, client_nonce)
    return hmac.new(token.encode("utf-8"), text.encode("utf-8"), hashlib.sha256).hexdigest()


def server_handshake(sock, token, info):
    """Prove we hold the token and check the client does. Then send `info`."""
    server_nonce = secrets.token_hex(16)
    send_msg(sock, {"bridge": PROTOCOL, "nonce": server_nonce})
    reply = recv_msg(sock, HANDSHAKE_FRAME)
    client_nonce = str(reply.get("nonce", ""))
    expected = _mac(token, "client", server_nonce, client_nonce)
    if not hmac.compare_digest(str(reply.get("mac", "")), expected):
        raise AuthError("client does not hold this session's token")
    send_msg(sock, {"mac": _mac(token, "server", server_nonce, client_nonce), "info": info})


def client_handshake(sock, token):
    """Returns the session's info. Raises before any code is sent if the
    other end is not the session that wrote the token."""
    hello = recv_msg(sock, HANDSHAKE_FRAME)
    if hello.get("bridge") != PROTOCOL:
        raise VersionError("session speaks bridge protocol %r, this sender speaks %r"
                          % (hello.get("bridge"), PROTOCOL))
    server_nonce = str(hello.get("nonce", ""))
    client_nonce = secrets.token_hex(16)
    send_msg(sock, {"nonce": client_nonce,
                    "mac": _mac(token, "client", server_nonce, client_nonce)})
    reply = recv_msg(sock, HANDSHAKE_FRAME)
    expected = _mac(token, "server", server_nonce, client_nonce)
    if not hmac.compare_digest(str(reply.get("mac", "")), expected):
        raise AuthError("the listener on this port is not the registered session")
    return reply.get("info") or {}


def open_session(entry, connect_timeout=1.0, io_timeout=5.0):
    """Connect and authenticate. Returns (socket, info)."""
    sock = socket.create_connection(("127.0.0.1", int(entry["port"])), timeout=connect_timeout)
    try:
        sock.settimeout(io_timeout)
        info = client_handshake(sock, entry["token"])
    except BaseException:
        sock.close()
        raise
    return sock, info
