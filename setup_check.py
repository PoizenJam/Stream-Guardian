"""
Setup check: make sure every scene, source and
transition the settings refer to actually exists in OBS, so a typo or a
renamed scene shows up now rather than during a real outage.

check_setup() is pure: it takes the config and a snapshot of OBS (scene
names, transition names, and a function returning a scene's source names) and
returns human-readable problems. collect_obs_snapshot() gathers that snapshot
from OBSClient; it makes OBS requests, so the main window runs it on a worker
thread.
"""


def check_setup(cfg, scenes: list, transitions: list, sources_of) -> list:
    """Return a list of problem strings (empty when everything checks out).

    scenes: OBS scene names. transitions: OBS transition names.
    sources_of(scene) -> list of source names in that scene (None if unknown).
    """
    problems = []
    known = set(scenes)
    multi = len(cfg.streams()) > 1

    def where(stream):
        return f"[{stream['name']}] " if multi else ""

    ids = {st.get("id") for st in cfg.streams()}
    backups = {(st.get("scenes") or {}).get("backup_stream") for st in cfg.streams()}
    for stream in cfg.streams():
        sc = stream.get("scenes", {})
        backup = sc.get("backup_stream", "")
        if backup:
            target = sc.get("backup_scene", "")
            if backup not in ids or backup == stream.get("id"):
                problems.append(f"{where(stream)}Backup feed: the chosen backup stream no longer exists")
            elif not target:
                problems.append(f"{where(stream)}Backup feed: no backup scene chosen, so the backup is never shown")
            elif target not in known:
                problems.append(f"{where(stream)}Backup feed: scene '{target}' doesn't exist in OBS")
        if stream.get("id") in backups:
            continue  # a backup feed only monitors: its own actions are never used
        for key, label in (("low_bitrate", "Low Bitrate"), ("disconnect", "Disconnect")):
            mode = sc.get(f"{key}_mode", "scene")
            if mode == "scene":
                target = sc.get(f"{key}_scene", "")
                if not target:
                    problems.append(f"{where(stream)}{label} protection: no scene chosen, so it does nothing")
                elif target not in known:
                    problems.append(f"{where(stream)}{label} protection: scene '{target}' doesn't exist in OBS")
            else:
                scene = sc.get(f"{key}_source_scene", "")
                source = sc.get(f"{key}_source_name", "")
                if not scene or not source:
                    problems.append(f"{where(stream)}{label} protection: source toggle not fully set up (scene and source needed)")
                elif scene not in known:
                    problems.append(f"{where(stream)}{label} protection: scene '{scene}' doesn't exist in OBS")
                else:
                    names = sources_of(scene)
                    if names is not None and source not in names:
                        problems.append(f"{where(stream)}{label} protection: source '{source}' isn't in scene '{scene}'")
        for rule in sc.get("scene_overrides") or []:
            if not isinstance(rule, dict):
                continue
            for field, label in (("when_on", "When on"), ("low", "Low bitrate"), ("disconnect", "Disconnect")):
                name = rule.get(field, "")
                if name and name not in known:
                    problems.append(f"{where(stream)}Per-scene target: {label} scene '{name}' doesn't exist in OBS")

    for name in cfg.get("scenes", "whitelist") or []:
        if name not in known:
            problems.append(f"Whitelist: scene '{name}' doesn't exist in OBS")

    if cfg.get("scenes", "use_custom_transition"):
        t = cfg.get("scenes", "transition_name")
        if not t:
            problems.append("Custom transition is on but no transition is chosen")
        elif transitions and t not in transitions:
            problems.append(f"Custom transition '{t}' doesn't exist in OBS")
    return problems


def collect_obs_snapshot(cfg, obs):
    """(scenes, transitions, sources_of) from a connected OBSClient. Source
    lists are fetched only for scenes the config's source toggles use."""
    scenes = obs.get_scenes_sync()
    transitions = obs.get_transitions_sync()
    wanted = set()
    for stream in cfg.streams():
        sc = stream.get("scenes", {})
        for key in ("low_bitrate", "disconnect"):
            if sc.get(f"{key}_mode") == "source" and sc.get(f"{key}_source_scene") in scenes:
                wanted.add(sc[f"{key}_source_scene"])
    cache = {scene: [name for _, name, _ in obs.get_scene_items(scene)] for scene in wanted}
    return scenes, transitions, (lambda scene: cache.get(scene))
