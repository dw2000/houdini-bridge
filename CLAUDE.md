# Houdini bridge

A lean alternative to a Houdini MCP server. A small listener starts by itself
in every graphical Houdini session, and `hou_send.py` runs Python in the
session you pick.

## Status

- Tested without Houdini: `python tests/run_tests.py` runs the real bridge
  against a fake Houdini, under this shell's Python and under the bundled
  Python of the newest build of each supported Houdini version, with that
  install's real `hdefereval.py`. The fake only guesses at some behaviour of
  Houdini; `tests/fake_session.py` lists what.
- What real Houdini has confirmed, and what it hasn't, is at the end of this
  file. Update it as items pass.
- Houdini 19.5 is not supported and won't be (it has no `uiready.py`).

## Which route to use

- Live session (inspect or edit the open scene, VEX look development):
  `python hou_send.py script.py`, or pipe code to it.
- Long cooks, caches, batch jobs, tests: hython in a separate process. Each
  hython process uses a license seat and can't see unsaved GUI changes.

## Using the bridge

1. `python hou_send.py --list` shows every open Houdini: session id, scene,
   state, running job, PID, version and hip file.
2. `python hou_send.py --session ID --scene SCENE script.py` runs a file. Or
   pipe code to it. Both flags are always required, even with one session up.

- **Never switch session or scene to make an error go away.** `--session` and
  `--scene` say which Houdini and which open file the code was written for.
  If either is refused, look at the hip file in the message and make sure it
  is the one the user means.
- A session id lasts until that Houdini closes. A scene id lasts until
  another file is opened, File > New, or the bridge is stopped and started.
  The line on stderr after each call shows the current one.
- If two sessions look alike, `--ping --session ID` flashes a message in that
  window's status bar so the user can confirm.
- `hou` is already defined. Variables persist between calls, and are shared
  by everything that uses the session.
- Only printed output comes back, on stdout. stderr names the job before it
  is sent, then the session, hip file, scene and whether the call left an
  undo entry. Keep the job id.
- Pass `--label "short description"` on edits. It becomes the undo entry,
  `Claude: short description [job id]`. One call is one undo step. A call
  that changes nothing leaves no undo entry. A call that fails halfway leaves
  its partial edit as one entry.
- After edits, check for nodes that failed: `from houdini_bridge import
  tools; tools.errors("/obj/geo1")`. Setting a parameter succeeds in Python
  even when the node then errors. It reports the last cook and cooks nothing
  itself, so a node that has not cooked since the edit reports nothing.
- `--undo JOB` undoes that job, and only if it is the next thing Houdini
  would undo. It refuses if the job changed nothing, was undone already, or
  if the user or another agent did something since. Sent code cannot call
  `hou.undos.performUndo()` itself.
- `--backup` saves a timestamped copy of the scene as it is, unsaved changes
  included, before running the code. Pass it on your first edit and before
  any edit that is hard to undo. The copy goes to `$HOUDINI_BACKUP_DIR`, or
  `backup/` beside the hip file, or `%LOCALAPPDATA%\houdini-bridge\backups`
  for a never-saved scene.
- `--result JOB` shows what became of a job. It reads a file, so it works
  while Houdini is busy, stopped or closed, for 14 days. `--jobs` lists
  recent jobs, for when an id was lost.
- `--cancel JOB` stops a job that is stuck. Python code such as an endless
  loop stops at once. If the job is still running a second later it is inside
  one Houdini operation, usually a cook, and `--cancel` then presses Esc in
  that Houdini, which stops a cook in about a second. An operation that does
  not check for Esc only stops when it returns to Python.
- `--esc --session ID` presses Esc in that Houdini, for a cook that no job of
  yours started: one the user began, or one that started after your job ended
  because a node you changed is displayed. Windows only. If nothing is
  cooking, Houdini's interface gets the keypress, where it can close a
  dialog or leave a viewport tool, so send it only to a session that is busy.
- Output over 20000 characters has its middle cut and the full text is saved
  to a file named on stderr. Change the limit with `--max-output`.
- After editing a Python module that Houdini has imported, reload it there.
  See "Reloading edited Python modules" below.
- Put code with non-ASCII characters in a script file. Windows PowerShell 5.1
  can turn them into `?` when piping. Files and output are UTF-8.

## Reloading edited Python modules

A running Houdini keeps every Python module it has imported, so an edit on
disk does nothing until the module is reloaded. After editing a `.py` file
that Houdini uses, send this to each open session that should run the new
code. Every Houdini has its own copy of each module.

    import DW_pyreload
    DW_pyreload.reload()

- `DW_pyreload.py` is not part of this repo, and the bridge works without it:
  only reloading needs it. It is a general tool in the author's pipeline
  library (a separate, private repository), in that library's
  `scripts/python` folder, with its tests in that repo's
  `tests/test_pyreload.py`. A Houdini started from a job's launcher has it on
  its path. If `import DW_pyreload` fails, the session was started another
  way: load the file by path, as the skill shows. Without the module, restart
  Houdini to pick up edited Python.
- With no arguments it reloads every loaded module whose file changed since
  the session loaded it, and prints which. The first look at a module can
  also name one that is in fact current; reloading that only resets its
  globals. `DW_pyreload.changed()` only lists
  them. `DW_pyreload.reload("DW_SaveLoad")` or
  `DW_pyreload.reload(r"C:/x/y.py")` reloads one; a package stands for its
  loaded submodules too.
- What follows the new code: `import mod` and `from mod import name` in
  other modules, callbacks already registered with Houdini, objects that
  already exist, subclasses in other modules, and functions and classes in
  variables kept between bridge calls. Shelf tools and menu scripts import at
  click time, so they follow too. It reloads itself as well, last.
- What does not: a lambda something still holds, members of an Enum held from
  before (they stop being equal to the new ones), and a constant you copied
  into a bridge variable with `from mod import NAME` (import it again).
- It only ever changes functions and classes that the reloaded module itself
  defined, matched by the name they were defined under. Anything it can't
  match for certain it leaves alone, with a NOTE if something still holds it.
- If a file has a syntax error or raises while loading, the call fails with
  `ReloadError` (exit 1) and every module is as it was. Fix the file the
  message names and send it again. Code at the top of the modules that ran
  before the failing one did run, for example a callback registration.
- Read the report. A `NOTE` line names something that stayed old, or a module
  that was skipped because another thread was running its code. A
  `REOPEN` line means a window made before the reload is still alive: its
  methods run the new code, but it was built by the old code. Tell the user
  to close and reopen it.
- "is NOT the file this session loaded" means you edited a different copy of
  the module than the one this Houdini imported. Nothing was reloaded.
- A module that was never imported needs nothing. The first import reads the
  file as it is.
- A reloaded module starts again from the top: its globals are reset and any
  code at module level runs again. If another module computed something at
  import from the old code, add `dependents=True` to re-run every module that
  imports it at its top level, directly or through others.
- It does not reload shelves (`hou.shelves.reloadShelfFiles()`), HDAs
  (`hou.hda.reloadFile(path)` or `hou.hda.reloadAllFiles()`), compiled
  extension modules, or the bridge itself (`houdini_bridge.restart()`). The
  bridge opts out with `__no_reload__` in its `__init__.py`; any package can.
- The user has the same thing as the Reload Python button on the DW Bridge
  shelf, for their own edits. It calls `houdini_bridge.reload_python_tool()`,
  which logs the click and runs `DW_pyreload.tool()`. Any shelf tool can call
  `DW_pyreload.tool()` directly.

Plain `importlib.reload()` is not enough, which is why this exists. Tested
in 22.0.508, it refreshed a shelf script's `import mod` and another module's
`mod.f()`, and left these on the old code: `from mod import f` and constants
in other modules, a saved callback function's own body, existing objects,
saved bound methods, subclasses in other modules, and a package's submodules.
Under Houdini's Python (not tried in the application) it also runs a stale
`.pyc` after two same-size edits within one second.

## Exit codes

| Code | Meaning | What to do |
|---|---|---|
| 0 | Ran without error | |
| 1 | The code raised in Houdini (traceback on stdout) or called `sys.exit()` with an error, or the undo was refused | Fix the code. If stderr says "undo entry: yes", part of the edit is in the scene: `--undo JOB` removes it. |
| 2 | Bad arguments, unreadable or empty script, or unknown job | |
| 3 | No Houdini is open with the bridge | Ask the user to start Houdini. |
| 4 | `--session` or `--scene` missing, or no such session; nothing ran | Check the list it prints. If your session is gone, ask the user. |
| 5 | Houdini was busy; the code was withdrawn and will never run | Retry later. Safe to re-send. |
| 6 | Still running | Do not re-send. `--result JOB --wait 60`, or `--cancel JOB` if stuck. |
| 7 | Another scene is open than the one named; nothing ran | Variables may hold deleted nodes. Look at the new scene and make sure it is the right one. |
| 8 | Houdini quit or crashed; the message says whether the code had started | If it had, don't send it again as it is. |
| 9 | The user paused the bridge; nothing ran | Stop and ask the user. |
| 10 | That Houdini is open but not answering; this call did nothing | It is probably cooking. Retry later. |
| 11 | The bridge there is stopped, failed to start, or is an older version; nothing ran | Do what the message says. Usually the user clicks Stop / Start on the DW Bridge shelf. |
| 12 | `hou_send.py` itself failed | If it had named a job, check `--result JOB`. |

Timeouts: `--start-timeout` (default 10 s) is how long to wait for Houdini to
become idle. `--run-timeout` (default 100 s) is how long to wait for the code
to finish. Keep their sum about 10 s under the shell tool's own timeout.

## Rules

- Ask before deleting nodes or starting a render.
- Always save when you have finished editing a scene. Once the whole edit is
  done and checked, send `hou.hipFile.save()` as its own call, confirm
  `hou.hipFile.hasUnsavedChanges()` is False, and tell the user it is saved.
  No need to ask: this is a standing rule, and it replaces the file on disk,
  any other unsaved changes of the user's included. Hence `--backup` before
  the first edit. Do not save if you only looked, or if the edit failed or is
  half done. If the scene has never been saved (`hou.hipFile.isNewFile()`),
  ask for a name and folder instead.
- Never send code that opens a dialog or waits for the user, such as
  `hou.ui.displayMessage`. The call blocks until the user answers.
- Never replace the scene (`hou.hipFile.load`/`clear`) or quit Houdini
  without asking. The session holds the user's unsaved work. Without
  `suppress_save_prompt=True` those calls wait on a dialog; with it, they
  **discard unsaved changes without a word**. So ask first, and use
  `--backup` on that call.
- Never send a long cook through the bridge. It freezes the Houdini UI.
- Don't call `hdefereval` from sent code. It already runs on the main thread.
- Never print or log a session token. Tokens live in the session files.
- Put reusable logic in a Python module that both routes import.
- Start a test Houdini from an empty working folder. Houdini puts that folder
  on `sys.path` and imports some names from it at start-up (`dbg` is one),
  and inside Houdini `sys.executable` is `houdini.exe`, so a script there
  that runs `sys.executable` opens another Houdini, which does the same.

## How it works

- `install.py` writes `houdini_bridge.json` into each Houdini prefs
  `packages` folder. It adds `houdini/` here to the Houdini path. Re-run it
  after installing a new Houdini version or moving this repo.
- Houdini runs `houdini/python3.Xlibs/uiready.py` in graphical sessions only,
  which calls `houdini_bridge.start()`. `HOUDINI_BRIDGE_DISABLE=1` skips it.
  A new Houdini Python version needs a new `python3.Xlibs` folder with a copy
  of `uiready.py`.
- Each session listens on `127.0.0.1` on a port the OS picks and writes
  `%LOCALAPPDATA%\houdini-bridge\sessions\<id>.json` with its port and a
  random token. `hou_send.py` reads that folder, authenticates both ways with
  the token, and deletes files whose Houdini process is gone. A stopped or
  failed bridge leaves a file that says so.
- Network threads never call `hou`. They queue jobs, and one event-loop
  callback on the main thread runs them, one at a time. A job carries the
  time by which it must start; after that the main thread refuses it.
- Each job writes `results\<job>.start.json` before its code runs and
  `<job>.done.json` after. That is how a sender that lost its connection
  finds out what happened.
- Logs are in `logs\<id>.log`. Code is logged before it runs, so the last
  entry shows what took Houdini down. Start-up failures go to
  `startup-errors.log` there; the bridge never writes to Houdini's console.
- Pausing or stopping withdraws every job that has not started. A pause
  survives Stop / Start.
- The DW Bridge shelf (`houdini/toolbar/DW_bridge.shelf`) gives the user
  Pause / Resume, Stop / Start, Backup Scene and Reload Python buttons. A new Houdini
  version needs the tab added once: the + at the end of the shelf tabs,
  Shelves, DW Bridge.
- In Houdini's Python Shell: `import houdini_bridge`, then `status()`,
  `pause()`, `resume()`, `stop()`, `start()`, `restart()`, `backup()`.
- `DW_pyreload.reload()` runs each changed module's source again inside the
  same module object, emptied first, in the order the imports in the new
  source need. It then finds every live function and class the module defined
  (Python's garbage collector knows them, so a callback registered five
  reloads ago still follows), gives the functions the new code, moves
  existing objects to the new class, re-parents subclasses, and repeats every
  `from mod import name` found in other modules' source. A function that
  became another kind of thing hands its calls on to the new one. Classes
  built on Qt keep their objects and bases, with methods updated in place.
- Backups use hscript `mwrite -n`. `hou.hipFile.saveAsBackup()` fails on a
  never-saved scene ("Source .hip file is inaccessible").
- After editing code under `houdini/scripts/python/houdini_bridge/`, send
  `import houdini_bridge; houdini_bridge.restart()`. Variables, the scene id
  and a pause are kept. If the new code fails to load or start, the old
  bridge keeps running. A Houdini started while files are half edited loads
  them as they are, so make bigger changes in a copy.
- A Houdini started with `HOME` set, for example from Git Bash, uses
  `<HOME>\houdiniX.Y` for its preferences. `install.py` covers that folder
  only if it exists.

## Layout

- `hou_send.py`: the sender.
- `install.py`: sets up auto-start.
- `houdini/python3.11libs/uiready.py`, `houdini/python3.13libs/uiready.py`:
  identical start-up hooks for Houdini 20.5/21.0 and 22.0.
- `houdini/scripts/python/houdini_bridge/`: `protocol.py` (shared with the
  sender: framing, handshake, session files), `server.py` (Houdini side) and
  `tools.py` (helpers for sent code and hython, such as `errors()`).
- `houdini/toolbar/DW_bridge.shelf`: the user's control buttons.
- `skills/houdini-bridge/SKILL.md`: the personal Claude Code skill that lets
  sessions in other projects use the bridge. This copy is the source. The
  live one is `~/.claude/skills/houdini-bridge/SKILL.md`; after editing the
  skill here, copy it there. It holds this repo's path, so update that line
  if the repo moves.
- `tests/`: `run_tests.py` and the fake Houdini session it drives.

Run `python tests/run_tests.py` after any change to the bridge. It takes
about a minute. Words after it pick cases by name, such as `undo pause`.

## Real Houdini: confirmed and not

Confirmed in 22.0.508 on 2026-12-29, after the rework that followed an audit:

- Auto-start on a normal launch, two sessions listed with their own ids, and
  code sent to one never reaching the other. With `HOUDINI_BRIDGE_DISABLE=1`
  no session appears.
- Running code, tracebacks, one undo entry per call, no entry for a call that
  changes nothing, and every refusal of `--undo JOB` except "the user did
  something since", which is only tested on the fake.
- The scripts of all three shelf buttons, run outside a job as a click is. A
  call waiting when Pause is clicked never runs. After Stop / Start the old
  scene id is refused.
- Backups of a never-saved scene, of a saved one, and with
  `$HOUDINI_BACKUP_DIR` set to `$HIP/...`. A backup opens and holds the
  unsaved changes. Save As keeps the scene id.
- Replacing the scene from a job (`hou.hipFile.clear`): the old id gives
  exit 7.
- A 25 s wrangle cook, started by a job or by the user: `--list` answers in
  0.2 s and says busy, and a second call gets exit 5 on time. `--cancel`
  takes effect only when the cook returns. An endless Python loop stops in
  under a second.
- Dialogs: jobs don't run while a message box or file chooser is open. They
  wait or get exit 5.
- `restart()` while running, a killed Houdini, and a normal quit.
- VEX `printf` goes to Houdini's console, not back to the sender. The console
  that opens at startup here comes from the user's own shelves ("Cannot
  determine preloaded icons"), also with the bridge disabled.

Confirmed in 22.0.508 on 2026-12-29, for `DW_pyreload`. The first two items
were run before it moved out of this repo, the rest after:

- In a Houdini that loaded scratch copies of the user's pipeline libraries at
  start-up: after edits to five modules, a node callback registered by
  `OnCreated.py` before the edits ran the new code, and still did after four
  more reloads and two bridge `restart()`s. `from X import name` in another
  module, a class saved earlier, and a `QDialog` subclass that was already
  built all followed. A new dialog built from the new code. Reloading all 13
  pipeline modules at once left the pipeline working.
- Event-loop callbacks, a Qt button connected to a method, and `closeEvent`
  ran the new code. A `lambda` connected inside `__init__` did not: it was
  created by code that had already run.
- With `DW_pyreload` loaded from the pipeline library copy: the same edits
  to five modules, sent as `DW_pyreload.reload()`. The callback, the
  `from X import name`, the saved class, the built dialog and a new dialog
  passed again, variables kept between bridge calls pointed at the new
  objects, and `houdini_bridge.server` was refused with the bridge's reason.
- The Reload Python button's script, run as a click is: nothing changed, one
  file changed, a file with a syntax error (nothing reloaded), fixed again,
  and `DW_pyreload.py` itself edited (it reloaded itself and kept what it
  knew). Its message box was seen to open and block jobs, but not read.
- Again after an audit led to a rewrite of its matching rules, with all of the
  above except reading the message box, plus: a class attribute changed from
  `hou.SopNode` to `hou.LopNode` leaves existing nodes working, and two files
  edited together where one starts importing what the other just gained. With
  1879 modules loaded, finding changes took 0.02 s and a reload 0.14 s.

Confirmed in 22.0.508 on 2026-12-29, for the bridge after the same audit:
`--cancel` on a job that holds Python and can't be reached gives exit 6 and
says it is running, and a script that ends with `sys.exit(0)` gives exit 0.

Confirmed in 22.0.508 on 2026-12-30, for Esc: a 28 s wrangle cook started by
a job ended 0.4 s after `--esc`, with `hou.OperationFailed` in the job, and
`--cancel` on the same job ended it in about 2 s. The same cook without Esc
ran its 28 s. Esc sent to an idle Houdini left it working. Not tried: a cook
the user started by hand, and node types other than a wrangle. (The same
day a VDB Reshape SDF cook ran for 15 minutes and stopped when the user
pressed Esc on the keyboard; a posted Esc was not tried on it.)

Not confirmed:

1. Houdini 20.5 and 21.0. `DW_pyreload` passes its tests under their bundled
   Pythons, outside the application. It refuses to load in 19.5.
2. Launching by double-clicking a .hip, and from a shell. A hython launch
   must not appear in `--list`.
3. File > New and File > Open from the menu, instead of from code.
4. Whether any real cook makes a session stop answering (exit 10). The
   wrangle did not.

A viewport capture helper was planned and then dropped at the user's request.
