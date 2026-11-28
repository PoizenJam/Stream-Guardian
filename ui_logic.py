"""
Qt-free logic behind the UI, kept apart so it can be tested directly:
overall status (tray icon, window title, status bar), connection error
wording, the getting-started steps and threshold suggestions.
"""

# WAITING, OBS_IDLE and BACKUP_* are display-only states the window passes:
# a stream that hasn't been live yet, protection paused because OBS isn't
# streaming, and a standby (backup) feed's own problems, which aren't on air
STATE_WORDS = {"NORMAL": "Normal", "LOW_BITRATE": "Low bitrate", "DISCONNECTED": "Disconnected",
               "WAITING": "Waiting for stream", "OBS_IDLE": "OBS not streaming",
               "BACKUP_LOW_BITRATE": "Backup low", "BACKUP_DISCONNECTED": "Backup offline"}
_LEVEL_OF_STATE = {"NORMAL": "ok", "LOW_BITRATE": "low", "DISCONNECTED": "down", "WAITING": "offline",
                   "OBS_IDLE": "offline", "BACKUP_LOW_BITRATE": "offline",
                   "BACKUP_DISCONNECTED": "offline"}
_RANK = {"ok": 0, "offline": 1, "low": 2, "down": 3}


def summarize(streams, obs_connected: bool, autoswitch_on: bool) -> dict:
    """streams: [(name, state)] in display order.

    Returns:
      level:   "ok" | "low" | "down" | "offline" (OBS not connected, or a
               stream waiting to go live)
      paused:  True when auto-switch is off
      title:   window title suffix ("" when there is nothing to report)
      status:  one-line status bar text
      tooltip: multi-line tray tooltip (without the app name)
    """
    level = "ok" if obs_connected else "offline"
    worst = []   # names of the streams at the worst stream level
    worst_level = "ok"
    for name, state in streams:
        sl = _LEVEL_OF_STATE.get(state, "ok")
        if _RANK[sl] > _RANK[worst_level]:
            worst_level, worst = sl, [name]
        elif sl == worst_level and sl != "ok":
            worst.append(name)
    if _RANK[worst_level] > _RANK[level]:
        level = worst_level

    multi = len(streams) > 1
    parts = []
    if worst_level != "ok":
        if worst_level == "offline":
            # Grey states differ in kind, so name each one
            states = dict(streams)
            words = sorted({STATE_WORDS.get(states[n], states[n]) for n in worst})
            word = words[0] if len(words) == 1 else "Not monitoring"
        else:
            word = STATE_WORDS["LOW_BITRATE" if worst_level == "low" else "DISCONNECTED"]
        parts.append(f"{word} ({', '.join(worst)})" if multi else word)
    if not obs_connected:
        parts.append("OBS not connected")
    if not autoswitch_on:
        parts.append("Auto-switch off")
    title = ", ".join(parts)

    stream_bits = [f"{name}: {STATE_WORDS.get(state, state)}" if multi else STATE_WORDS.get(state, state)
                   for name, state in streams]
    obs_bit = "OBS connected" if obs_connected else "OBS not connected"
    switch_bit = "Auto-switch on" if autoswitch_on else "Auto-switch off"
    status = " | ".join([obs_bit, *stream_bits, switch_bit])
    tooltip = "\n".join([*stream_bits, obs_bit, switch_bit])
    return {"level": level, "paused": not autoswitch_on, "title": title,
            "status": status, "tooltip": tooltip}


# (needle, friendly text), checked in order against the lower-cased raw error
_ERROR_HINTS = (
    ("10061", "Not reachable: nothing is listening on that port"),
    ("refused", "Not reachable: nothing is listening on that port"),
    ("cannot connect", "Not reachable: check the host and port"),
    ("10060", "No answer (timed out): check the host and firewall"),
    ("timed out", "No answer (timed out): check the host and firewall"),
    ("timeout", "No answer (timed out): check the host and firewall"),
    ("11001", "Host name not found"),
    ("getaddrinfo", "Host name not found"),
    ("name or service not known", "Host name not found"),
    ("4009", "Wrong password"),
    ("authentication", "Wrong password"),
    ("http 401", "Access denied: check the API secret"),
    ("http 403", "Access denied: check the API secret"),
    ("http 404", "Not found: check the API port and backend"),
    ("ssl", "Secure connection failed"),
)


def friendly_error(raw: str) -> str:
    """Short, plain text for a connection error. The raw text stays useful in
    a tooltip; this is what fits on the status row."""
    low = (raw or "").lower()
    for needle, text in _ERROR_HINTS:
        if needle in low:
            return text
    raw = (raw or "Disconnected").strip()
    return raw if len(raw) <= 48 else raw[:45] + "..."


def setup_steps(obs_ok: bool, ingest_ok: bool, actions_set: bool, rehearsed: bool) -> list:
    """Getting-started checklist as [(text, settings page or "", done)]."""
    return [
        ("Connect to OBS", "OBS", obs_ok),
        ("Connect to your ingest server", "Stream", ingest_ok),
        ("Choose what happens on low bitrate and disconnect", "Protection", actions_set),
        ("Rehearse with Test Low and Test Disconnect", "", rehearsed),
    ]


def _round_to(value: float, step: int) -> int:
    return int(round(value / step) * step)


def suggest_thresholds(session_avg_kbps: float, seconds_of_data: float):
    """Low and disconnect thresholds from a healthy stream's average, or None
    without enough data. Low sits at a quarter of the usual bitrate (3000 kbps
    gives 750, inside the 500 to 800 range the tooltip recommends for adaptive
    bitrate); disconnect at a twentieth, never below 50."""
    if seconds_of_data < 60 or session_avg_kbps < 400:
        return None
    low = max(_round_to(session_avg_kbps * 0.25, 50), 200)
    disc = max(_round_to(session_avg_kbps * 0.05, 10), 50)
    return low, min(disc, low - 50)
