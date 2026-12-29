"""Windows Task Scheduler registration for the autopilot (runs as the current user, only while logged on)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

from ytagent.config import ROOT, get_settings
from ytagent.proc import NO_WINDOW

FOLDER = "Buzzbee"
LEGACY = ["Produce 1", "Produce 2"]  # replaced by one hourly "Produce" task

_TASK = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{description}</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>{repetition}
    </CalendarTrigger>
  </Triggers>
  <Principals><Principal id="Author"><LogonType>InteractiveToken</LogonType>
    <RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Hidden>true</Hidden>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{command}</Command>
      <Arguments>{arguments}</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _pythonw() -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return candidate if candidate.exists() else exe


def tasks() -> list[dict]:
    cfg = get_settings().autopilot
    today = date.today().isoformat()
    every = f"""
      <Repetition><Interval>PT{cfg.ideas_every_hours}H</Interval><Duration>P1D</Duration></Repetition>"""
    out = [{"name": "Ideas", "job": "ideas", "start": f"{today}T00:15:00", "repetition": every,
            "description": f"Buzzbee: collect and score ideas every {cfg.ideas_every_hours} h", "limit": "PT1H"}]
    out.append({"name": "Produce", "job": "produce", "start": f"{today}T{cfg.produce_start}:00", "repetition": f"""
      <Repetition><Interval>PT{cfg.produce_every_hours}H</Interval><Duration>P1D</Duration></Repetition>""",
                "description": f"Buzzbee: make and upload one Short every {cfg.produce_every_hours} h",
                "limit": "PT90M"})  # a slow run just skips the next hour (IgnoreNew)
    weekly = get_settings().long_video
    if weekly.enabled:
        out.append({"name": "Long", "job": "long", "start": f"{today}T{weekly.check_at}:00", "repetition": "",
                    "description": "Buzzbee: weekly long video (daily check: continue it, or start one when due)",
                    "limit": "PT4H"})
    out.append({"name": "Cleanup", "job": "cleanup", "start": f"{today}T{cfg.cleanup_at}:00", "repetition": "",
                "description": "Buzzbee: clear old cache files", "limit": "PT15M"})
    out.append({"name": "Learn", "job": "learn", "start": f"{today}T06:10:00", "repetition": "",
                "description": "Buzzbee: analyse Short performance and adjust the format mix", "limit": "PT15M"})
    out.append({"name": "Review", "job": "review", "start": f"{today}T00:05:00",
                "repetition": """
      <Repetition><Interval>PT10M</Interval><Duration>P1D</Duration></Repetition>""",
                "description": "Buzzbee: publish Shorts you approved in YouTube Studio (every 10 min)",
                "limit": "PT10M"})
    return out


def _delete(name: str) -> bool:
    out = subprocess.run(["schtasks", "/delete", "/tn", name, "/f"], capture_output=True, text=True,
                         creationflags=NO_WINDOW)
    return out.returncode == 0


def install() -> list[str]:
    done = []
    for old in LEGACY:
        _delete(f"{FOLDER}\\{old}")
    for t in tasks():
        xml = _TASK.format(description=escape(t["description"]), start=t["start"], repetition=t["repetition"],
                           limit=t["limit"], command=escape(str(_pythonw())),
                           arguments=f"-m ytagent.cli autopilot run {t['job']}", workdir=escape(str(ROOT)))
        with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-16") as fh:
            fh.write(xml)
            xml_path = fh.name
        name = f"{FOLDER}\\{t['name']}"
        out = subprocess.run(["schtasks", "/create", "/tn", name, "/xml", xml_path, "/f"], capture_output=True,
                             text=True, creationflags=NO_WINDOW)
        Path(xml_path).unlink(missing_ok=True)
        if out.returncode != 0:
            raise RuntimeError(f"schtasks failed for {name}: {out.stderr or out.stdout}")
        done.append(f"{name}: {t['description']}")
    return done


def uninstall() -> list[str]:
    removed = []
    for name in [t["name"] for t in tasks()] + LEGACY:
        if _delete(f"{FOLDER}\\{name}"):
            removed.append(f"{FOLDER}\\{name}")
    return removed


RESULTS = {"0": "OK", "267009": "running now", "267011": "not run yet", "267014": "stopped", "1": "FAILED",
           "2147942402": "FAILED (file not found)", "2147946720": "FAILED (not logged on)"}


def status() -> list[dict]:
    """State of each task: enabled, last run + result in plain words, next run."""
    rows = []
    for t in tasks():
        name = f"{FOLDER}\\{t['name']}"
        out = subprocess.run(["schtasks", "/query", "/tn", name, "/fo", "list", "/v"], capture_output=True,
                             text=True, creationflags=NO_WINDOW)
        pairs = (line.split(":", 1) for line in out.stdout.splitlines() if ":" in line)
        info = {k.strip(): v.strip() for k, v in pairs}
        if out.returncode != 0:
            rows.append({"task": t["name"], "state": "NOT INSTALLED", "last": "-", "result": "-", "next": "-"})
            continue
        code = info.get("Last Result", "")
        rows.append({"task": t["name"], "state": "Disabled" if info.get("Scheduled Task State") == "Disabled"
                     else info.get("Status", "?"), "last": info.get("Last Run Time", "-"),
                     "result": RESULTS.get(code, f"FAILED (code {code})"), "next": info.get("Next Run Time", "-")})
    return rows


def set_enabled(enabled: bool) -> list[str]:
    done = []
    for t in tasks():
        name = f"{FOLDER}\\{t['name']}"
        out = subprocess.run(["schtasks", "/change", "/tn", name, "/enable" if enabled else "/disable"],
                             capture_output=True, text=True, creationflags=NO_WINDOW)
        if out.returncode == 0:
            done.append(name)
    return done


def run_now(job: str) -> bool:
    """Start a task immediately in the background (same way the schedule does)."""
    name = next((f"{FOLDER}\\{t['name']}" for t in tasks() if t["job"] == job), None)
    if name is None:
        return False
    out = subprocess.run(["schtasks", "/run", "/tn", name], capture_output=True, text=True, creationflags=NO_WINDOW)
    return out.returncode == 0
