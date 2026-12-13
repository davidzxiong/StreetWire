"""StreetWire 定时刷流任务脚本：08:30 盘前 / 14:15 尾盘自动采集 + 加工 + 导出简报。"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

STREETWIRE_DIR = Path(__file__).resolve().parent
if str(STREETWIRE_DIR) not in sys.path:
    sys.path.insert(0, str(STREETWIRE_DIR))

import intel_config as config  # noqa: E402
import intel_llm  # noqa: E402
import intel_pipeline  # noqa: E402
import intel_translator  # noqa: E402
import streetwire  # noqa: E402


def build_schedule_specs(python_exe: str | None = None, script_path: str | Path | None = None) -> list[dict[str, Any]]:
    py = python_exe or sys.executable
    sc = str(Path(script_path or __file__).resolve())
    tr = f'"{py}" "{sc}"'
    return [
        {
            "name": "StreetWire_PreMarket_0830",
            "time": "08:30",
            "days": "MON,TUE,WED,THU,FRI",
            "description": "盘前隔夜海外、Fed/SEC/TruthSocial 与早间电报采集",
            "command": ["schtasks", "/Create", "/TN", "StreetWire_PreMarket_0830", "/TR", tr,
                        "/SC", "WEEKLY", "/D", "MON,TUE,WED,THU,FRI", "/ST", "08:30", "/F"],
        },
        {
            "name": "StreetWire_PreClose_1415",
            "time": "14:15",
            "days": "MON,TUE,WED,THU,FRI",
            "description": "尾盘 14:30 开枪评估窗口前刷新全网传闻与 Price-In 对照",
            "command": ["schtasks", "/Create", "/TN", "StreetWire_PreClose_1415", "/TR", tr,
                        "/SC", "WEEKLY", "/D", "MON,TUE,WED,THU,FRI", "/ST", "14:15", "/F"],
        },
    ]


def run_once(*, headless: bool = True, log_path: Path | None = None) -> dict[str, Any]:
    summary = intel_pipeline.run_fetch(trigger="scheduled", headless=headless)
    cfg = config.load_sources()
    llm_cfg = intel_llm.load_llm_config(cfg)
    try:
        if llm_cfg["enabled"] and llm_cfg["has_api_key"]:
            intel_translator.run_triage(since_hours=24.0, limit=80)
            enrich_res = intel_llm.run_enrichment(mode="llm")
        else:
            enrich_res = intel_llm.run_enrichment(mode="rule")
    except Exception as exc:
        enrich_res = {"mode": "error", "processed": 0, "status": "ERROR", "last_error": f"{type(exc).__name__}: {exc}"}
    count, brief_path = streetwire.export_brief(24, ["T0", "T1", "T2", "T3"], 0)
    log_target = log_path or (config.OUTPUT_DIR / "scheduler.log")
    log_target.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    totals = summary["totals"]
    line = (f"[{ts}] status={summary['status']} fetched={totals['fetched']} new={totals['new']} "
            f"dup={totals['dup_folded']} enrich={enrich_res['mode']}:{enrich_res['processed']} "
            f"brief_items={count} -> {brief_path.name}\n")
    with log_target.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return {"fetch": summary, "enrich": enrich_res, "exported": count, "brief_path": str(brief_path)}


def manage_schtasks(action: str) -> list[dict[str, Any]]:
    specs = build_schedule_specs()
    out: list[dict[str, Any]] = []
    for sp in specs:
        if action == "show" or action == "dry-run":
            out.append({"name": sp["name"], "time": sp["time"], "days": sp["days"],
                        "cmd": subprocess.list2cmdline(sp["command"])})
        elif action == "install":
            p = subprocess.run(sp["command"], capture_output=True, text=True, encoding="utf-8", errors="replace")
            out.append({"name": sp["name"], "returncode": p.returncode, "stdout": p.stdout.strip(), "stderr": p.stderr.strip()})
        elif action == "uninstall":
            cmd = ["schtasks", "/Delete", "/TN", sp["name"], "/F"]
            p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            out.append({"name": sp["name"], "returncode": p.returncode, "stdout": p.stdout.strip(), "stderr": p.stderr.strip()})
    return out


if __name__ == "__main__":
    res = run_once()
    print(f"[StreetWire Scheduled] status={res['fetch']['status']} new={res['fetch']['totals']['new']} exported={res['exported']}")
