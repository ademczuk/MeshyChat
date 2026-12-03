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
its exit code as the task's result (tests/test_backup_run_hidden.py). check prints that action,
with the action's position and working directory, for every task it lists. It changes nothing;
apply the action with Set-ScheduledTask, keeping the working directory and any other actions,
after exporting the task (Export-ScheduledTask) so it can be put back.

The wrapper parses the arguments into a list and rebuilds the command line for the child, so
quotes that protect cmd.exe's special characters (& | < > ^) do not survive it, and a run of
spaces or a tab between arguments becomes one space. Task Scheduler expands %VARIABLES% in the
arguments before the wrapper sees them, so a value could bring in any of these. For an action
run by cmd (cmd.exe, or a .cmd or .bat file) whose arguments hold a quote, a %, a tab, a run of
spaces or one of those characters, or whose program path holds one of them, check prints no
action: put that command line in a .cmd file and run the file.

What it can and cannot see. It names only programs it knows are console programs; other
actions on the desktop are counted as unclassified and not listed, so an exit 0 means no
desktop task runs a KNOWN console program, not that no window ever appears. A windowless host
(pythonw.exe, wscript.exe) is not listed even though the script it runs could open a window.
Tasks that run whether the user is logged on or not (S4U, a stored password, a service
account) start in session 0 and show nothing, so they are not listed.

Exit code: 0 nothing listed, 1 at least one listed, 2 the task list could not be read.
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
    "node.exe", "git.exe", "wsl.exe", "uv.exe", "conhost.exe", "cscript.exe", "robocopy.exe",
    "ssh.exe", "scp.exe", "curl.exe", "tar.exe", "reg.exe", "schtasks.exe", "taskkill.exe",
    "xcopy.exe", "npm.exe", "npx.exe", "docker.exe", "rclone.exe", "ffmpeg.exe",
})
CMD_SPECIALS = set('"&|<>^')
# also refused in a cmd action's arguments: % (expanded before the wrapper parses), and tabs
CMD_ARG_REFUSED = CMD_SPECIALS | set("%\t")
CONSOLE_SCRIPTS = (".cmd", ".bat")
# Programs that have no console of their own.
WINDOWLESS_PROGRAMS = frozenset({"pythonw.exe", "pyw.exe", "wscript.exe"})
# Get-ScheduledTask's LogonType: Interactive (3), Group (4) and InteractiveOrPassword (6) run on
# the user's desktop when the user is logged on.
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


def program_name(execute):
    """The lower-case file name of a task action's program, with %VARIABLES% expanded as Task
    Scheduler does (%ComSpec% is cmd.exe) and without quotes."""
    text = ntpath.expandvars((execute or "").strip().strip('"').strip())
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
    if name == "conhost.exe" and args.split()[:1] == ["--headless"]:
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
    # %VAR% is quoted too: Task Scheduler expands it, and the value may hold spaces.
    return '"%s"' % text if ((" " in text or "%" in text) and not text.startswith('"')) else text


def runs_through_cmd(execute):
    name = program_name(execute)
    return name == "cmd.exe" or name.endswith(CONSOLE_SCRIPTS)


def cmd_line_survives_wrapper(execute, arguments):
    """False when cmd would read the rebuilt command line differently (see the module docstring)."""
    args = (arguments or "").strip()
    if CMD_ARG_REFUSED & set(args) or "  " in args:
        return False
    program = ntpath.expandvars((execute or "").strip().strip('"'))
    return not (CMD_SPECIALS & set(program))


def hidden_action(execute, arguments, run_hidden, pythonw):
    """The (Execute, Arguments) that runs the same command through run_hidden.py with no window,
    or None when the command would not survive the wrapper: a cmd action whose arguments hold a
    quote, a %, a tab, a run of spaces or one of cmd's special characters, or whose program path
    holds one of those characters (see the module docstring)."""
    if runs_through_cmd(execute) and not cmd_line_survives_wrapper(execute, arguments):
        return None
    args = "%s %s" % (_quote(run_hidden), _quote(execute.strip()))
    if arguments and arguments.strip():
        args += " " + arguments.strip()
    return pythonw, args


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
    """Desktop task actions whose program is neither a known console program nor windowless."""
    return sum(1 for _t, _i, action in _desktop_actions(tasks, include_disabled)
               if window_reason(action.get("Execute"), action.get("Arguments")) is None
               and program_name(action.get("Execute")) not in WINDOWLESS_PROGRAMS
               and not (program_name(action.get("Execute")) == "conhost.exe"))


def parse_task_list(text):
    """ConvertTo-Json gives one object for one task and a list for more; always return a list."""
    data = json.loads(text) if text and text.strip() else []
    return [data] if isinstance(data, dict) else list(data)


def decode_output(raw):
    """PowerShell's output as text. Strict: a path decoded wrongly would print a wrong fix."""
    return raw.decode("utf-8-sig")


def read_tasks():
    p = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", PS_LIST],
                       capture_output=True, stdin=subprocess.DEVNULL, timeout=120, creationflags=NO_WINDOW)
    if p.returncode != 0:
        err = p.stderr.decode("utf-8", "replace").strip()[:400]
        raise RuntimeError("Get-ScheduledTask failed (rc %s): %s" % (p.returncode, err))
    return parse_task_list(decode_output(p.stdout))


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
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:   # UnicodeDecodeError is a ValueError
        print("could not read the task list: %s" % exc, file=sys.stderr)
        return 2
    run_hidden = a.run_hidden or default_run_hidden()
    pythonw = a.pythonw or default_pythonw()
    rows = []
    for task, index, action in _desktop_actions(tasks, a.include_disabled):
        reason = window_reason(action.get("Execute"), action.get("Arguments"))
        if not reason:
            continue
        fix = hidden_action(action.get("Execute") or "", action.get("Arguments") or "", run_hidden, pythonw)
        rows.append({"task": (task.get("TaskPath") or "\\") + (task.get("TaskName") or ""),
                     "state": task.get("State"), "logon": task.get("LogonType"), "action_index": index,
                     "execute": action.get("Execute"), "arguments": action.get("Arguments"),
                     "working_directory": action.get("WorkingDirectory"), "reason": reason,
                     "hidden_execute": fix[0] if fix else None, "hidden_arguments": fix[1] if fix else None})
    unclassified = count_unclassified(tasks, a.include_disabled)
    if a.json:
        print(json.dumps({"tasks_read": len(tasks), "listed": rows, "unclassified_actions": unclassified}, indent=2))
    else:
        print("%d task(s) read, %d desktop action(s) run a known console program, %d desktop action(s) "
              "unclassified (not listed)" % (len(tasks), len(rows), unclassified))
        for r in rows:
            fix = ("%s %s" % (r["hidden_execute"], r["hidden_arguments"]) if r["hidden_execute"] else
                   "none printed: cmd would read this line differently through the wrapper (quotes, %, & | < > ^,"
                   " tabs or runs of spaces);"
                   " put this command line in a .cmd file and run the file")
            print("\n%s (%s), action %d\n  now:  %s %s\n  why:  %s\n  fix:  %s\n  keep: working directory %s" % (
                r["task"], r["state"], r["action_index"], r["execute"], r["arguments"] or "", r["reason"],
                fix, r["working_directory"] or "(none)"))
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
