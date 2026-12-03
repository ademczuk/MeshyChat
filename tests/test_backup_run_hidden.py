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
    direct = subprocess.run(["cmd.exe", "/d", "/c", "exit -2"], creationflags=NO_WINDOW)
    wrapped = _wrap("cmd.exe", "/d", "/c", "exit -2")
    assert direct.returncode == 0xFFFFFFFE
    assert wrapped.returncode == direct.returncode


@pytest.mark.skipif(os.name != "nt", reason="unsigned 32-bit exit codes are a Windows thing")
def test_main_returns_a_high_bit_code_as_the_signed_value_sys_exit_needs():
    """Python 3.12's sys.exit(4294967294) exits 0xFFFFFFFF (measured on WS1, 3 Dec 2026); 3.13 keeps
    it. Task Scheduler starts the 3.12 pythonw on WS1, so main must hand sys.exit the signed -2."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("run_hidden_under_test", RUN_HIDDEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["cmd.exe", "/d", "/c", "exit -2"]) == -2
    assert mod.main(["cmd.exe", "/d", "/c", "exit 3"]) == 3


@pytest.mark.skipif(os.name != "nt", reason="the job that ends what the command started is a Windows thing")
def test_what_the_command_started_ends_with_the_command(tmp_path):
    """The limit the README states: a process the command leaves behind does not outlive it under
    the wrapper, so a launcher that starts a daemon must not be moved to it. Run directly, the
    same command leaves that process running, which is the control."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    stays = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(120)"
    leaves_one = ("import os, subprocess, sys, time\n"
                  "time.sleep(1)\n"      # the wrapper has put this command in its job long before
                  "subprocess.Popen([sys.executable, '-c', %r, sys.argv[1]], creationflags=0x08000200,\n"
                  "                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
                  "end = time.monotonic() + 60\n"
                  "while not (os.path.exists(sys.argv[1]) and open(sys.argv[1]).read()) and time.monotonic() < end:\n"
                  "    time.sleep(0.1)\n" % stays)

    def left_running(run, name):
        pidfile = tmp_path / name
        assert run(sys.executable, "-c", leaves_one, str(pidfile)).returncode == 0
        handle = k.OpenProcess(0x00100000 | 0x0001, False, int(pidfile.read_text()))   # SYNCHRONIZE | TERMINATE
        if not handle:
            return False                                 # already gone
        try:
            return k.WaitForSingleObject(handle, 10_000) == 258      # still running after 10 s
        finally:
            k.TerminateProcess(handle, 1)
            k.CloseHandle(handle)

    def direct(*args):
        return subprocess.run(list(args), timeout=120, creationflags=NO_WINDOW)

    assert left_running(direct, "direct.pid"), "the command left nothing running (control)"
    assert not left_running(_wrap, "wrapped.pid"), "what the command started outlived it under the wrapper"
