---
name: houdini-bridge
description: Run Python inside the user's live, open Houdini session through their local bridge. Use this whenever a task involves the Houdini scene they currently have open - looking at or changing nodes, parameters, wiring, VEX in wrangles, or the .hip file - or when they say things like "in Houdini", "my scene", "the open hip", "look at this node", even if they never mention a bridge. Also use it right after you edit any Python file that Houdini loads (pipeline modules, shelf or menu code), to make the open session run the new code without a restart, and to decide between the live session and a separate hython process for cooks, caches and batch jobs.
---

# Houdini bridge

The user has a bridge that runs Python inside a live graphical Houdini
session. It starts by itself whenever they launch Houdini 20.5 or newer. You
drive it with one script:

    python "<path to your houdini-bridge clone>/hou_send.py"

Below, `hou_send` means that command. In your installed copy of this skill,
replace the path above with the real one. If the path does not exist, ask the
user where the houdini-bridge repo is rather than searching the disk.

This file covers ordinary inspecting and editing. The repo's `CLAUDE.md`, in
the same folder, is the full reference. Read it when you need something not
covered here (other flags, timeouts, how the bridge works) or before changing
the bridge itself, and trust it over this file if the two disagree.

## The session is the user's, with unsaved work in it

You are sharing one Houdini process with an artist. That is why most of what
follows is about not surprising them.

## Basic use

1. `hou_send --list` shows every open Houdini: session id, scene id, state,
   running job, PID, version, hip file. Start here, and check that the hip
   file is the one the user means.
2. Send code with both ids, from a file or on stdin. `hou` is already
   defined, variables persist between calls, and only what you `print` comes
   back:

       hou_send --session ID --scene SCENE script.py
       echo 'print(hou.node("/obj").children())' | hou_send --session ID --scene SCENE

   For anything longer than a line, or with non-ASCII characters, write a
   script file outside the user's project and pass its path. PowerShell can
   corrupt non-ASCII text when piping.
3. Read stderr too. It names the job id, then the session, hip file and scene
   that ran it, and whether the call left an undo entry. Keep the job id: you
   need it for `--undo`, `--result` and `--cancel`.

## The right session and scene

Both ids are required on every call, because an edit in the wrong scene is
the worst outcome this tool has. If one is refused, do not just swap in
another that works. Look at the hip file in the message; if it is not clearly
the one the user means, ask them.

- Two sessions look alike: `hou_send --ping --session ID` flashes a message
  in that window's status bar. Ask the user which one lit up.
- None open (exit 3): ask the user to start Houdini. Do not start it yourself.

## Editing

- Look before you change anything: send a read-only call to see what is
  there. Houdini silently renames a new node whose name is taken
  (`geo1` becomes `geo2`), so check first when the user asked for a name.
- On your first edit in a conversation, and before anything hard to undo,
  add `--backup`. It saves a timestamped copy of the scene, unsaved changes
  included, and prints the path: a `backup` folder beside the hip file, or
  `%LOCALAPPDATA%\houdini-bridge\backups` for a scene that has never been
  saved. A never-saved scene still shows a full path ending in
  `untitled.hip` in `--list`.
- Add `--label "short description"` to every edit. It becomes the undo entry
  the user sees. One call is one undo step.
- After an edit, check it did not break a node. Setting a parameter succeeds
  in Python even when the node then errors:

      from houdini_bridge import tools
      tools.errors("/obj/geo1")

  It prints one line per problem, or a line saying there are none, so you
  don't need to print its return value. It reads each node's last cook and
  cooks nothing itself, so a node that has not cooked since your edit
  reports nothing: a clean result on brand-new nodes proves little. If the
  node is cheap, cook it first (`node.cook(force=True)` raises on failure).
  Don't force a heavy cook just to check.
- When you build a subnet with Output nodes in it, which is nearly every
  subnet, set each node's Output Index and then lock that parameter:
  `node.parm("outputidx").lock(True)`.
- Check your work by reading the data: sizes, topology, normals, UVs, node
  errors, extreme parameter values. Don't render, capture the viewport or
  draw the geometry yourself to see how it looks. The user has the viewport
  open and can look with no effort, so finish by saying in a line what is
  worth a look, such as proportions or shading.
- Always save when you have finished editing a scene. Once the whole edit is
  done and checked, send `hou.hipFile.save()` as its own call, confirm
  `hou.hipFile.hasUnsavedChanges()` is False, and tell the user it is saved.
  No need to ask: this is a standing rule, and it replaces the file on disk,
  any other unsaved changes of the user's included. Hence `--backup` before
  the first edit. Do not save if you only looked, or if the edit failed or is
  half done. If the scene has never been saved (`hou.hipFile.isNewFile()`),
  ask for a name and folder instead.
- To take back a call, `hou_send --session ID --undo JOB`, only when its
  stderr said "undo entry: yes". It refuses if anything happened in Houdini
  since, so it cannot undo the user's work. If it refuses, don't work around
  it: tell the user. Sent code cannot call `hou.undos.performUndo()`.

## After you edit a Python file that Houdini uses

A running Houdini keeps the modules it imported, so your edit does nothing
there until you reload it. Don't tell the user to restart Houdini, and don't
use `importlib.reload`: it leaves callbacks, `from x import y` names and
existing objects on the old code. Send this to each open session that should
run the new code:

    import DW_pyreload
    DW_pyreload.reload()

- `DW_pyreload` is a module in the user's pipeline library, not part of the
  bridge. A Houdini started from the job launcher has it on its path. If the
  import fails, load it by file path first, and then call it the same way:

      import importlib.util, sys
      spec = importlib.util.spec_from_file_location("DW_pyreload", r"<path to the pipeline library>/scripts/python/DW_pyreload.py")
      sys.modules["DW_pyreload"] = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(sys.modules["DW_pyreload"])

  If that file does not exist, ask the user where `DW_pyreload.py` is. If they
  don't have it, a restart of Houdini is the way to pick up the edit.
- It reloads every loaded module whose file changed and prints which.
  `DW_pyreload.changed()` only lists them. `DW_pyreload.reload("DW_SaveLoad")`
  or a file path reloads one.
- If a file has an error the call fails (exit 1, `ReloadError`) and every
  module is as it was. Fix the file the message names and send it again.
- Read what it prints. `NOTE` lines name what stayed on the old code, or a
  module that was skipped because a thread was running it. A
  `REOPEN` line means a window made before the reload is still alive: tell
  the user to close and reopen it. "is NOT the file this session loaded"
  means you edited a different copy than the one this Houdini imported:
  tell the user rather than guessing which copy they want.
- The reloaded module starts again from the top, so its globals are reset.
  If another module worked something out at import from the old code, use
  `DW_pyreload.reload(dependents=True)`. A constant you copied into a variable
  here with `from mod import NAME` stays old: import it again.
- A module Houdini has not imported yet needs nothing.
- Not covered: shelf files (`hou.shelves.reloadShelfFiles()`), HDAs
  (`hou.hda.reloadFile(path)`), and the bridge's own code
  (`houdini_bridge.restart()`).

## When a call does not return 0

| Exit | Meaning | Do |
|---|---|---|
| 1 | Your code raised, or called `sys.exit()` with an error; traceback on stdout | Fix it. If stderr says "undo entry: yes", part of the edit is in the scene; `--undo JOB` removes it. |
| 2 | Bad arguments, empty script or unknown job | Read the message. |
| 4 | An id is missing, or that session is gone; nothing ran | See above. Ask the user if your session is gone. |
| 5 | Houdini was busy; the code was withdrawn and will never run | Safe to send again later. |
| 6 | Still running | Do not send it again. `--result JOB --wait 60`, or `--cancel JOB` if it is stuck. `--cancel` stops Python code at once, and after a second it presses Esc in that Houdini, which stops a cook. |
| 7 | Another scene is open now; nothing ran | Your variables may point at deleted nodes. Make sure this is the scene the user means, and look again before you edit. |
| 8 | Houdini quit or crashed | The message says whether your code had started. If it had, tell the user and don't re-send it. |
| 9 | The user paused the bridge | Stop and ask them. |
| 10 | Houdini is open but not answering; this call did nothing | Probably cooking. Try later. |
| 11 | The bridge there is stopped, failed to start, or is an older version | Do what the message says. Usually the user clicks Stop / Start on the DW Bridge shelf. |

If your shell killed the call, `hou_send --jobs` lists recent jobs, and
`--result JOB` shows what became of one.

## Things that would hurt the user

- Ask before deleting nodes or starting a render.
- Do not replace the scene (`hou.hipFile.load` or `clear`) or quit Houdini
  without asking. Their unsaved work is in that process. By default those
  calls hang on a save prompt, and `suppress_save_prompt=True` silently
  discards the unsaved work, so ask first and pass `--backup`.
- Do not send code that opens a dialog or waits for input, such as
  `hou.ui.displayMessage`. The call hangs until the user answers.
- Do not send long cooks, sims or caches. They freeze the user's UI. Run
  those in a separate `hython` process instead; note that each hython uses a
  licence seat and cannot see unsaved changes in the live session.
- If a cook freezes Houdini anyway, stop it: `--cancel JOB` when your job
  is still running, or `--esc --session ID` when the job has ended and a
  node you changed is cooking for the viewport. Both press Esc in that
  Houdini. Don't send `--esc` to a session that is not busy: its interface
  gets the keypress. When you can't tell how long a new network takes, time
  it in hython on a `--backup` copy first.

## What the user sees

They have a DW Bridge shelf in Houdini with Pause / Resume, Stop / Start,
Backup Scene and Reload Python buttons, and a log of everything you ran under
`%LOCALAPPDATA%\houdini-bridge\logs`.
