"""tools/windows/console_tasks.py: which scheduled task actions open a console window on Windows.

The cases are the task actions found on WS1 on 3 Dec 2026, where a blank cmd window and Python
and PowerShell consoles kept taking the focus: a .cmd file, python.exe started directly, and
powershell.exe and pwsh.exe with -WindowStyle Hidden. The control cases are the actions that
showed nothing there: pythonw.exe (with and without run_hidden.py), wscript.exe, and any task in
session 0 (service account, S4U). No test here starts a task or needs Windows.
"""
import json

from tools.windows import console_tasks as ct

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
    for task, action, _reason in ct.find_offenders(WS1):
        exe, args = ct.hidden_action(action["Execute"], action.get("Arguments"), "C:\\r\\run_hidden.py", "C:\\py\\pythonw.exe")
        fixed = dict(task, Actions=[{"Execute": exe, "Arguments": args}])
        assert ct.find_offenders([fixed]) == [], task["TaskName"]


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
