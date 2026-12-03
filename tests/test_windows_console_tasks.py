"""tools/windows/console_tasks.py: which scheduled task actions open a console window on Windows.

The cases are the task actions found on WS1 on 3 Dec 2026, where a blank cmd window and Python
and PowerShell consoles kept taking the focus: a .cmd file, python.exe started directly, and
powershell.exe and pwsh.exe with -WindowStyle Hidden. The control cases are the actions that
showed nothing there: pythonw.exe (with and without run_hidden.py), wscript.exe, and any task in
session 0 (service account, S4U). No test here starts a task or needs Windows.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tools.windows import console_tasks as ct

ROOT = Path(__file__).resolve().parent.parent
CMD = "C:\\Windows\\System32\\cmd.exe"
POWERSHELL = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
PYTHON = "C:\\Python312\\python.exe"
RUN_HIDDEN = str(ROOT / "tools" / "backup" / "run_hidden.py")

WS1 = [
    {"TaskPath": "\\", "TaskName": "QueueView-Refresh", "State": "Ready", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\Users\\u\\.seat\\queue-view-refresh.cmd", "Arguments": None}]},
    {"TaskPath": "\\", "TaskName": "SlotTar", "State": "Ready", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\Python312\\python.exe", "Arguments": "-I slot_refresh.py --slot 07:30",
                  "WorkingDirectory": "C:\\export\\slot"}]},
    {"TaskPath": "\\", "TaskName": "KeepSync", "State": "Ready", "LogonType": 3,
     "Actions": {"Execute": "powershell.exe",
                 "Arguments": "-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File C:\\k\\run_sync.ps1"}},
    {"TaskPath": "\\", "TaskName": "LowDisk", "State": "Running", "LogonType": "Interactive",
     "Actions": [{"Execute": "pwsh.exe", "Arguments": "-NoProfile -WindowStyle  Hidden -File C:\\d\\check.ps1"}]},
    # controls: these showed no window
    {"TaskPath": "\\", "TaskName": "Postbox", "State": "Running", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\Python312\\pythonw.exe", "Arguments": "\"C:\\x\\postbox.py\""}]},
    {"TaskPath": "\\", "TaskName": "BackupPull", "State": "Ready", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\Python312\\pythonw.exe",
                  "Arguments": "C:\\meshy-backup\\run_hidden.py powershell.exe -NoProfile -File pull.ps1"}]},
    {"TaskPath": "\\", "TaskName": "Drops", "State": "Ready", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\Windows\\System32\\wscript.exe", "Arguments": "//B //Nologo \"C:\\x\\hidden.vbs\""}]},
    {"TaskPath": "\\", "TaskName": "ServiceCmd", "State": "Ready", "LogonType": "ServiceAccount",
     "Actions": [{"Execute": "cmd.exe", "Arguments": "/c start-server.cmd"}]},
    {"TaskPath": "\\", "TaskName": "S4UScript", "State": "Ready", "LogonType": "S4U",
     "Actions": [{"Execute": "C:\\x\\job.cmd", "Arguments": ""}]},
    {"TaskPath": "\\", "TaskName": "DisabledCmd", "State": "Disabled", "LogonType": "Interactive",
     "Actions": [{"Execute": "C:\\x\\old.cmd", "Arguments": ""}]},
]


def names(found):
    return sorted(t["TaskName"] for t, _a, _r in found)


def test_lists_exactly_the_four_actions_that_opened_a_window_on_ws1():
    assert names(ct.find_offenders(WS1)) == ["KeepSync", "LowDisk", "QueueView-Refresh", "SlotTar"]


def test_disabled_tasks_are_listed_only_when_asked():
    assert "DisabledCmd" not in names(ct.find_offenders(WS1))
    assert "DisabledCmd" in names(ct.find_offenders(WS1, include_disabled=True))


def test_session_0_tasks_are_never_listed():
    found = names(ct.find_offenders(WS1, include_disabled=True))
    assert "ServiceCmd" not in found and "S4UScript" not in found


def test_reasons_name_the_mechanism():
    assert "cmd window" in ct.window_reason("C:\\a\\b.cmd")
    assert "cmd window" in ct.window_reason("x.BAT")
    assert "Hidden" in ct.window_reason("powershell.exe", "-WindowStyle Hidden -File a.ps1")
    assert "console program" in ct.window_reason("\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\"", "-File a.ps1")
    assert "console program" in ct.window_reason("C:\\venv\\Scripts\\python.exe", "-m tools.meshy_node board-queue refresh")
    assert "console program" in ct.window_reason("cmd", "/c x")          # found on PATH as cmd.exe


def test_windowless_and_unknown_programs_give_no_reason():
    for exe in ("pythonw.exe", "C:\\P\\pythonw", "pyw.exe", "wscript.exe", "C:\\Program Files\\App\\app.exe", "", None):
        assert ct.window_reason(exe, "") is None, exe
    assert ct.window_reason("conhost.exe", "--headless cmd /c x") is None
    assert ct.window_reason("conhost.exe", "cmd /c x") is not None


def test_logon_type_as_number_string_or_name():
    for logon in (3, "3", "Interactive", "InteractiveOrPassword", 6, "Group"):
        assert ct.runs_on_desktop({"LogonType": logon}), logon
    for logon in (5, "5", "ServiceAccount", "S4U", 2, "Password", 1, None):
        assert not ct.runs_on_desktop({"LogonType": logon}), logon


def test_hidden_action_keeps_the_command_and_quotes_paths_with_spaces():
    exe, args = ct.hidden_action("C:\\Python312\\python.exe", "-I slot_refresh.py --slot 07:30",
                                 "C:\\repo\\tools\\backup\\run_hidden.py", "C:\\Python312\\pythonw.exe")
    assert exe == "C:\\Python312\\pythonw.exe"
    assert args == "C:\\repo\\tools\\backup\\run_hidden.py C:\\Python312\\python.exe -I slot_refresh.py --slot 07:30"
    exe, args = ct.hidden_action("C:\\My Tasks\\job.cmd", None, "C:\\My Repo\\run_hidden.py", "C:\\py\\pythonw.exe")
    assert args == '"C:\\My Repo\\run_hidden.py" "C:\\My Tasks\\job.cmd"'
    exe, args = ct.hidden_action('"C:\\Program Files\\PowerShell\\7\\pwsh.exe"', "-File a.ps1", "r.py", "pw.exe")
    assert args == 'r.py "C:\\Program Files\\PowerShell\\7\\pwsh.exe" -File a.ps1'


def test_the_suggested_action_is_itself_not_listed():
    checked = []
    for task, action, _reason in ct.find_offenders(WS1):
        fix = ct.hidden_action(action["Execute"], action.get("Arguments"), "C:\\r\\run_hidden.py", "C:\\py\\pythonw.exe")
        if fix is None:
            continue          # a bare program name gets a reason, not an action
        checked.append(task["TaskName"])
        fixed = dict(task, Actions=[{"Execute": fix[0], "Arguments": fix[1]}])
        assert ct.find_offenders([fixed]) == [], task["TaskName"]
    assert checked == ["QueueView-Refresh", "SlotTar"]


def test_parse_task_list_accepts_one_object_or_a_list():
    assert ct.parse_task_list(json.dumps(WS1[0])) == [WS1[0]]
    assert ct.parse_task_list(json.dumps(WS1)) == WS1
    assert ct.parse_task_list("") == []


def test_check_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1)
    assert ct.main(["check", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["tasks_read"] == len(WS1) and len(out["listed"]) == 4
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1[4:])
    assert ct.main(["check"]) == 0

    def broken():
        raise RuntimeError("Get-ScheduledTask failed")
    monkeypatch.setattr(ct, "read_tasks", broken)
    assert ct.main(["check"]) == 2


# Review findings (Codex, 3 Dec 2026), one test each.

def test_environment_variables_in_execute_are_expanded_and_quoted(monkeypatch):
    monkeypatch.setenv("ComSpec", "C:\\Windows\\system32\\cmd.exe")
    monkeypatch.setenv("ProgramFiles", "C:\\Program Files")
    assert ct.program_name("%ComSpec%") == "cmd.exe"
    assert "console program" in ct.window_reason("%ComSpec%", "/c x.cmd")
    assert "console program" in ct.window_reason("%ProgramFiles%\\PowerShell\\7\\pwsh.exe", "-File a.ps1")
    # the task's own environment expands it, which may differ from this one: no printed action
    assert ct.hidden_action("%ProgramFiles%\\PowerShell\\7\\pwsh.exe", "-File a.ps1", "r.py", "pw.exe") is None
    assert "VARIABLE" in ct.no_fix_reason("%ProgramFiles%\\PowerShell\\7\\pwsh.exe", "-File a.ps1")


def test_no_fix_is_printed_for_a_cmd_line_the_wrapper_would_change():
    for exe, arguments in ((CMD, '/d /c echo "literal&whoami"'), (CMD, "/c a.cmd > out.log 2>&1"),
                           ("C:\\x\\job.cmd", '"a b"'), ("C:\\x\\job.bat", "x|y"), (CMD, "/c dir ^& x")):
        assert ct.window_reason(exe, arguments) is not None, (exe, arguments)
        assert ct.hidden_action(exe, arguments, "r.py", "pw.exe") is None, (exe, arguments)
    assert ct.hidden_action(CMD, "/c C:\\x\\job.cmd", "r.py", "pw.exe") is not None
    # other programs parse their own command line, so quotes there round-trip through the wrapper
    assert ct.hidden_action(POWERSHELL, '-File "C:\\a b\\x.ps1"', "r.py", "pw.exe") is not None


def test_more_console_programs_and_conhost_headless_only_as_its_own_option():
    for exe in ("cscript.exe", "robocopy.exe", "ssh.exe", "C:\\Windows\\System32\\curl.exe"):
        assert ct.window_reason(exe, "") is not None, exe
    assert ct.window_reason("conhost.exe", "cmd /c x --headless") is not None


def test_unclassified_actions_are_counted_not_listed():
    tasks = WS1 + [{"TaskPath": "\\", "TaskName": "Gui", "State": "Ready", "LogonType": "Interactive",
                    "Actions": [{"Execute": "C:\\Program Files\\App\\app.exe", "Arguments": ""}]}]
    assert "Gui" not in names(ct.find_offenders(tasks))
    assert ct.count_unclassified(tasks) == 1


def test_check_reports_working_directory_action_index_and_unclassified(monkeypatch, capsys):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1)
    assert ct.main(["check", "--json", "--run-hidden", "r.py", "--pythonw", "pw.exe"]) == 1
    out = json.loads(capsys.readouterr().out)
    slot = [r for r in out["listed"] if r["task"] == "\\SlotTar"][0]
    assert slot["working_directory"] == "C:\\export\\slot" and slot["action_index"] == 0
    assert out["unclassified_actions"] == 0


def test_output_is_decoded_strictly():
    assert ct.decode_output("C:\\Users\\Andr\u00e9".encode("utf-8")) == "C:\\Users\\Andr\u00e9"
    with pytest.raises(ValueError):
        ct.decode_output("C:\\Users\\Andr\u00e9".encode("cp1252"))


# Second review (Codex, 3 Dec 2026), one test each.

def test_cmd_lines_that_variables_or_whitespace_could_change_get_no_fix():
    for exe, arguments in ((CMD, "/d /c %TAIL%"),                             # expanded before the wrapper
                           (CMD, "/d /c C:\\jobs\\probe.cmd a  b"),           # two spaces become one
                           ("C:\\x\\job.cmd", "a\tb"),                         # a tab becomes a space
                           ("C:\\a&b\\job.cmd", ""),                             # cmd special in the path
                           ("%ComSpec%", "/c echo 100%")):
        assert ct.hidden_action(exe, arguments, "r.py", "pw.exe") is None, (exe, arguments)
    # programs that parse their own command line keep their arguments through the wrapper
    assert ct.hidden_action(PYTHON, "job.py a  x", "r.py", "pw.exe") is not None
    assert ct.hidden_action(PYTHON, "job.py %USERPROFILE%  x", "r.py", "pw.exe") is None
    assert ct.hidden_action(CMD, "/d /c C:\\jobs\\probe.cmd a b", "r.py", "pw.exe") is not None


def test_action_index_is_the_position_in_the_task_not_among_listed_actions(monkeypatch, capsys):
    task = {"TaskPath": "\\", "TaskName": "Mixed", "State": "Ready", "LogonType": "Interactive",
            "Actions": [{"Execute": None, "Arguments": None, "WorkingDirectory": None},   # COM handler
                        {"Execute": "python.exe", "Arguments": "job.py", "WorkingDirectory": None}]}
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: [task])
    assert ct.main(["check", "--json", "--run-hidden", "r.py", "--pythonw", "pw.exe"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert [r["action_index"] for r in out["listed"]] == [1]
    assert out["unclassified_actions"] == 0          # a COM handler is not a program


def test_task_list_query_keeps_every_action_with_its_position():
    # filtering actions out in PowerShell would renumber the rest
    assert "Where-Object" not in ct.PS_LIST and "$_.Actions | ForEach-Object" in ct.PS_LIST


# Third review (Codex, 3 Dec 2026), one test each.

def test_conhost_and_wsl_read_their_command_line_as_text_like_cmd():
    conhost = "C:\\Windows\\System32\\conhost.exe"
    assert ct.hidden_action(conhost, 'cmd.exe /d /c echo "literal&whoami"', "r.py", "pw.exe") is None
    assert ct.hidden_action("C:\\Windows\\System32\\wsl.exe", 'bash -c "a  b"', "r.py", "pw.exe") is None
    assert ct.hidden_action(conhost, "cmd.exe /d /c C:\\x\\job.cmd", "r.py", "pw.exe") is not None


def test_a_variable_or_a_bare_name_as_the_program_gets_no_fix():
    for exe in ("%RUNNER%", "python.exe", "cmd", "powershell.exe", "x\\job.cmd"):
        assert ct.hidden_action(exe, "-c 1", "r.py", "pw.exe") is None, exe
        assert ct.no_fix_reason(exe, "-c 1"), exe
    assert ct.hidden_action("\\\\server\\share\\job.cmd", "", "r.py", "pw.exe") is not None


def test_leading_or_trailing_blanks_in_a_text_command_line_get_no_fix():
    for arguments in ("/d /c echo x  ", " /c x", "/c x\t"):
        assert ct.hidden_action(CMD, arguments, "r.py", "pw.exe") is None, repr(arguments)


def test_a_no_break_space_stays_part_of_the_arguments():
    _exe, args = ct.hidden_action(PYTHON, "probe.py \u00a0", "r.py", "pw.exe")
    assert args.endswith("probe.py \u00a0")


# Fourth review (Codex, 3 Dec 2026), one test each.

def test_a_variable_program_is_never_taken_as_windowless(monkeypatch):
    monkeypatch.setenv("RUNNER", "C:\\Python312\\pythonw.exe")
    task = {"TaskPath": "\\", "TaskName": "Var", "State": "Ready", "LogonType": "Interactive",
            "Actions": [{"Execute": "%RUNNER%", "Arguments": "/c exit 0"}]}
    assert ct.find_offenders([task]) == []
    assert ct.count_unclassified([task]) == 1      # the task's own RUNNER may be cmd.exe


def _fake_exe(path, machine):
    head = bytearray(512)
    head[:2] = b"MZ"
    head[0x3C:0x40] = (0x80).to_bytes(4, "little")
    head[0x80:0x84] = b"PE\0\0"
    head[0x84:0x86] = machine.to_bytes(2, "little")
    path.write_bytes(bytes(head))
    return str(path)


def test_no_fix_is_printed_with_a_32_bit_pythonw(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1)
    pw32 = _fake_exe(tmp_path / "pythonw.exe", ct.IMAGE_I386)
    assert ct.pe_machine(pw32) == 0x14C
    assert ct.main(["check", "--json", "--run-hidden", "r.py", "--pythonw", pw32]) == 1
    rows = json.loads(capsys.readouterr().out)["listed"]
    assert rows and all(r["hidden_execute"] is None and "32-bit" in r["no_fix_reason"] for r in rows)
    (tmp_path / "x64").mkdir()
    pw64 = _fake_exe(tmp_path / "x64" / "pythonw.exe", 0x8664)
    assert ct.main(["check", "--json", "--run-hidden", RUN_HIDDEN, "--pythonw", pw64]) == 1
    rows = json.loads(capsys.readouterr().out)["listed"]
    assert any(r["hidden_execute"] == pw64 for r in rows)


def test_logon_type_6_reason_says_it_is_windowless_while_logged_off(monkeypatch, capsys):
    task = dict(WS1[1], TaskName="Type6", LogonType="InteractiveOrPassword")
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: [task])
    assert ct.main(["check", "--json", "--run-hidden", "r.py", "--pythonw", "pw.exe"]) == 1
    assert "logged off" in json.loads(capsys.readouterr().out)["listed"][0]["reason"]


# Fifth review (Codex, 3 Dec 2026), one test each.

def test_a_runner_that_is_not_a_plain_readable_pythonw_gets_no_fixes(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1)
    monkeypatch.setenv("PYW", "C:\\Python312-32\\pythonw.exe")
    py64 = _fake_exe(tmp_path / "py.exe", 0x8664)            # a console program, 64-bit
    for runner in ("%PYW%", py64, str(tmp_path / "missing" / "pythonw.exe")):
        assert ct.runner_problem(runner), runner
        assert ct.main(["check", "--json", "--run-hidden", "r.py", "--pythonw", runner]) == 1
        rows = json.loads(capsys.readouterr().out)["listed"]
        assert rows and all(r["hidden_execute"] is None for r in rows), runner


def test_the_default_runner_is_always_pythonw_beside_the_base_python():
    assert ct.program_name(ct.default_pythonw()) == "pythonw.exe"


def test_a_quoted_wildcard_gets_no_fix_and_msys_shells_read_text():
    bash = "C:\\cygwin64\\bin\\bash.exe"
    assert ct.hidden_action(bash, 'C:/jobs/probe.sh "*.txt"', "r.py", "pw.exe") is None
    assert ct.hidden_action(PYTHON, 'job.py "a?b"', "r.py", "pw.exe") is None
    assert ct.hidden_action(PYTHON, "job.py *.txt", "r.py", "pw.exe") is not None   # unquoted stays unquoted
    assert ct.hidden_action(bash, "C:/jobs/probe.sh  x", "r.py", "pw.exe") is None   # text: spacing kept
    assert ct.hidden_action(bash, "C:/jobs/probe.sh x", "r.py", "pw.exe") is not None


# Sixth review (Codex, 3 Dec 2026), one test each.

def test_programs_not_known_to_parse_argv_get_the_exact_text_check():
    launcher = "C:\\Windows\\py.exe"           # forwards its command line to a shebang interpreter
    assert ct.hidden_action(launcher, 'C:\\jobs\\probe.cmd "x&whoami"', "r.py", "pw.exe") is None
    schtasks = "C:\\Windows\\System32\\schtasks.exe"
    assert ct.hidden_action(schtasks, "/change /tn Drops /disable", "r.py", "pw.exe") is not None
    assert ct.hidden_action(schtasks, "/change /tn  Drops /disable", "r.py", "pw.exe") is None
    assert ct.hidden_action(POWERSHELL, '-File "C:\\a b\\x.ps1"  -X 1', "r.py", "pw.exe") is not None


def test_runner_and_wrapper_paths_are_absolute(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: WS1)
    (tmp_path / "x64").mkdir()
    pw64 = _fake_exe(tmp_path / "x64" / "pythonw.exe", 0x8664)
    monkeypatch.chdir(tmp_path)
    assert ct.runner_problem("x64\\pythonw.exe")                    # relative: the task resolves it elsewhere
    rel = os.path.relpath(RUN_HIDDEN, str(tmp_path)) if os.path.splitdrive(RUN_HIDDEN)[0].lower() == \
        os.path.splitdrive(str(tmp_path))[0].lower() else RUN_HIDDEN
    assert ct.main(["check", "--json", "--run-hidden", rel, "--pythonw", pw64]) == 1
    rows = [r for r in json.loads(capsys.readouterr().out)["listed"] if r["hidden_execute"]]
    assert rows and all(os.path.isabs(r["hidden_arguments"].split('"')[1] if r["hidden_arguments"].startswith('"')
                                      else r["hidden_arguments"].split(" ")[0]) for r in rows)
    assert ct.main(["check", "--json", "--run-hidden", str(tmp_path / "none.py"), "--pythonw", pw64]) == 1
    rows = json.loads(capsys.readouterr().out)["listed"]
    assert all(r["hidden_execute"] is None and "run_hidden.py not found" in r["no_fix_reason"] for r in rows)


@pytest.mark.skipif(os.name != "nt", reason="cmd is a Windows thing")
def test_a_printed_cmd_fix_gives_the_script_the_same_text_and_exit_code(tmp_path):
    """A .cmd file reads %* as the text after its name; run it as Task Scheduler would and through
    the printed action, and compare what it saw and its exit code."""
    script = tmp_path / "echo_args.cmd"
    seen = tmp_path / "seen.txt"
    script.write_text('@>"%s" echo(%%*\r\n@exit /b 4\r\n' % seen, encoding="ascii")
    arguments = "alpha /x:1 C:\\some\\path two"
    assert ct.no_fix_reason(str(script), arguments) is None
    direct = subprocess.run('"%s" %s' % (script, arguments), cwd=str(tmp_path))
    before = seen.read_text(encoding="ascii")
    seen.unlink()
    execute, args = ct.hidden_action(str(script), arguments, RUN_HIDDEN, ct.default_pythonw())
    wrapped = subprocess.Popen('"%s" %s' % (execute, args), cwd=str(tmp_path))
    assert wrapped.wait(timeout=120) == direct.returncode == 4
    assert seen.read_text(encoding="ascii") == before == arguments + "\n"


@pytest.mark.skipif(os.name != "nt", reason="Task Scheduler's command line is a Windows thing")
def test_the_printed_fix_runs_the_same_command_with_its_arguments_and_directory(tmp_path):
    """Start the printed action the way Task Scheduler does (one command line string, a working
    directory) and check what the command received: its arguments, including one with a space,
    and the directory. A task's result is the command's exit code, so that is checked too."""
    work = tmp_path / "work dir"
    work.mkdir()
    record = tmp_path / "rec ord.py"
    record.write_text("import json, os, sys\n"
                      "open(sys.argv[1], 'w').write(json.dumps([sys.argv[2:], os.getcwd()]))\n"
                      "sys.exit(3)\n", encoding="utf-8")
    out = tmp_path / "out.json"
    pythonw = ct.default_pythonw()
    assert pythonw.lower().endswith("pythonw.exe") and os.path.exists(pythonw), pythonw
    arguments = '"%s" "%s" plain "with space"' % (record, out)
    execute, args = ct.hidden_action(sys.executable, arguments, RUN_HIDDEN, pythonw)
    proc = subprocess.Popen('"%s" %s' % (execute, args), cwd=str(work))
    assert proc.wait(timeout=120) == 3
    deadline = time.monotonic() + 10
    while not out.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    argv, cwd = json.loads(out.read_text(encoding="utf-8"))
    assert argv == ["plain", "with space"]
    assert os.path.normcase(cwd) == os.path.normcase(str(work))


def test_no_fix_when_a_blank_sits_next_to_an_unclosed_quote():
    """Seventh review: python.exe -c ... "x<space> with no closing quote keeps that space in its
    last argument, and the wrapper trims the arguments. A blank outside any quote is dropped by the
    program itself, which is the control."""
    pw = "C:\\Python312\\pythonw.exe"
    assert ct.no_fix_reason(PYTHON, '-c pass "x ') is not None
    assert ct.no_fix_reason(PYTHON, ' "x y" -c pass') is not None
    assert ct.hidden_action(PYTHON, '-c pass "x ', RUN_HIDDEN, pw) is None
    assert ct.no_fix_reason(PYTHON, '-c pass "x y"') is None
    assert ct.no_fix_reason(PYTHON, "-c pass ") is None


def test_no_fix_when_the_wrapped_line_could_pass_the_windows_limit():
    """Seventh review: the wrapper adds its own path and the runner's to a command line Windows
    caps at 32,767 characters, and it may requote the arguments, so they are counted twice."""
    pw = "C:\\Python312\\pythonw.exe"
    most = (ct.MAX_COMMAND_LINE - ct.WRAP_OVERHEAD - len(pw) - len(RUN_HIDDEN) - len(PYTHON)) // 2
    assert ct.no_fix_reason(PYTHON, "x" * most, RUN_HIDDEN, pw) is None
    assert "32,767" in ct.no_fix_reason(PYTHON, "x" * (most + 1), RUN_HIDDEN, pw)
    assert ct.hidden_action(PYTHON, "x" * (most + 1), RUN_HIDDEN, pw) is None
    assert ct.hidden_action(PYTHON, "x" * most, RUN_HIDDEN, pw) is not None


def test_no_fix_when_the_wrapper_path_holds_a_percent_sign(tmp_path):
    """Seventh review: Task Scheduler expands %NAME% in the arguments, so a run_hidden.py under a
    folder with a % in its name would be another file when the task runs."""
    odd = tmp_path / "a%SLOT%b"
    odd.mkdir()
    script = odd / "run_hidden.py"
    script.write_text("", encoding="ascii")
    assert "expand" in ct.wrapper_problem(str(script))
    assert "not found" in ct.wrapper_problem(str(tmp_path / "none.py"))
    assert ct.wrapper_problem(RUN_HIDDEN) is None


def test_no_fix_when_the_arguments_hold_a_percent_sign():
    """Eighth review: Task Scheduler expands %NAME% in the arguments to text this check has not
    seen, and that text can be long enough to pass the length limit once the wrapper is added."""
    assert "%" in ct.no_fix_reason(PYTHON, "-c pass %TAIL%")
    assert ct.hidden_action(POWERSHELL, "-File a.ps1 %USERPROFILE%", RUN_HIDDEN, "C:\\Python312\\pythonw.exe") is None
    assert ct.no_fix_reason(PYTHON, "-c pass TAIL") is None


def test_the_length_limit_counts_utf_16_units():
    """Eighth review: Windows counts a character outside the basic plane as two units."""
    pw = "C:\\Python312\\pythonw.exe"
    most = (ct.MAX_COMMAND_LINE - ct.WRAP_OVERHEAD - len(pw) - len(RUN_HIDDEN) - len(PYTHON)) // 2
    wide = "\U0001F600" * (most // 2)
    assert ct.no_fix_reason(PYTHON, wide, RUN_HIDDEN, pw) is None
    assert ct.no_fix_reason(PYTHON, wide + "\U0001F600", RUN_HIDDEN, pw) is not None
