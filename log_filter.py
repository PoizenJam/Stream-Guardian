"""
Sorting Log tab lines into filters. Kept free of Qt so it can be tested.

Log lines are free text, so this keys off the wording the app itself uses
(see bitrate_engine, scene_arbiter and gui/main_window).
"""
import re

_PREFIX = re.compile(r"^\[([^\]]+)\] ")

_PROBLEM = re.compile(
    r"error|failed|could not|couldn't|not found|not connected|retrying|"
    r"problem\(s\) found|bitrate low|disconnected|skipped|flood limit|"
    r"webhook http|auto-switch turned off",
    re.IGNORECASE,
)
_STATE = re.compile(
    r"^(Test: )?Stream (bitrate low|disconnected|back to normal)|^Test |^Switched OBS|"
    r"^Showed source|^Hid source|^Restored source|^Kept scene|^Auto-switch turned|"
    r"^Scene changed manually|^Remote control: auto-switch",
)
_RECOVERY = re.compile(r"Stream back to normal|^Switched OBS back|^Auto-switch turned on")

FILTERS = ("All", "Problems", "State changes")


def classify(message: str) -> dict:
    """stream: the "[Name] " prefix (engines add it with 2+ streams), or "".
    problem / state: which filters the line belongs to.
    tone: "bad", "good" or "" for coloring."""
    m = _PREFIX.match(message)
    stream = m.group(1) if m else ""
    body = message[m.end():] if m else message
    problem = bool(_PROBLEM.search(body))
    state = bool(_STATE.search(body))
    good = bool(_RECOVERY.search(body))
    return {
        "stream": stream,
        "problem": problem and not good,
        "state": state,
        "tone": "good" if good else ("bad" if problem else ""),
    }


def matches(info: dict, message: str, kind: str, stream: str, text: str) -> bool:
    """kind: one of FILTERS. stream: "" for all streams. text: case-insensitive search."""
    if kind == "Problems" and not info["problem"]:
        return False
    if kind == "State changes" and not info["state"]:
        return False
    if stream and info["stream"] != stream:
        return False
    return not text or text.lower() in message.lower()
