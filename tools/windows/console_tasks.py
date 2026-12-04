"""Find Windows scheduled tasks that open a console window on the logged-on user's desktop.

    python -m tools.windows.console_tasks check [--json] [--include-disabled]

A task that runs as the logged-on user (logon type Interactive) starts its action on that user's
desktop. If the action is a console program, Windows gives it a new, visible console window, and
that window takes the keyboard and mouse focus while the command runs:
  * a .cmd or .bat file, or cmd.exe, opens a blank cmd window when the script redirects its output;
  * python.exe (a venv's Scripts\\python.exe too) opens a Python console;
  * powershell.exe and pwsh.exe open one even with -WindowStyle Hidden, because the window is
    hidden only after it exists, so it still flashes and takes the focus.
macOS and Linux schedulers have no such window, which is why this shows up on Windows only.

The fix keeps the command as it is and changes only how it starts:

    Execute:   <python dir>\\pythonw.exe
    Arguments: "<repo>\\tools\\backup\\run_hidden.py" "<the old Execute, full path>" <the old Arguments>

pythonw.exe has no console, and run_hidden.py starts the command with CREATE_NO_WINDOW and keeps
its exit code as the task's result (tests/test_backup_run_hidden.py). check lists the tasks, with
each action's position and working directory. It changes nothing and prints no new action: write
the action by hand as the README describes, after exporting the task (Export-ScheduledTask) so it
can be put back, and run the task once. Two things to know when you do:
  * the wrapper hands the command the text of its arguments as it was given, spacing and quotes
    included, and writes the program name again in quotes; if it cannot find the command in its
    own command line, or the program name holds a quote character, it quotes the arguments
    again from the parsed list, which a program that reads its command line as text (cmd, a
    .cmd file, wsl, a Cygwin or MSYS shell) can see;
  * the wrapper puts the command in a job that Windows closes when the wrapper process ends,
    and closing it ends the processes in that job, so a task whose command is meant to leave
    a process running, such as a launcher that starts a daemon, must stay as it is. A process
    outside the job is not ended: one another service starts for the command, one started
    before the job was in place, or any process if Windows refused the job.

What it can and cannot see. It names only programs it knows are console programs; other
actions on the desktop are counted as unclassified and not listed, so an exit 0 means no
desktop task runs a KNOWN console program, not that no window ever appears. A windowless host
(pythonw.exe, wscript.exe) is not listed even though the script it runs could open a window.
Tasks that run whether the user is logged on or not (S4U, a stored password, a service
account) start in session 0 and show nothing, so they are not listed. A program path with a
%VARIABLE% is read with the variables of the account that runs check, which may not be the
task's; the reason then says so. check does not read conhost.exe's options, so it lists a
conhost action even when --headless gives it no window, with a reason that says so.

Exit code: 0 nothing listed, 1 at least one listed, 2 the task list could not be read.
"""
import argparse
import json
import ntpath
import os
import re
import subprocess
import sys

# Programs that get a console, and so a window, when started from a desktop task.
CONSOLE_PROGRAMS = frozenset({
    "cmd.exe", "python.exe", "py.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe",
    "node.exe", "git.exe", "wsl.exe", "uv.exe", "conhost.exe", "cscript.exe", "robocopy.exe",
    "ssh.exe", "scp.exe", "curl.exe", "tar.exe", "reg.exe", "schtasks.exe", "taskkill.exe",
    "xcopy.exe", "npm.exe", "npx.exe", "docker.exe", "rclone.exe", "ffmpeg.exe",
})
CONSOLE_SCRIPTS = (".cmd", ".bat")
# Programs that have no console of their own.
WINDOWLESS_PROGRAMS = frozenset({"pythonw.exe", "pyw.exe", "wscript.exe"})
# Get-ScheduledTask's LogonType: Interactive (3), Group (4) and InteractiveOrPassword (6) run on
# the user's desktop when the user is logged on. A type 6 task that starts while the user is
# logged off runs in session 0, so listing type 6 can over-report; it never under-reports.
DESKTOP_LOGON_TYPES = frozenset({3, 4, 6, "Interactive", "Group", "InteractiveOrPassword"})
DISABLED_STATES = frozenset({1, "Disabled"})
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PS_LIST = (
    "$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
    "Get-ScheduledTask | ForEach-Object { [pscustomobject]@{ "
    "TaskPath=$_.TaskPath; TaskName=$_.TaskName; State=[string]$_.State; "
    "LogonType=[string]$_.Principal.LogonType; UserId=$_.Principal.UserId; "
    "Actions=@($_.Actions | ForEach-Object { [pscustomobject]@{ "
    "Execute=$_.Execute; Arguments=$_.Arguments; WorkingDirectory=$_.WorkingDirectory } }) } } "
    "| ConvertTo-Json -Depth 4 -Compress"
)


def _expand_percent(text):
    """%NAME% replaced from the environment, as Task Scheduler does; a $NAME is left as it is."""
    return re.sub(r"%([^%]+)%", lambda m: os.environ.get(m.group(1), m.group(0)), text)


def program_name(execute):
    """The lower-case file name of a task action's program, with %VARIABLES% expanded as Task
    Scheduler does (%ComSpec% is cmd.exe) and without quotes."""
    text = _expand_percent((execute or "").strip().strip('"').strip()).strip().strip('"').strip()   # a value can bring quotes
    name = ntpath.basename(text.replace("/", "\\")).lower()
    if name and "." not in name:
        name += ".exe"       # "cmd", "pythonw" and "python" are found on PATH as .exe
    return name


def _program_reason(execute, arguments=""):
    """Why this action opens a console window on the desktop, or None when it does not.

    Only programs known to be console programs are named; any other program (a GUI program, or
    one this list does not know) gives None, so a None is not a proof that nothing appears.
    """
    name = program_name(execute)
    args = (arguments or "").lower()
    if name in WINDOWLESS_PROGRAMS:
        return None
    if name.endswith(CONSOLE_SCRIPTS):
        return "a %s script runs in a new cmd window" % name.rsplit(".", 1)[1]
    if name == "conhost.exe":
        return "conhost.exe opens a console window unless it is started with --headless, which this check does not read"
    if name in ("powershell.exe", "pwsh.exe") and "-windowstyle hidden" in " ".join(args.split()):
        return "%s opens a console first; -WindowStyle Hidden hides it only after it has flashed" % name
    if name in CONSOLE_PROGRAMS:
        return "%s is a console program and gets a new console window" % name
    return None


def window_reason(execute, arguments=""):
    """_program_reason, with a note when the program's name came from a %VARIABLE%: it is expanded
    with this process's variables, and the task's account may hold another value."""
    reason = _program_reason(execute, arguments)
    if reason and "%" in (execute or ""):
        reason += " (its %VARIABLE% was read in this check's environment, which may not be the task's)"
    return reason


def runs_on_desktop(task):
    logon = task.get("LogonType")
    if isinstance(logon, str) and logon.isdigit():
        logon = int(logon)
    return logon in DESKTOP_LOGON_TYPES


def _desktop_actions(tasks, include_disabled):
    for task in tasks:
        if not include_disabled and task.get("State") in DISABLED_STATES:
            continue
        if not runs_on_desktop(task):
            continue
        actions = task.get("Actions") or []
        if isinstance(actions, dict):
            actions = [actions]
        for position, action in enumerate(actions):
            if not action.get("Execute"):
                continue          # a COM handler action: no program, no console
            yield task, position, action


def find_offenders(tasks, include_disabled=False):
    """[(task, action, reason)] for every desktop task action that runs a known console program."""
    return [(task, action, reason) for task, _i, action in _desktop_actions(tasks, include_disabled)
            for reason in [window_reason(action.get("Execute"), action.get("Arguments"))] if reason]


def count_unclassified(tasks, include_disabled=False):
    """Desktop task actions whose program is neither a known console program nor windowless.

    A program path with a %VARIABLE% is expanded here in this process's environment, which may
    not be the task's, so it is never taken as windowless: it counts as unclassified instead."""
    def known_quiet(execute):
        name = program_name(execute)
        return "%" not in (execute or "") and name in WINDOWLESS_PROGRAMS
    return sum(1 for _t, _i, action in _desktop_actions(tasks, include_disabled)
               if window_reason(action.get("Execute"), action.get("Arguments")) is None
               and not known_quiet(action.get("Execute")))


def parse_task_list(text):
    """ConvertTo-Json gives one object for one task and a list for more; always return a list."""
    data = json.loads(text) if text and text.strip() else []
    return [data] if isinstance(data, dict) else list(data)


def decode_output(raw):
    """PowerShell's output as text. Strict: a path decoded wrongly would list a wrong program."""
    return raw.decode("utf-8-sig")


def powershell_path():
    """Windows PowerShell in the system directory, by full path: a bare name could be another file
    in the folder check is run from."""
    system = ""
    if os.name == "nt":
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260):
            system = buf.value
    return ntpath.join(system or "C:\\Windows\\System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def read_tasks():
    p = subprocess.run([powershell_path(), "-NoProfile", "-NonInteractive", "-Command", PS_LIST],
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=120, creationflags=NO_WINDOW)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip()[:400]
        raise RuntimeError("Get-ScheduledTask failed (rc %s): %s" % (p.returncode, err))
    return parse_task_list(decode_output(p.stdout))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.windows.console_tasks", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="list desktop tasks whose action opens a console window")
    c.add_argument("--json", action="store_true", help="print the list as JSON")
    c.add_argument("--include-disabled", action="store_true", help="list disabled tasks too")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")   # a task name the output encoding lacks is escaped
    if os.name != "nt":
        print("not Windows: scheduled tasks here open no console window", file=sys.stderr)
        return 0
    try:
        tasks = read_tasks()
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:   # UnicodeDecodeError is a ValueError
        print("could not read the task list: %s" % exc, file=sys.stderr)
        return 2
    rows = []
    for task, index, action in _desktop_actions(tasks, a.include_disabled):
        reason = window_reason(action.get("Execute"), action.get("Arguments"))
        if not reason:
            continue
        if str(task.get("LogonType")) in ("6", "InteractiveOrPassword"):
            reason += " (this task also runs with no window while the user is logged off)"
        rows.append({"task": (task.get("TaskPath") or "\\") + (task.get("TaskName") or ""),
                     "state": task.get("State"), "logon": task.get("LogonType"), "action_index": index,
                     "execute": action.get("Execute"), "arguments": action.get("Arguments"),
                     "working_directory": action.get("WorkingDirectory"), "reason": reason})
    unclassified = count_unclassified(tasks, a.include_disabled)
    if a.json:
        print(json.dumps({"tasks_read": len(tasks), "listed": rows, "unclassified_actions": unclassified}, indent=2))
    else:
        print("%d task(s) read, %d desktop action(s) run a known console program, %d desktop action(s) "
              "unclassified (not listed)" % (len(tasks), len(rows), unclassified))
        for r in rows:
            print("\n%s (%s), action %d\n  runs: %s %s\n  why:  %s\n  working directory: %s" % (
                r["task"], r["state"], r["action_index"], r["execute"], r["arguments"] or "", r["reason"],
                r["working_directory"] or "(none)"))
        if rows:
            print("\ncheck prints no new action. To run one of these with no window, write the action by hand as "
                  "the README section \"On Windows: scheduled jobs without a console window\" describes, and run "
                  "the task once.")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
