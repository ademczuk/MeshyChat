"""tools/windows/console_tasks.py: which scheduled task actions open a console window on Windows.

The cases are the task actions found on a workstation on 3 Dec 2026, where a blank cmd window and Python
and PowerShell consoles kept taking the focus: a .cmd file, python.exe started directly, and
powershell.exe and pwsh.exe with -WindowStyle Hidden. The control cases are the actions that
showed nothing there: pythonw.exe (with and without run_hidden.py), wscript.exe, and any task in
session 0 (service account, S4U). No test here starts a task or needs Windows.
"""
import io
import json
import ntpath
import sys

import pytest

from tools.windows import console_tasks as ct

CMD = "C:\\Windows\\System32\\cmd.exe"

FOUND = [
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
    assert names(ct.find_offenders(FOUND)) == ["KeepSync", "LowDisk", "QueueView-Refresh", "SlotTar"]


def test_disabled_tasks_are_listed_only_when_asked():
    assert "DisabledCmd" not in names(ct.find_offenders(FOUND))
    assert "DisabledCmd" in names(ct.find_offenders(FOUND, include_disabled=True))


def test_session_0_tasks_are_never_listed():
    found = names(ct.find_offenders(FOUND, include_disabled=True))
    assert "ServiceCmd" not in found and "S4UScript" not in found


def test_reasons_name_the_mechanism():
    assert "cmd window" in ct.window_reason("C:\\a\\b.cmd")
    assert "cmd window" in ct.window_reason("x.BAT")
    assert "Hidden" in ct.window_reason("powershell.exe", "-WindowStyle Hidden -File a.ps1")
    assert "console program" in ct.window_reason("\"C:\\Program Files\\PowerShell\\7\\pwsh.exe\"", "-File a.ps1")
    assert "console program" in ct.window_reason("C:\\venv\\Scripts\\python.exe", "-m tools.meshy_node inbox")
    assert "console program" in ct.window_reason("cmd", "/c x")          # found on PATH as cmd.exe


def test_windowless_and_unknown_programs_give_no_reason():
    for exe in ("pythonw.exe", "C:\\P\\pythonw", "pyw.exe", "wscript.exe", "C:\\Program Files\\App\\app.exe", "", None):
        assert ct.window_reason(exe, "") is None, exe
    assert ct.window_reason("conhost.exe", "cmd /c x") is not None


def test_logon_type_as_number_string_or_name():
    for logon in (3, "3", "Interactive", "InteractiveOrPassword", 6, "Group"):
        assert ct.runs_on_desktop({"LogonType": logon}), logon
    for logon in (5, "5", "ServiceAccount", "S4U", 2, "Password", 1, None):
        assert not ct.runs_on_desktop({"LogonType": logon}), logon


def test_an_action_written_as_the_readme_describes_is_itself_not_listed():
    for task, action, _reason in ct.find_offenders(FOUND):
        wrapped = '"C:\\r\\run_hidden.py" %s %s' % (action["Execute"], action.get("Arguments") or "")
        fixed = dict(task, Actions=[{"Execute": "C:\\py\\pythonw.exe", "Arguments": wrapped}])
        assert ct.find_offenders([fixed]) == [], task["TaskName"]
        assert ct.count_unclassified([fixed]) == 0, task["TaskName"]


def test_parse_task_list_accepts_one_object_or_a_list():
    assert ct.parse_task_list(json.dumps(FOUND[0])) == [FOUND[0]]
    assert ct.parse_task_list(json.dumps(FOUND)) == FOUND
    assert ct.parse_task_list("") == []


def test_check_exit_codes(monkeypatch, capsys):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: FOUND)
    assert ct.main(["check", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["tasks_read"] == len(FOUND) and len(out["listed"]) == 4
    monkeypatch.setattr(ct, "read_tasks", lambda: FOUND[4:])
    assert ct.main(["check"]) == 0

    def broken():
        raise RuntimeError("Get-ScheduledTask failed")
    monkeypatch.setattr(ct, "read_tasks", broken)
    assert ct.main(["check"]) == 2


# Review findings (Codex, 3 Dec 2026), one test each.


def test_environment_variables_in_execute_are_expanded(monkeypatch):
    monkeypatch.setenv("ComSpec", "C:\\Windows\\system32\\cmd.exe")
    monkeypatch.setenv("ProgramFiles", "C:\\Program Files")
    assert ct.program_name("%ComSpec%") == "cmd.exe"
    assert "console program" in ct.window_reason("%ComSpec%", "/c x.cmd")
    assert "console program" in ct.window_reason("%ProgramFiles%\\PowerShell\\7\\pwsh.exe", "-File a.ps1")


def test_cmd_lines_and_scripts_are_listed_whatever_their_arguments():
    for exe, arguments in ((CMD, '/d /c echo "literal&whoami"'), (CMD, "/c a.cmd > out.log 2>&1"),
                           ("C:\\x\\job.cmd", '"a b"'), ("C:\\x\\job.bat", "x|y"), (CMD, "/c dir ^& x")):
        assert ct.window_reason(exe, arguments) is not None, (exe, arguments)


def test_more_console_programs_are_listed():
    for exe in ("cscript.exe", "robocopy.exe", "ssh.exe", "C:\\Windows\\System32\\curl.exe"):
        assert ct.window_reason(exe, "") is not None, exe
    assert ct.window_reason("conhost.exe", "cmd /c x --headless") is not None


def test_unclassified_actions_are_counted_not_listed():
    tasks = FOUND + [{"TaskPath": "\\", "TaskName": "Gui", "State": "Ready", "LogonType": "Interactive",
                    "Actions": [{"Execute": "C:\\Program Files\\App\\app.exe", "Arguments": ""}]}]
    assert "Gui" not in names(ct.find_offenders(tasks))
    assert ct.count_unclassified(tasks) == 1


def test_check_reports_working_directory_action_index_and_unclassified(monkeypatch, capsys):
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: FOUND)
    assert ct.main(["check", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    slot = [r for r in out["listed"] if r["task"] == "\\SlotTar"][0]
    assert slot["working_directory"] == "C:\\export\\slot" and slot["action_index"] == 0
    assert out["unclassified_actions"] == 0


def test_output_is_decoded_strictly():
    assert ct.decode_output("C:\\Users\\Andr\u00e9".encode("utf-8")) == "C:\\Users\\Andr\u00e9"
    with pytest.raises(ValueError):
        ct.decode_output("C:\\Users\\Andr\u00e9".encode("cp1252"))


# Second review (Codex, 3 Dec 2026), one test each.


def test_action_index_is_the_position_in_the_task_not_among_listed_actions(monkeypatch, capsys):
    task = {"TaskPath": "\\", "TaskName": "Mixed", "State": "Ready", "LogonType": "Interactive",
            "Actions": [{"Execute": None, "Arguments": None, "WorkingDirectory": None},   # COM handler
                        {"Execute": "python.exe", "Arguments": "job.py", "WorkingDirectory": None}]}
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: [task])
    assert ct.main(["check", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert [r["action_index"] for r in out["listed"]] == [1]
    assert out["unclassified_actions"] == 0          # a COM handler is not a program


def test_task_list_query_keeps_every_action_with_its_position():
    # filtering actions out in PowerShell would renumber the rest
    assert "Where-Object" not in ct.PS_LIST and "$_.Actions | ForEach-Object" in ct.PS_LIST


# Third review (Codex, 3 Dec 2026), one test each.


def test_a_variable_program_is_never_taken_as_windowless(monkeypatch):
    monkeypatch.setenv("RUNNER", "C:\\Python312\\pythonw.exe")
    task = {"TaskPath": "\\", "TaskName": "Var", "State": "Ready", "LogonType": "Interactive",
            "Actions": [{"Execute": "%RUNNER%", "Arguments": "/c exit 0"}]}
    assert ct.find_offenders([task]) == []
    assert ct.count_unclassified([task]) == 1      # the task's own RUNNER may be cmd.exe


def test_logon_type_6_reason_says_it_is_windowless_while_logged_off(monkeypatch, capsys):
    task = dict(FOUND[1], TaskName="Type6", LogonType="InteractiveOrPassword")
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: [task])
    assert ct.main(["check", "--json"]) == 1
    assert "logged off" in json.loads(capsys.readouterr().out)["listed"][0]["reason"]


# Fifth review (Codex, 3 Dec 2026), one test each.


def test_check_lists_the_task_and_prints_no_new_action(monkeypatch, capsys):
    """Whether a wrapped command means the same depends on how the program reads its command
    line, so check names the task, its action and the reason, and leaves the new action to the
    person: no rebuilt command in either output, and no option that asks for one."""
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: FOUND)
    assert ct.main(["check", "--json"]) == 1
    for row in json.loads(capsys.readouterr().out)["listed"]:
        assert set(row) == {"task", "state", "logon", "action_index", "execute", "arguments",
                            "working_directory", "reason"}
    assert ct.main(["check"]) == 1
    text = capsys.readouterr().out
    assert "\\SlotTar (Ready), action 0" in text and "prints no new action" in text
    assert "run_hidden.py" not in text and "fix:" not in text
    with pytest.raises(SystemExit):
        ct.main(["check", "--run-hidden", "r.py"])


def test_a_variable_program_is_listed_with_a_note_about_whose_environment(monkeypatch):
    """%RUNNER% is expanded with this process's variables. The task's account may hold another
    value, so the reason says where the program's name came from."""
    monkeypatch.setenv("RUNNER", CMD)
    reason = ct.window_reason("%RUNNER%", "/c x")
    assert "cmd.exe" in reason and "this check's environment" in reason
    assert "environment" not in ct.window_reason(CMD, "/c x")


def test_conhost_is_listed_whatever_its_options_with_a_reason_that_says_so():
    """check does not read conhost's options: a quoted --headless, or one that comes from a
    %VARIABLE% in the task's environment, cannot be told apart from none here."""
    for arguments in ("--headless cmd.exe /c x", '"--headless" cmd.exe /c x', "%FLAGS% cmd.exe /c x", "cmd.exe /c x"):
        assert "--headless" in ct.window_reason("conhost.exe", arguments), arguments


def test_only_percent_variables_are_expanded_in_the_program(monkeypatch):
    """Task Scheduler expands %NAME%; a $NAME in a file name is just part of the name."""
    monkeypatch.setenv("RUNNER", "cmd")
    assert ct.program_name("C:\\Jobs\\$RUNNER.exe") == "$runner.exe"
    assert ct.window_reason("C:\\Jobs\\$RUNNER.exe", "") is None
    assert ct.program_name("C:\\Jobs\\%RUNNER%.exe") == "cmd.exe"
    assert ct.program_name("%NO_SUCH_VARIABLE_HERE%") == "%no_such_variable_here%.exe"


def test_a_task_name_the_output_encoding_lacks_is_escaped_not_a_crash(monkeypatch):
    task = dict(FOUND[0], TaskName="\u591c\u9593")
    out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252", newline="")
    monkeypatch.setattr(ct.os, "name", "nt")
    monkeypatch.setattr(ct, "read_tasks", lambda: [task])
    monkeypatch.setattr(sys, "stdout", out)
    assert ct.main(["check"]) == 1
    out.flush()
    text = out.buffer.getvalue().decode("cp1252")
    assert "\\u591c\\u9593 (Ready), action 0" in text and "prints no new action" in text


def test_the_task_list_is_read_by_the_system_powershell_by_full_path(monkeypatch):
    """A bare powershell.exe could be another file in the folder check is run from, and its
    answer would be taken as the task list."""
    seen = {}

    class Done:
        returncode, stdout, stderr = 0, b"[]", b""

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return Done()
    monkeypatch.setattr(ct.subprocess, "run", fake_run)
    assert ct.read_tasks() == []
    exe = seen["argv"][0]
    assert ntpath.isabs(exe) and ntpath.basename(exe).lower() == "powershell.exe", exe


def test_quotes_that_come_with_a_variable_are_dropped_from_the_program(monkeypatch):
    monkeypatch.setenv("RUNNER", '"' + CMD + '"')
    assert ct.program_name("%RUNNER%") == "cmd.exe"
    assert "cmd.exe" in ct.window_reason("%RUNNER%", "/c exit 0")
