"""
"Copy Diagnostics": one paste with what's needed to debug someone's setup.

Contains the app/Python/Qt/OS versions, a summary of each stream, the config
with secrets removed, and the end of the log file. Secrets (passwords, auth
tokens, webhook URLs, the remote control token) are replaced with "<set>" or "" so you can still see
whether they are filled in. The user's home folder and user name are replaced
everywhere, including in log lines.
"""
import copy
import json
import platform
import sys
from datetime import datetime

import app_log
from config_manager import SECRET_KEYS


def redact_config(config: dict) -> dict:
    data = copy.deepcopy(config)

    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k in SECRET_KEYS and isinstance(v, str):
                    node[k] = "<set>" if v else ""
                else:
                    walk(v)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(data)
    return data


def build_report(cfg, app_version: str, obs_connected: bool = None,
                 setup_issues: list = None, log_lines: int = 300) -> str:
    from PyQt6.QtCore import QT_VERSION_STR, PYQT_VERSION_STR

    lines = [
        f"Stream Guardian diagnostics, {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"Version: {app_version}",
        f"Python {platform.python_version()}, Qt {QT_VERSION_STR}, PyQt {PYQT_VERSION_STR}",
        f"OS: {platform.platform()}",
        f"Packaged: {'yes' if getattr(sys, 'frozen', False) else 'no (running from source)'}",
    ]
    if obs_connected is not None:
        lines.append(f"OBS connected: {'yes' if obs_connected else 'no'}")
    lines.append("")
    lines.append("Streams:")
    for s in cfg.streams():
        srs = s.get("srs", {})
        sc = s.get("scenes", {})
        lines.append(
            f"  - {s.get('name')}: {srs.get('backend')} {srs.get('host')}:{srs.get('port')} "
            f"stream='{srs.get('stream_name', '')}', low={sc.get('low_bitrate_mode')}, "
            f"disconnect={sc.get('disconnect_mode')}"
        )
    if setup_issues is not None:
        lines.append("")
        lines.append("Setup check: " + ("no problems found" if not setup_issues else f"{len(setup_issues)} problem(s)"))
        lines.extend(f"  - {msg}" for msg in setup_issues)
    lines.append("")
    lines.append("Config (secrets removed):")
    lines.append(json.dumps(redact_config(cfg.config), indent=2, ensure_ascii=True))
    lines.append("")
    tail = app_log.recent_lines(log_lines)
    lines.append(f"Log (last {len(tail)} lines):")
    lines.extend(tail)
    return app_log.redact_paths("\n".join(lines))
