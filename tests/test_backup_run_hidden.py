"""tools/backup/run_hidden.py: a scheduled task's command runs with no window and keeps its exit code.

Why it exists is in the file's docstring. What this proves:
  * the command's exit code comes back unchanged (3, and 0 as the control), because the README
    tells the operator to alert on the task's Last Run Result;
  * no command, or --log with no file, is a usage error (2), not a silent success;
  * --log appends stdout and stderr, across runs;
  * on Windows, with the wrapper started by pythonw.exe (no console of its own, as from Task
    Scheduler), the command's console has NO window. Without CREATE_NO_WINDOW the
    same command gets a new, visible console there, which is the flash this file exists to stop;
    that direction was proved once by hand (it opens a window, so it is not run here);
  * on Windows, started as a script, the wrapper gives the command the text after the program name
    exactly as it got it (a cmd.exe line with nested quotes runs as written); when the end of its
    own command line does not parse to the command's arguments, it quotes them again from the list;
  * on Windows, killing the wrapper ends the command, as Stop-ScheduledTask does to the task:
    the command is alive before the kill (the control) and gone within seconds after it. The
    command here is sys.executable, a venv launcher under the repo's venv, and the pid it
    reports is the interpreter the launcher started, so the nested case is the one checked.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUN_HIDDEN = str(ROOT / "tools" / "backup" / "run_hidden.py")
# Every process a test starts gets a console with no window: under a runner that has no console
# of its own (pythonw -m pytest) each would otherwise open one on the desktop.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _system_cmd():
    """cmd.exe in the system directory, by full path: a bare name could be another file in the
    folder the tests are run from."""
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.kernel32.GetSystemDirectoryW(buf, 260)
    return os.path.join(buf.value, "cmd.exe")


def _wrap(*args: str, **kw) -> subprocess.CompletedProcess:
    kw.setdefault("creationflags", NO_WINDOW)
    return subprocess.run([sys.executable, RUN_HIDDEN, *args], capture_output=True, text=True,
                          timeout=120, **kw)


def test_exit_code_passes_through():
    assert _wrap(sys.executable, "-c", "raise SystemExit(3)").returncode == 3
    assert _wrap(sys.executable, "-c", "pass").returncode == 0          # control


def test_usage_errors_are_not_success():
    assert _wrap().returncode == 2
    assert _wrap("--log").returncode == 2
    assert _wrap("--log", "x.log").returncode == 2


def test_log_appends_stdout_and_stderr(tmp_path):
    log = tmp_path / "run.log"
    code = "import sys; print('out-line'); print('err-line', file=sys.stderr)"
    for _ in range(2):
        assert _wrap("--log", str(log), sys.executable, "-c", code).returncode == 0
    text = log.read_text()
    assert text.count("out-line") == 2 and text.count("err-line") == 2


@pytest.mark.skipif(os.name != "nt", reason="console windows are a Windows property")
def test_command_gets_no_console_window_even_from_a_consoleless_parent(tmp_path):
    report = tmp_path / "hwnd.txt"
    child = ("import ctypes, sys; open(sys.argv[1], 'w').write("
             "str(ctypes.windll.kernel32.GetConsoleWindow()))")
    # pythonw.exe, as Task Scheduler starts the wrapper. A detached python.exe would do for "no console of its
    # own", but from a venv it opens a console window for the wrapper itself on every test run (measured).
    pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pythonw):
        pythonw = os.path.join(os.path.dirname(getattr(sys, "_base_executable", sys.executable)), "pythonw.exe")
    r = subprocess.run([pythonw, RUN_HIDDEN, sys.executable, "-c", child, str(report)], capture_output=True,
                       text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert report.read_text() == "0"     # a console with no window; nonzero would be a window


@pytest.mark.skipif(os.name != "nt", reason="job objects are a Windows property")
def test_command_ends_when_the_wrapper_is_killed(tmp_path):
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = ctypes.c_void_p
    k.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    pidfile = tmp_path / "pid.txt"
    code = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(120)"
    wrapper = subprocess.Popen([sys.executable, RUN_HIDDEN, sys.executable, "-c", code, str(pidfile)],
                               creationflags=NO_WINDOW)
    deadline = time.monotonic() + 60
    while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < deadline:
        time.sleep(0.2)
    pid = int(pidfile.read_text())
    handle = k.OpenProcess(0x00100000 | 0x0001, False, pid)          # SYNCHRONIZE | TERMINATE
    assert handle, "the command's process could not be opened"
    try:
        assert k.WaitForSingleObject(handle, 0) == 258, "the command was not running (control)"
        wrapper.kill()
        wrapper.wait(timeout=30)
        assert k.WaitForSingleObject(handle, 10_000) == 0, "the command outlived its wrapper"
    finally:
        k.TerminateProcess(handle, 1)
        k.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="unsigned 32-bit exit codes are a Windows thing")
def test_a_high_bit_exit_code_comes_back_unchanged():
    """cmd's exit -2 is 0xFFFFFFFE; sys.exit takes a signed long, so the wrapper must pass -2."""
    direct = subprocess.run([_system_cmd(), "/d", "/c", "exit -2"], creationflags=NO_WINDOW)
    wrapped = _wrap(_system_cmd(), "/d", "/c", "exit -2")
    assert direct.returncode == 0xFFFFFFFE
    assert wrapped.returncode == direct.returncode


@pytest.mark.skipif(os.name != "nt", reason="unsigned 32-bit exit codes are a Windows thing")
def test_main_returns_a_high_bit_code_as_the_signed_value_sys_exit_needs():
    """Python 3.12's sys.exit(4294967294) exits 0xFFFFFFFF (measured on a Windows workstation, 3 Dec 2026); 3.13 keeps
    it. Task Scheduler starts the 3.12 pythonw there, so main must hand sys.exit the signed -2."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_hidden_under_test", RUN_HIDDEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main([_system_cmd(), "/d", "/c", "exit -2"]) == -2
    assert mod.main([_system_cmd(), "/d", "/c", "exit 3"]) == 3


def _load():
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_hidden_under_test", RUN_HIDDEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# Microsoft's own examples for the C runtime's argument rules, after a program name, and three more.
C_RUNTIME_CASES = [
    ('prog "abc" d e', ["prog", "abc", "d", "e"]),
    ('prog a\\\\b d"e f"g h', ["prog", "a\\\\b", "de fg", "h"]),
    ('prog a\\\\\\"b c d', ["prog", 'a\\"b', "c", "d"]),
    ('prog a\\\\\\\\"b c" d e', ["prog", "a\\\\b c", "d", "e"]),
    ('prog a"b"" c d', ["prog", 'ab" c d']),
    ('"C:\\dir one\\prog.exe"\t  x  ""  "y\\\\"', ["C:\\dir one\\prog.exe", "x", "", "y\\"]),
    ('prog', ["prog"]),
    ('prog   ', ["prog"]),
    ('prog\ta\t\tb', ["prog", "a", "b"]),                          # a tab separates like a space
    ('"C:\\dir\\" x', ["C:\\dir\\", "x"]),                      # in the program name a backslash escapes nothing
    ('prog x   ', ["prog", "x"]),                                   # spaces at the end add nothing
    ('prog "x', ["prog", "x"]),                                     # a quote left open ends with the line
    ('prog x "', ["prog", "x", ""]),
    ('prog "x\\', ["prog", "x\\"]),
]


@pytest.mark.parametrize("line, values", C_RUNTIME_CASES)
def test_argument_spans_follow_the_c_runtime_rules(line, values):
    spans = _load()._argument_spans(line)
    assert [value for _start, _end, value in spans] == values
    for start, end, _value in spans:                   # each span is the argument's own text
        assert line[start:end].strip(" \t") == line[start:end] != ""


# Ends of a line that a scanner gets wrong first: spaces after the last argument, a quote left open, a
# backslash as the last character.
ODD_ENDS = ['  x   ', '  "x', '  x "', '  "x\\', '  "two  words   ']

ODD_TAIL = '  one   "two  three"\tfour^five  ""  "six\\\\"  "se\\"ven"   %PATH:~0,3%  a&b|c<d>e  "x""y"'

REPORT_LINE = ("import ctypes, json, sys\n"
               "k = ctypes.WinDLL('kernel32'); k.GetCommandLineW.restype = ctypes.c_wchar_p\n"
               "json.dump({'line': k.GetCommandLineW(), 'argv': sys.argv, 'orig': sys.orig_argv},\n"
               "          open(sys.argv[1], 'w', encoding='utf-8'))\n")


def _run_line(line):
    return subprocess.run(line, capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)


@pytest.mark.skipif(os.name != "nt", reason="the command line as one text is a Windows property")
@pytest.mark.parametrize("tail", [ODD_TAIL, *ODD_ENDS])
def test_argument_spans_agree_with_what_python_itself_parsed(tmp_path, tail):
    """The rules are only as good as their match with the interpreter's: the same odd line goes to a
    real Python, and the spans' values must be the arguments it reports."""
    import json
    script, report = tmp_path / "report.py", tmp_path / "report.json"
    script.write_text(REPORT_LINE)
    line = subprocess.list2cmdline([sys.executable, str(script), str(report)]) + tail
    assert _run_line(line).returncode == 0
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen["line"] == line                                    # control: the text arrived as sent
    values = [value for _start, _end, value in _load()._argument_spans(line)]
    assert values == seen["orig"] and values[1:] == seen["argv"]


@pytest.mark.skipif(os.name != "nt", reason="the command line as one text is a Windows property")
@pytest.mark.parametrize("before_program", [[], ["--log", "LOG"]])
@pytest.mark.parametrize("tail", [ODD_TAIL, *ODD_ENDS])
def test_started_as_a_script_the_command_gets_its_argument_text_unchanged(tmp_path, before_program, tail):
    import json
    script, report = tmp_path / "report.py", tmp_path / "report.json"
    script.write_text(REPORT_LINE)
    before = [str(tmp_path / "run.log") if item == "LOG" else item for item in before_program]
    after_program = " " + subprocess.list2cmdline([str(script), str(report)]) + tail
    line = (subprocess.list2cmdline([sys.executable, RUN_HIDDEN, *before]) + "   "
            + subprocess.list2cmdline([sys.executable]) + after_program)
    assert _run_line(line).returncode == 0
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen["line"] == '"%s"' % sys.executable + after_program      # the program in quotes, the rest as sent
    # control: the arguments quoted again from the parsed list, behind the same quoted program, are
    # another text, so an equal line above is not what any rebuilding would also give
    assert '"%s" ' % sys.executable + subprocess.list2cmdline(seen["argv"]) != seen["line"]


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe is a Windows program")
def test_a_cmd_line_with_nested_quotes_runs_as_written(tmp_path):
    """cmd /c ""path with a space" "one two" three" is how cmd wants a quoted program with quoted
    arguments. Parsed and quoted again it is another line, and cmd then runs something else."""
    folder = tmp_path / "dir with space"
    folder.mkdir()
    out = tmp_path / "args.txt"
    (folder / "show.cmd").write_text('@echo off\r\n>"%s" echo [%%~1][%%~2]\r\n' % out)
    after_program = ' /d /c ""%s" "one two" three"' % (folder / "show.cmd")
    line = (subprocess.list2cmdline([sys.executable, RUN_HIDDEN]) + " "
            + subprocess.list2cmdline([_system_cmd()]) + after_program)
    direct = _run_line(subprocess.list2cmdline([_system_cmd()]) + after_program)
    assert direct.returncode == 0 and out.read_text().strip() == "[one two][three]"     # control
    out.unlink()
    assert _run_line(line).returncode == 0
    assert out.read_text().strip() == "[one two][three]"


@pytest.mark.skipif(os.name != "nt", reason="the command line as one text is a Windows property")
def test_the_list_is_quoted_again_when_the_command_line_is_not_this_command(tmp_path):
    """Called here, main() finds pytest's command line, not its own: the command is not its tail,
    so nothing of that line may reach the command."""
    import json
    mod = _load()
    script, report = tmp_path / "report.py", tmp_path / "report.json"
    script.write_text(REPORT_LINE)
    command = [sys.executable, str(script), str(report), "two  three", "a&b"]
    assert mod._text_after_program(command) is None
    assert mod._text_after_program(["x"] * 5000) is None        # longer than any command line here
    assert mod._text_after_program([]) is None
    assert mod.main(command, as_script=True) == 0
    seen = json.loads(report.read_text(encoding="utf-8"))
    assert seen["line"] == subprocess.list2cmdline(command)


@pytest.mark.skipif(os.name != "nt", reason="how Windows finds the program is a Windows property")
def test_the_program_is_the_one_named_not_a_name_joined_to_the_next_word(tmp_path):
    """Given C:\\x\\tool next without quotes and no tool.exe, Windows runs "C:\\x\\tool next.exe" if there
    is one. With the argument text passed on as it is, which file that is would follow the spacing
    of the arguments. So the program goes out in quotes and the joined name is never tried."""
    import shutil
    folder = tmp_path / "x"
    folder.mkdir()
    whoami = os.path.join(os.path.dirname(_system_cmd()), "whoami.exe")
    shutil.copy(whoami, folder / "tool next.exe")
    if " " in str(folder):
        pytest.skip("the control needs a temporary folder without a space in its path")
    unquoted = "%s next" % (folder / "tool")
    assert _run_line(unquoted).returncode == 0                         # control: Windows does join the name
    wrapped = _run_line(subprocess.list2cmdline([sys.executable, RUN_HIDDEN]) + " " + unquoted)
    assert wrapped.returncode != 0 and "FileNotFoundError" in wrapped.stderr, wrapped.stderr


@pytest.mark.skipif(os.name != "nt", reason="how Windows finds the program is a Windows property")
def test_a_program_name_with_a_quote_in_it_is_not_cut_at_the_quote(tmp_path):
    """tool\\"x parses to the name tool"x. Put in quotes as it is, the name would end at its own quote
    and Windows would run tool.exe. Such a name goes the list way, where it is no program at all."""
    import shutil
    folder = tmp_path / "x"
    folder.mkdir()
    if " " in str(folder):
        pytest.skip("the control needs a temporary folder without a space in its path")
    whoami = os.path.join(os.path.dirname(_system_cmd()), "whoami.exe")
    shutil.copy(whoami, folder / "tool.exe")
    assert _run_line('"%s"x" next' % (folder / "tool")).returncode == 0     # control: cut at the quote, it runs
    wrapped = _run_line(subprocess.list2cmdline([sys.executable, RUN_HIDDEN]) + ' %s\\"x next' % (folder / "tool"))
    assert wrapped.returncode != 0 and "FileNotFoundError" in wrapped.stderr, wrapped.stderr


@pytest.mark.skipif(os.name != "nt", reason="how Windows finds the program is a Windows property")
def test_a_program_name_that_ends_in_a_backslash_runs_nothing(tmp_path):
    """C:\\x\\tool\\ next without quotes runs the file " next.exe" in C:\\x\\tool, if there is one (the
    control). In quotes the program is the folder itself, which Windows refuses to run."""
    import shutil
    tool = tmp_path / "x" / "tool"
    tool.mkdir(parents=True)
    if " " in str(tool):
        pytest.skip("the control needs a temporary folder without a space in its path")
    whoami = os.path.join(os.path.dirname(_system_cmd()), "whoami.exe")
    shutil.copy(whoami, tool / " next.exe")
    unquoted = "%s\\ next" % tool
    assert _run_line(unquoted).returncode == 0                         # control: Windows does join the name
    wrapped = _run_line(subprocess.list2cmdline([sys.executable, RUN_HIDDEN]) + " " + unquoted)
    assert wrapped.returncode != 0 and "PermissionError" in wrapped.stderr, wrapped.stderr

