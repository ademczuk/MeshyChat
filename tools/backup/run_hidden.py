"""Run a console command with NO window and exit with its exit code. Start it with pythonw.exe.

    pythonw.exe run_hidden.py [--log FILE] PROGRAM [ARG ...]

For a scheduled task that runs as the logged-on user (LogonType Interactive, no stored password):
Task Scheduler starts the action in that user's desktop session, so a console program there
opens a window. Measured on HQB, 2026-09-27, with a throwaway task per arm:
  * powershell.exe (or cmd.exe, or a venv's Scripts\\python.exe) shows a console window;
  * -WindowStyle Hidden still flashes one, because it hides the window after it exists;
  * conhost.exe --headless shows none, but the task's Last Run Result is 0 whatever the command
    returned, which hides the result codes the offsite-copy section tells you to alert on;
  * pythonw.exe plus this file shows none and keeps the command's exit code (3 in, 3 recorded).
pythonw.exe has no console, and the child is started with CREATE_NO_WINDOW, which gives it a
console that has no window; what the child starts in turn shares that hidden console, unless it
asks Windows for a new one of its own (CREATE_NEW_CONSOLE, or cmd's start).

Stopping the task (Stop-ScheduledTask, or its time limit) terminates only this process. So on
Windows the child is put in a job that is killed when this process ends; without it the
measured result was the export server still listening after Stop-ScheduledTask. A venv
launcher child keeps its own job for the interpreter it starts, so that one ends too.

Windows closes that job when this process ends, which as a script is right after the command
does (a program that imports this file and calls main() keeps the job open for as long as it
lives), and closing it ends the processes in the job. A process outside the job is not ended:
one another service starts for the command, one started before the job was in place, or any
process if the job could not be set up (the command still runs then). So do not run a
command through this file whose purpose is to leave a process running after it, such as a
launcher that starts a daemon (pm2 resurrect at logon): that process ends with the command.

The child's stdin is empty and its output is discarded, unless --log FILE is given, in which case
stdout and stderr are appended to FILE. The exit code is the child's; 2 is a usage error here.

On Windows a program gets its arguments as one line of text, and some read that text themselves
(cmd.exe, a .cmd file, wsl.exe, a Cygwin or MSYS shell). Started as a script, this file hands the
command the text after PROGRAM exactly as it was given here, spacing and quotes included. PROGRAM
itself is written again, in quotes: Windows, given a name without quotes that it cannot
find, tries the name joined to the words after it ("C:\\x\\tool next.exe" for C:\\x\\tool next), and
which file that is would depend on the spacing of the arguments. To find the command in its own
command line the wrapper uses the rules Python's start-up used, and checks that what it found
parses to the very arguments Python handed it. When it does not, when PROGRAM's name holds a quote
character, or when main() is called with a list by a program that imports this file, the
arguments are quoted again from the parsed list.

What is kept is the text after PROGRAM, and only when the wrapper takes that way; PROGRAM is
written again either way. The command reads the line by its own rules, which need not be
Python's: a program built on an old C runtime ends a quoted argument at "" where Python reads
one quote, and cmd.exe has rules of its own. Such a program can read other arguments from the
kept text than the list form would have given it.
"""
import contextlib
import os
import subprocess
import sys

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # 0 off Windows, where there is no window


def _end_with_this_process(proc):
    """Put proc in a kill-on-close job whose only handle is ours, so it ends when we do.

    Returns the job handle (keep it referenced) or None when that is not possible, in which case
    the command still runs, only without the tie.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD)]

    class _Extended(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", _Basic), ("IoInfo", ctypes.c_uint64 * 6),
                    ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    job = k.CreateJobObjectW(None, None)
    if not job:
        return None
    info = _Extended()
    info.BasicLimitInformation.LimitFlags = 0x2000             # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):  # 9: extended
        return None
    if not k.AssignProcessToJobObject(job, int(proc._handle)):
        return None
    return job


def _argument_spans(line):
    """(start, end, value) of each argument in a Windows command line, by the C runtime's rules.

    The first one is the program name: a quote switches quoting on or off and nothing escapes it.
    In the others 2n backslashes before a quote give n backslashes and the quote switches quoting,
    2n+1 give n backslashes and a quote character, and inside quotes two quotes give one.
    """
    spans, i, n = [], 0, len(line)
    start, quoted, value = i, False, []
    while i < n and (quoted or line[i] not in " \t"):
        if line[i] == '"':
            quoted = not quoted
        else:
            value.append(line[i])
        i += 1
    spans.append((start, i, "".join(value)))
    while True:
        while i < n and line[i] in " \t":
            i += 1
        if i >= n:
            return spans
        start, quoted, value = i, False, []
        while i < n and (quoted or line[i] not in " \t"):
            slashes = 0
            while i < n and line[i] == "\\":
                slashes, i = slashes + 1, i + 1
            if i < n and line[i] == '"':
                value.append("\\" * (slashes // 2))
                if slashes % 2:
                    value.append('"')
                elif quoted and line[i + 1:i + 2] == '"':
                    value.append('"')
                    i += 1
                else:
                    quoted = not quoted
                i += 1
            else:
                value.append("\\" * slashes)
                if not slashes:
                    value.append(line[i])
                    i += 1
        spans.append((start, i, "".join(value)))


def _text_after_program(command):
    """This process's command line from the end of the command's program name on, unchanged.

    command is the parsed command (program and arguments), the last items of sys.argv. None off
    Windows, and whenever the last arguments of the command line read here do not parse to
    exactly that command: then nothing is known about where the command begins in it.
    """
    if os.name != "nt" or not command:
        return None
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.GetCommandLineW.restype = ctypes.c_wchar_p
    line = kernel32.GetCommandLineW()
    if not line:
        return None
    spans = _argument_spans(line)
    first = len(spans) - len(command)
    if [value for _start, _end, value in spans[first:]] != list(command):
        return None
    return line[spans[first][1]:]


def main(argv, as_script=False):
    log = None
    if argv[:1] == ["--log"]:
        if len(argv) < 2:
            return 2
        log, argv = argv[1], argv[2:]
    if not argv:
        return 2
    with (open(log, "ab") if log is not None else contextlib.nullcontext()) as out:
        sink = subprocess.DEVNULL if out is None else out
        rest = _text_after_program(argv) if as_script else None
        if rest is None or '"' in argv[0]:              # a quote in the name would end the quotes early
            command = argv
        else:
            command = '"%s"%s' % (argv[0], rest)       # in quotes: Windows runs PROGRAM, not PROGRAM plus a word
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=sink,
                                stderr=subprocess.DEVNULL if out is None else subprocess.STDOUT,
                                creationflags=NO_WINDOW)
        job = _end_with_this_process(proc)
        code = proc.wait()
        del job
        if os.name == "nt" and code > 0x7FFFFFFF:
            code -= 0x100000000      # sys.exit takes a signed C long; -2 exits as 0xFFFFFFFE
        return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], as_script=True))
