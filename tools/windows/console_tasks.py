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
check prints an action only where the rebuilt command is the same one:
  * the program is a full path with no %VARIABLE% (Task Scheduler expands those in the task's
    own environment, and a bare name could be found in another folder first, since the wrapper
    searches its own folder and the working directory before System32 and PATH);
  * for a program other than python.exe, powershell.exe and pwsh.exe (which split their command
    line into argv by the C runtime's rules), the arguments rebuild to exactly the same text: no
    quote, %, tab, run of spaces, leading or trailing space, or & | < > ^, since cmd, conhost,
    wsl, Cygwin or MSYS shells and the py launcher can read the command line as text;
  * no quoted * or ?; no blank at the start or end of arguments that hold a quote (inside an
    unclosed quote it is part of an argument, and the wrapper drops it); the wrapped line stays
    under 32,767 characters; the runner is a full path to a 64-bit pythonw.exe; and neither the
    arguments nor the run_hidden.py path hold a % (Task Scheduler would expand it to text check
    has not seen).
Otherwise check prints the reason instead of an action; for a cmd line, put it in a .cmd file
and run the file.

check does not look at whether the program exists (a missing one fails either way, then with
the wrapper's result 1 in place of Task Scheduler's own error), and a script that asks Windows
for its raw command line itself can still see a difference in spacing. check goes by the
program's file name (another program saved as python.exe is treated as Python) and assumes
pythonw.exe starts in the task's own environment (a PYTHONHOME set only there would stop it).

One thing check cannot see: the wrapper ends whatever the command started when the command ends
(the job that lets Stop-ScheduledTask stop everything). A task whose command leaves a process
running, such as a launcher that starts a daemon, must stay as it is.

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
CMD_SPECIALS = set('"&|<>^')
# refused in the arguments of a program that reads its command line as text: cmd's special
# characters, and % (Task Scheduler expands it before the wrapper parses the line)
RAW_ARG_REFUSED = CMD_SPECIALS | {"%"}
# Programs known to split their command line into argv by the C runtime's rules, which
# list2cmdline inverts, and to use only argv: for these the wrapper keeps argv. Every other
# program may read its command line as text (cmd, conhost, wsl, Cygwin and MSYS shells, the py
# launcher forwarding to a shebang), so it gets a fix only when the text comes out identical.
ARGV_PROGRAMS = frozenset({"python.exe", "powershell.exe", "pwsh.exe"})
X64_MACHINES = frozenset({0x8664, 0xAA64})
MAX_COMMAND_LINE = 32767      # CreateProcess refuses a longer command line
WRAP_OVERHEAD = 64            # the quotes and blanks the wrapped line and the rebuilt one add
BLANKS = " \t"          # what Windows splits arguments on; a no-break space is part of an argument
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
    return '"%s"' % text if (" " in text or "\t" in text) else text


def reads_raw_command_line(execute):
    return program_name(execute) not in ARGV_PROGRAMS


def is_full_path(path):
    return bool(re.match(r"^[A-Za-z]:\\", path or "")) or (path or "").startswith("\\\\")


def _units(text):
    """Length as Windows counts it: UTF-16 code units."""
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def no_fix_reason(execute, arguments, run_hidden="", pythonw=""):
    """None when run_hidden.py would run the same command, else why check prints no action."""
    program = (execute or "").strip(BLANKS).strip('"')
    if "%" in program:
        return "the program path holds a %VARIABLE%; give the expanded full path"
    if not is_full_path(program):
        return "the program has no full path, and the wrapper could find another one first; give its full path"
    if CMD_SPECIALS & set(program):
        return "the program path holds a quote or one of & | < > ^"
    args = arguments or ""
    if "%" in args:
        return ("the arguments hold a %; Task Scheduler expands %NAME% to text this check has not seen; "
                "put the command in a script file")
    if '"' in args and ("*" in args or "?" in args):
        return ("a quoted * or ? would reach the program unquoted through the wrapper, and a program "
                "that expands wildcards would expand it; put the command in a script file")
    if '"' in args and args != args.strip(BLANKS):
        return ("the arguments begin or end with a blank and hold a quote; inside an unclosed quote that "
                "blank is part of an argument, and the wrapper drops it")
    if _units(pythonw) + _units(run_hidden) + _units(program) + 2 * _units(args) + WRAP_OVERHEAD > MAX_COMMAND_LINE:
        return ("the wrapped command line could pass Windows' limit of 32,767 characters (the wrapper may "
                "requote the arguments, so they count twice); put the command in a script file")
    if reads_raw_command_line(execute):
        rebuilt = subprocess.list2cmdline(re.split(r"[ \t]+", args.strip(BLANKS))) if args.strip(BLANKS) else ""
        if RAW_ARG_REFUSED & set(args) or rebuilt != args:
            return ("%s may read its command line as text, and the wrapper would rebuild this one differently "
                    "(a quote, %%, & | < > ^, a tab or extra spaces); put it in a .cmd file and run the file"
                    % program_name(execute))
    return None


def hidden_action(execute, arguments, run_hidden, pythonw):
    """The (Execute, Arguments) that runs the same command through run_hidden.py with no window,
    or None when no_fix_reason gives a reason (see the module docstring)."""
    if no_fix_reason(execute, arguments, run_hidden, pythonw):
        return None
    args = "%s %s" % (_quote(run_hidden), _quote((execute or "").strip(BLANKS).strip('"')))
    rest = (arguments or "").strip(BLANKS)
    if rest:
        args += " " + rest
    return pythonw, args


def wrapper_problem(run_hidden):
    """None when run_hidden is a file at a path Task Scheduler leaves as it is, else why check
    prints no fix. Task Scheduler expands %NAME% in the arguments, where this path is printed."""
    if "%" in run_hidden:
        return ("the run_hidden.py path %s holds a %%, which Task Scheduler would expand; give another with "
                "--run-hidden" % run_hidden)
    if not os.path.isfile(run_hidden):
        return "run_hidden.py not found at %s; give it with --run-hidden" % run_hidden
    return None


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
        return "%" not in (execute or "") and (name in WINDOWLESS_PROGRAMS or name == "conhost.exe")
    return sum(1 for _t, _i, action in _desktop_actions(tasks, include_disabled)
               if window_reason(action.get("Execute"), action.get("Arguments")) is None
               and not known_quiet(action.get("Execute")))


IMAGE_I386 = 0x14C


def pe_machine(path):
    """The machine field of a Windows executable's header (0x8664 x64, 0xAA64 ARM64, 0x14C
    32-bit x86), or None when the file cannot be read as one."""
    try:
        with open(path, "rb") as f:
            head = f.read(4096)
    except OSError:
        return None
    if head[:2] != b"MZ" or len(head) < 0x40:
        return None
    pe = int.from_bytes(head[0x3C:0x40], "little")
    if head[pe:pe + 4] != b"PE\0\0":
        return None
    return int.from_bytes(head[pe + 4:pe + 6], "little")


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
    exe = getattr(sys, "_base_executable", None) or sys.executable   # a venv launcher starts the base
    return os.path.join(os.path.dirname(exe), "pythonw.exe")


def runner_problem(pythonw):
    """None when pythonw is a readable 64-bit pythonw.exe, else why check prints no fix.

    A 32-bit pythonw sees C:\\Windows\\System32 as SysWOW64, so the command would run the 32-bit
    copy of a system program and see the 32-bit registry view; a %VARIABLE% would be expanded
    by Task Scheduler to a file this check has not read; any other program may have a console."""
    if program_name(pythonw) != "pythonw.exe" or "%" in (pythonw or "") or not is_full_path(pythonw):
        return "the runner %s is not a full plain path to pythonw.exe; give one with --pythonw" % pythonw
    machine = pe_machine(pythonw)
    if machine not in X64_MACHINES:
        return ("the runner %s is %s; give a 64-bit pythonw.exe with --pythonw"
                % (pythonw, "32-bit" if machine == IMAGE_I386 else "not readable as a 64-bit program"))
    return None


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
    run_hidden = os.path.abspath(a.run_hidden or default_run_hidden())   # the task's directory is not ours
    pythonw = a.pythonw or default_pythonw()
    withheld = runner_problem(pythonw) or wrapper_problem(run_hidden)
    rows = []
    for task, index, action in _desktop_actions(tasks, a.include_disabled):
        reason = window_reason(action.get("Execute"), action.get("Arguments"))
        if not reason:
            continue
        if str(task.get("LogonType")) in ("6", "InteractiveOrPassword"):
            reason += " (this task also runs with no window while the user is logged off)"
        fix = None if withheld else hidden_action(action.get("Execute") or "", action.get("Arguments") or "",
                                                  run_hidden, pythonw)
        rows.append({"task": (task.get("TaskPath") or "\\") + (task.get("TaskName") or ""),
                     "state": task.get("State"), "logon": task.get("LogonType"), "action_index": index,
                     "execute": action.get("Execute"), "arguments": action.get("Arguments"),
                     "working_directory": action.get("WorkingDirectory"), "reason": reason,
                     "hidden_execute": fix[0] if fix else None, "hidden_arguments": fix[1] if fix else None,
                     "no_fix_reason": withheld or no_fix_reason(action.get("Execute"), action.get("Arguments"),
                                                                run_hidden, pythonw)})
    unclassified = count_unclassified(tasks, a.include_disabled)
    if a.json:
        print(json.dumps({"tasks_read": len(tasks), "listed": rows, "unclassified_actions": unclassified}, indent=2))
    else:
        print("%d task(s) read, %d desktop action(s) run a known console program, %d desktop action(s) "
              "unclassified (not listed)" % (len(tasks), len(rows), unclassified))
        for r in rows:
            fix = ("%s %s" % (r["hidden_execute"], r["hidden_arguments"]) if r["hidden_execute"] else
                   "none printed: " + r["no_fix_reason"])
            print("\n%s (%s), action %d\n  now:  %s %s\n  why:  %s\n  fix:  %s\n  keep: working directory %s" % (
                r["task"], r["state"], r["action_index"], r["execute"], r["arguments"] or "", r["reason"],
                fix, r["working_directory"] or "(none)"))
        if any(r["hidden_execute"] for r in rows):
            print("\nA fix ends whatever the command started when the command ends. Do not apply one to a task "
                  "whose command leaves a process running, such as a launcher that starts a daemon.")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
