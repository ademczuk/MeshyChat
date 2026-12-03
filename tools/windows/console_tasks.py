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
    Arguments: "<repo>\\tools\\backup\\run_hidden.py" <the old Execute> <the old Arguments>

pythonw.exe has no console, and run_hidden.py starts the command with CREATE_NO_WINDOW and keeps
its exit code as the task's result (tests/test_backup_run_hidden.py). check prints that action
for every task it lists. It changes nothing; apply the action with Set-ScheduledTask after
exporting the task (Export-ScheduledTask) so it can be put back.

Exit code: 0 no such task, 1 at least one listed, 2 the task list could not be read.
Tasks running as a service account, with a stored password (S4U or Password) or as SYSTEM
start in session 0 and show nothing, so they are not listed.
"""
import argparse
import json
import ntpath
import os
import subprocess
import sys

# Programs that get a console, and so a window, when started from a desktop task.
CONSOLE_PROGRAMS = frozenset({
    "cmd.exe", "python.exe", "py.exe", "powershell.exe", "pwsh.exe", "bash.exe", "sh.exe",
    "node.exe", "git.exe", "wsl.exe", "uv.exe", "conhost.exe",
})
CONSOLE_SCRIPTS = (".cmd", ".bat")
# Programs that have no console of their own.
WINDOWLESS_PROGRAMS = frozenset({"pythonw.exe", "pyw.exe", "wscript.exe"})
# Get-ScheduledTask's LogonType: Interactive (3), Group (4) and InteractiveOrPassword (6) run on
# the user's desktop when the user is logged on.
DESKTOP_LOGON_TYPES = frozenset({3, 4, 6, "Interactive", "Group", "InteractiveOrPassword"})
DISABLED_STATES = frozenset({1, "Disabled"})
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

PS_LIST = (
    "$ErrorActionPreference='Stop'; "
    "Get-ScheduledTask | ForEach-Object { [pscustomobject]@{ "
    "TaskPath=$_.TaskPath; TaskName=$_.TaskName; State=[string]$_.State; "
    "LogonType=[string]$_.Principal.LogonType; UserId=$_.Principal.UserId; "
    "Actions=@($_.Actions | Where-Object { $_.Execute } | ForEach-Object { [pscustomobject]@{ "
    "Execute=$_.Execute; Arguments=$_.Arguments; WorkingDirectory=$_.WorkingDirectory } }) } } "
    "| ConvertTo-Json -Depth 4 -Compress"
)


def program_name(execute):
    """The lower-case file name of a task action's program, without quotes or environment syntax."""
    text = (execute or "").strip().strip('"').strip()
    name = ntpath.basename(text.replace("/", "\\")).lower()
    if name and "." not in name:
        name += ".exe"       # "cmd", "pythonw" and "python" are found on PATH as .exe
    return name


def window_reason(execute, arguments=""):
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
    if name == "conhost.exe" and "--headless" in args:
        return None
    if name in ("powershell.exe", "pwsh.exe") and "-windowstyle hidden" in " ".join(args.split()):
        return "%s opens a console first; -WindowStyle Hidden hides it only after it has flashed" % name
    if name in CONSOLE_PROGRAMS:
        return "%s is a console program and gets a new console window" % name
    return None


def runs_on_desktop(task):
    logon = task.get("LogonType")
    if isinstance(logon, str) and logon.isdigit():
        logon = int(logon)
    return logon in DESKTOP_LOGON_TYPES


def _quote(text):
    return '"%s"' % text if (" " in text and not text.startswith('"')) else text


def hidden_action(execute, arguments, run_hidden, pythonw):
    """The (Execute, Arguments) that runs the same command through run_hidden.py with no window."""
    args = "%s %s" % (_quote(run_hidden), _quote(execute.strip()))
    if arguments and arguments.strip():
        args += " " + arguments.strip()
    return pythonw, args


def find_offenders(tasks, include_disabled=False):
    """[(task, action, reason)] for every desktop task action that opens a console window."""
    found = []
    for task in tasks:
        if not include_disabled and task.get("State") in DISABLED_STATES:
            continue
        if not runs_on_desktop(task):
            continue
        actions = task.get("Actions") or []
        if isinstance(actions, dict):
            actions = [actions]
        for action in actions:
            reason = window_reason(action.get("Execute"), action.get("Arguments"))
            if reason:
                found.append((task, action, reason))
    return found


def parse_task_list(text):
    """ConvertTo-Json gives one object for one task and a list for more; always return a list."""
    data = json.loads(text) if text and text.strip() else []
    return [data] if isinstance(data, dict) else list(data)


def read_tasks():
    p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PS_LIST],
                       capture_output=True, text=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL, timeout=120, creationflags=NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError("Get-ScheduledTask failed (rc %s): %s" % (p.returncode, p.stderr.strip()[:400]))
    return parse_task_list(p.stdout)


def default_run_hidden():
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backup", "run_hidden.py")


def default_pythonw():
    exe = sys.executable
    if getattr(sys, "_base_executable", None):
        exe = sys._base_executable        # a venv's launcher would start the base python anyway
    folder, name = os.path.split(exe)
    return os.path.join(folder, "pythonw.exe") if name.lower().startswith("python") else exe


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.windows.console_tasks", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="list desktop tasks whose action opens a console window")
    c.add_argument("--json", action="store_true", help="print the list as JSON")
    c.add_argument("--include-disabled", action="store_true", help="list disabled tasks too")
    c.add_argument("--run-hidden", default=None, help="run_hidden.py path for the suggested action")
    c.add_argument("--pythonw", default=None, help="pythonw.exe path for the suggested action")
    a = ap.parse_args(argv)
    if os.name != "nt":
        print("not Windows: scheduled tasks here open no console window", file=sys.stderr)
        return 0
    try:
        tasks = read_tasks()
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("could not read the task list: %s" % exc, file=sys.stderr)
        return 2
    run_hidden = a.run_hidden or default_run_hidden()
    pythonw = a.pythonw or default_pythonw()
    rows = []
    for task, action, reason in find_offenders(tasks, a.include_disabled):
        new_exe, new_args = hidden_action(action.get("Execute") or "", action.get("Arguments") or "", run_hidden, pythonw)
        rows.append({"task": (task.get("TaskPath") or "\\") + (task.get("TaskName") or ""),
                     "state": task.get("State"), "logon": task.get("LogonType"),
                     "execute": action.get("Execute"), "arguments": action.get("Arguments"),
                     "reason": reason, "hidden_execute": new_exe, "hidden_arguments": new_args})
    if a.json:
        print(json.dumps({"tasks_read": len(tasks), "listed": rows}, indent=2))
    else:
        print("%d task(s) read, %d action(s) open a console window" % (len(tasks), len(rows)))
        for r in rows:
            print("\n%s (%s)\n  now:  %s %s\n  why:  %s\n  fix:  %s %s" % (
                r["task"], r["state"], r["execute"], r["arguments"] or "", r["reason"],
                r["hidden_execute"], r["hidden_arguments"]))
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
