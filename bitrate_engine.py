"""
Bitrate tracking engine.
Maintains rolling window, computes averages, manages threshold state machine,
and triggers scene switches / source visibility toggles via OBS client.
Includes webhook notification dispatch; audio alerts are requested through
the play_audio signal and played by the GUI thread.

Threading: MainWindow moves this object to the engine QThread, so OBS
requests made here can't freeze the window. Everything the GUI asks
of the engine goes through the @pyqtSlot methods below via queued signals;
the GUI reads engine data only from the stats_updated payload.
"""
import time
import csv
import os
import threading
from collections import deque
from enum import Enum, auto
from pathlib import Path
from datetime import datetime, timezone

import numpy as np
import requests as http_requests

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from config_manager import APP_NAME, APP_INTERNAL_NAME
from scene_arbiter import SceneArbiter, SEVERITY

# Simulated outages end on their own after this long, in case End Test is forgotten
TEST_MODE_MAX_S = 120

WEBHOOK_WINDOW_S = 600


class WebhookGate:
    """Flood limit for webhook posts, shared by every stream (they usually
    post to the same channel). At most `limit` posts per 10 minutes; skipped
    alerts are counted and mentioned in the next post that goes out."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sent = deque()
        self._suppressed = 0

    def admit(self, message: str, limit: int, now: float = None):
        """The message to send (possibly with a skipped-count note), or None."""
        now = time.time() if now is None else now
        with self._lock:
            while self._sent and now - self._sent[0] >= WEBHOOK_WINDOW_S:
                self._sent.popleft()
            if limit and len(self._sent) >= limit:
                self._suppressed += 1
                return None
            self._sent.append(now)
            if self._suppressed:
                n, self._suppressed = self._suppressed, 0
                message += f" ({n} earlier alert{'s' if n != 1 else ''} not sent: flood limit)"
            return message


WEBHOOK_GATE = WebhookGate()


class StreamState(Enum):
    NORMAL = auto()
    LOW_BITRATE = auto()
    DISCONNECTED = auto()


# Log wording for states and the state keys used in config
STATE_LOG = {StreamState.NORMAL: "back to normal", StreamState.LOW_BITRATE: "bitrate low",
             StreamState.DISCONNECTED: "disconnected"}
KEY_WORDS = {"low_bitrate": "low bitrate", "disconnect": "disconnect"}


def format_duration(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m"
    if m:
        return f"{m}m{s:02d}s"
    return f"{s}s"


class BitrateEngine(QObject):
    """Core bitrate analysis, scene-switching / source toggling, alerts."""

    state_changed = pyqtSignal(str, str)  # new_state, old_state
    stats_updated = pyqtSignal(dict)  # {current, average, ..., "graph": [(t, kbps, state, test)], "link": {...}}
    scene_switch_triggered = pyqtSignal(str, str)  # new_scene, reason
    source_toggle_triggered = pyqtSignal(str, str, bool, str)  # scene, source, visible, reason
    log_entry = pyqtSignal(str)  # log message
    play_audio = pyqtSignal(str, int)  # file path, volume 0-100 (played on the GUI thread)
    test_mode_changed = pyqtSignal(str)  # "" when no test, else "LOW_BITRATE" / "DISCONNECTED"

    def __init__(self, config_manager, obs_client, arbiter: SceneArbiter = None, parent=None):
        """config_manager: a StreamConfig (one stream's view) or, for a
        single stream, the ConfigManager itself. arbiter: the SceneArbiter
        shared by all streams; a private one is made if not given."""
        super().__init__(parent)
        self.cfg = config_manager
        self.obs = obs_client
        self.stream_id = getattr(config_manager, "id", "main")
        self.webhook_gate = WEBHOOK_GATE
        # Set True by the main window when more than one stream is monitored
        self.prefix_logs = False
        if arbiter is None:
            arbiter = SceneArbiter(obs_client, parent=self)
            arbiter.log_entry.connect(self._log)
        self.arbiter = arbiter

        # Rolling data
        self._history = deque()  # (timestamp, bitrate_kbps)
        self._graph_history = deque()  # (time, kbps, state name, is test)
        # Matches the dashboard Graph Window maximum (600 s)
        self._max_graph_seconds = 600

        # SRT link stats, per poll: (timestamp, packets_received_delta,
        # packets_lost_delta, packets_dropped_delta, rtt_ms)
        self._link_history = deque()
        self._link_available = False
        self._link_summary = {"available": False}

        # State machine
        self._state = StreamState.NORMAL
        self._last_switch_time = 0.0
        self._grace_start = 0.0
        self._in_grace = False
        self._recovery_start = 0.0
        self._in_recovery = False

        # Scene switching and restoring is done by the (shared) SceneArbiter

        # Source visibility restore tracking
        # Stores {state_name: (scene, source, original_visibility)} for undo
        self._source_restore = {}

        # Whether the OBS action for the current protection state has been
        # carried out. False when OBS was down, the scene was whitelisted, or
        # the request failed; _reconcile() retries until it succeeds.
        self._action_applied = True
        self._last_action_attempt = 0.0

        # Manual override (auto-switch OFF). Deliberately not persisted: a
        # restart always comes back with protection active.
        self._override = False

        # Test mode (simulated outage from the dashboard buttons)
        self._test_state = None  # StreamState being simulated, or None
        self._test_until = 0.0
        self._period_is_test = False  # current state period started as a test

        # De-duplicates repeated log lines (cooldown, whitelist, OBS down)
        self._last_once_msg = ""

        # Recent stats for stability check (populated each evaluate)
        self._last_std = 0.0
        self._last_avg = 0.0

        # Authoritative stream-online state from the ingest server. Defaults
        # to True so we don't trigger a false disconnect before the first
        # poll arrives.
        self._stream_online = True
        # Before the stream has been live once (pre-show), an offline stream
        # is "waiting", not disconnected: no OBS action, alert or drop
        self._ever_online = False
        self._waiting_logged = False

        # OBS stream output, for "only protect while OBS is streaming"
        self._obs_streaming = bool(getattr(obs_client, "is_streaming", False))
        self._idle_logged = ""
        # True while this stream's protection shows its backup feed's scene
        self._using_backup = False

        # Logging
        self._log_file = None
        self._csv_writer = None
        self._pending_event = ""  # written into the next CSV row's event column

        self._reset_session_stats()

    def _reset_session_stats(self):
        now = time.time()
        self._session_start = now
        self._total_samples = 0
        self._total_bitrate = 0.0
        self._peak_bitrate = 0.0
        self._min_bitrate = float("inf")
        self._drop_count = 0
        # Real (non-test) seconds spent in each state, and outage tracking
        self._time_in_state = {s: 0.0 for s in StreamState}
        self._accum_from = now  # start of the not-yet-accumulated part of the current period
        self._outage_start = None if self._state == StreamState.NORMAL else now
        self._longest_outage = 0.0

    @property
    def stream_name(self) -> str:
        return getattr(self.cfg, "name", "Main")

    def _log(self, msg: str):
        self.log_entry.emit(f"[{self.stream_name}] {msg}" if self.prefix_logs else msg)

    # --- Audio ---

    def _play_audio(self, file_path: str):
        """Ask the GUI thread to play an alert sound (QMediaPlayer must live there)."""
        if not file_path or not os.path.isfile(file_path):
            return
        self.play_audio.emit(file_path, int(self.cfg.get("notifications", "audio_volume")))

    # --- Webhook ---

    def _send_webhook(self, message: str):
        """Send a Discord/generic webhook notification in a background thread."""
        url = self.cfg.get("notifications", "webhook_url")
        if not url:
            return

        def _post():
            try:
                # Discord webhook format
                if "discord.com/api/webhooks" in url:
                    payload = {"content": message, "username": APP_NAME}
                else:
                    # Generic webhook (Slack-compatible)
                    payload = {
                        "text": message,
                        "source": APP_NAME,
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    }
                resp = http_requests.post(
                    url, json=payload, timeout=10,
                    headers={"Content-Type": "application/json"},
                )
                if resp.status_code >= 400:
                    self._log(f"Webhook HTTP {resp.status_code}")
            except Exception as e:
                self._log(f"Webhook error: {e}")

        threading.Thread(target=_post, daemon=True).start()

    def _fire_notifications(self, new_state: StreamState, avg_kbps: float, test: bool = False):
        """Dispatch audio and webhook notifications for a state transition.
        Tests play the sounds (so they can be checked) but never send webhooks,
        so a rehearsal doesn't alert a Discord channel."""
        if self.is_backup_feed and not test:
            return  # a standby feed's ups and downs aren't alerts
        audio_enabled = self.cfg.get("notifications", "audio_alerts")
        webhook_enabled = self.cfg.get("notifications", "webhook_enabled") and not test

        bitrate_str = f"{avg_kbps:.0f}"
        keys = {
            StreamState.LOW_BITRATE: ("audio_low_bitrate", "webhook_low_bitrate_msg"),
            StreamState.DISCONNECTED: ("audio_disconnect", "webhook_disconnect_msg"),
            StreamState.NORMAL: ("audio_recovery", "webhook_recovery_msg"),
        }
        audio_key, msg_key = keys[new_state]
        if audio_enabled:
            # This stream's own sound if set, else the shared one
            self._play_audio(self._alert_value(audio_key))
        if webhook_enabled:
            msg = self._alert_value(msg_key)
            msg = msg.replace("{bitrate}", bitrate_str).replace("{stream}", self.stream_name)
            limit = int(self.cfg.get("notifications", "webhook_max_per_10min") or 0)
            admitted = self.webhook_gate.admit(msg, limit)
            if admitted is None:
                self._log_once(f"Webhook skipped: more than {limit} alerts in 10 minutes (flood limit)")
            else:
                self._send_webhook(admitted)

    def _alert_value(self, key: str) -> str:
        """Per-stream alert override (blank = use the shared setting)."""
        try:
            own = self.cfg.get("alerts", key)
        except (KeyError, TypeError):
            own = ""
        return own or self.cfg.get("notifications", key)

    # --- Properties (thread-safe enough for tests and post-shutdown reads) ---

    @property
    def state(self) -> StreamState:
        return self._state

    @property
    def graph_data(self):
        return list(self._graph_history)

    @property
    def test_state(self):
        return self._test_state

    # --- Slots (called from the GUI thread through queued signals) ---

    @pyqtSlot(bool)
    def set_override(self, enabled: bool):
        """Manual override: True stops all automatic OBS actions."""
        self._override = bool(enabled)
        # Timers started before the pause would otherwise fire instantly on resume
        self._in_grace = False
        self._in_recovery = False

    @pyqtSlot(bool)
    def set_logging(self, enabled: bool):
        self.stop_logging()
        if enabled:
            self.start_logging()

    @pyqtSlot()
    def reset_session(self):
        """Reset session statistics only. The state machine and any pending
        scene/source restores are kept, so resetting mid-outage can't leave
        OBS stuck on the BRB scene."""
        self.log_summary()
        self._reset_session_stats()
        self._history.clear()
        self._graph_history.clear()

    @pyqtSlot()
    def retire(self):
        """The stream was removed in Settings: undo its OBS actions (release
        its scene request, restore sources), log its summary, close its CSV."""
        self._test_state = None
        self._restore_all()
        self.log_summary()
        self.stop_logging()

    @pyqtSlot(str)
    def simulate(self, kind: str):
        """Rehearse the protection setup. kind: "low", "disconnect", or "" to end.

        A test transition skips the grace period and cooldown, is not counted
        in session stats, sends no webhooks, and ends automatically after
        TEST_MODE_MAX_S. Real evaluation is paused while a test runs."""
        now = time.time()
        if kind in ("low", "disconnect"):
            target = StreamState.LOW_BITRATE if kind == "low" else StreamState.DISCONNECTED
            self._test_state = target
            self._test_until = now + TEST_MODE_MAX_S
            self._log(
                f"Test: simulating {'low bitrate' if kind == 'low' else 'a disconnect'} "
                f"(ends automatically after {TEST_MODE_MAX_S}s)"
            )
            if self._state != target:
                self._transition_to(target, now, self._last_avg, test=True)
            self.test_mode_changed.emit(target.name)
        else:
            self._end_test(now, "ended")

    def _end_test(self, now: float, how: str):
        if self._test_state is None:
            return
        self._test_state = None
        self._log(f"Test {how}, returning to normal")
        if self._state != StreamState.NORMAL:
            self._transition_to(StreamState.NORMAL, now, self._last_avg, test=True)
        self._in_grace = False
        self._in_recovery = False
        self.test_mode_changed.emit("")

    # --- Main processing ---

    @pyqtSlot(float, float, float)
    def process_bitrate(self, total_kbps: float, video_kbps: float, audio_kbps: float):
        """Process a new bitrate sample. Called on every ingest poll."""
        now = time.time()

        # Update history
        self._history.append((now, total_kbps))

        # Trim history to averaging window
        window_s = self.cfg.get("thresholds", "averaging_window_s")
        cutoff = now - window_s
        while self._history and self._history[0][0] < cutoff:
            self._history.popleft()
        while self._link_history and self._link_history[0][0] < cutoff:
            self._link_history.popleft()

        # Trim graph history
        graph_cutoff = now - self._max_graph_seconds
        while self._graph_history and self._graph_history[0][0] < graph_cutoff:
            self._graph_history.popleft()

        # Compute stats
        if self._history:
            values = [v for _, v in self._history]
            avg = sum(values) / len(values)
            std = float(np.std(values)) if len(values) > 1 else 0.0
        else:
            avg = 0.0
            std = 0.0
        self._last_std = std
        self._last_avg = avg
        self._link_summary = self._summarize_link()

        # Session stats
        self._total_samples += 1
        self._total_bitrate += total_kbps
        self._peak_bitrate = max(self._peak_bitrate, total_kbps)
        if total_kbps > 0:
            self._min_bitrate = min(self._min_bitrate, total_kbps)

        session_avg = self._total_bitrate / self._total_samples if self._total_samples else 0

        # Test mode safety net
        if self._test_state is not None and now >= self._test_until:
            self._end_test(now, f"timed out after {TEST_MODE_MAX_S}s")

        waiting = self.waiting
        if waiting and not self._waiting_logged:
            self._waiting_logged = True
            self._log("Waiting for the stream to go live before protecting it")
        idle = "waiting" if waiting else self._obs_idle()
        if idle == "obs_not_streaming":
            if self._idle_logged != idle:
                self._log("OBS isn't streaming: protection paused until it starts")
            if self._state != StreamState.NORMAL and self._test_state is None:
                self._stand_down(now)
        elif self._idle_logged == "obs_not_streaming":
            self._log("OBS is streaming: protection is active")
        self._idle_logged = idle

        # Run state machine unless manual override or a test is active
        if not self._override:
            if self._test_state is None and not idle:
                self._evaluate_thresholds(avg, now)
            self._reconcile(now)

        self.arbiter.feed_health[self.stream_id] = (
            self._ever_online and self._stream_online and self._state == StreamState.NORMAL
            and self._test_state is None)

        # Recorded after evaluation so the point carries the state it caused
        self._graph_history.append((now, total_kbps, self._state.name, self._test_state is not None))

        stats = {
            "current_kbps": total_kbps,
            "video_kbps": video_kbps,
            "audio_kbps": audio_kbps,
            "average_kbps": avg,
            "std_kbps": std,
            "state": self._state.name,
            "waiting": waiting,
            "idle": idle,
            "backup_feed": self.is_backup_feed,
            "test": self._test_state.name if self._test_state else "",
            "session_avg_kbps": session_avg,
            "session_peak_kbps": self._peak_bitrate,
            "session_min_kbps": self._min_bitrate if self._min_bitrate != float("inf") else 0,
            "session_drops": self._drop_count,
            "uptime_s": now - self._session_start,
            "samples_in_window": len(self._history),
            "link": dict(self._link_summary),
            "stream_id": self.stream_id,
            "stream_name": self.stream_name,
            # Snapshot for the graph: the GUI must not iterate the live deque
            # from another thread.
            "graph": list(self._graph_history),
        }
        self.stats_updated.emit(stats)

        # Log
        self._write_log(now, total_kbps, avg, self._state.name)

    @pyqtSlot(bool, str)
    def set_stream_online(self, online: bool, stream_id: str = ""):
        """Connected straight to ingest_client.stream_online. Authoritative
        ingest-side indication of whether a publisher is currently connected.
        Used by the false-positive-aware disconnect logic; every backend
        (Oryx, MediaMTX, generic) emits it."""
        online = bool(online)
        if online and not self._ever_online:
            self._ever_online = True
            if self._waiting_logged:
                # Session stats start with the show, not with the pre-show wait
                self._reset_session_stats()
                self._log("Stream is live: protection is active")
        if online and not self._stream_online:
            # Publisher just came back: drop the offline zeros from the
            # averaging window, otherwise recovery detours through LOW_BITRATE
            # (BRB -> Low Bitrate scene -> live) until they age out.
            self._history.clear()
            self._link_history.clear()
        self._stream_online = online

    @pyqtSlot(bool)
    def set_obs_streaming(self, active: bool):
        """Connected to OBSClient.streaming_changed."""
        self._obs_streaming = bool(active)

    def _obs_idle(self) -> str:
        if self._test_state is None and self.cfg.get("obs", "only_while_streaming") \
                and not self._obs_streaming:
            return "obs_not_streaming"
        return ""

    def _stand_down(self, now: float):
        """OBS stopped streaming mid-outage: undo protection without alerts.
        The outage ends here for the session stats."""
        self._accumulate_time(now)
        if self._outage_start is not None:
            self._longest_outage = max(self._longest_outage, now - self._outage_start)
            self._outage_start = None
        old = self._state
        self._state = StreamState.NORMAL
        self._in_grace = False
        self._in_recovery = False
        self._action_applied = True
        self._restore_all()
        self.state_changed.emit(StreamState.NORMAL.name, old.name)

    # --- Backup feed ---

    def _all_streams(self) -> list:
        return getattr(self.cfg, "root", self.cfg).streams()

    def _stream_name_of(self, sid: str) -> str:
        return next((s.get("name", sid) for s in self._all_streams() if s.get("id") == sid), sid)

    @property
    def is_backup_feed(self) -> bool:
        """Another stream uses this one as its backup: it only monitors."""
        return any(s.get("id") != self.stream_id
                   and (s.get("scenes") or {}).get("backup_stream") == self.stream_id
                   for s in self._all_streams())

    def _backup_scene_now(self, state: StreamState) -> str:
        """The backup scene to show for this state, or "" (no backup set up,
        not wanted for this state, or the backup isn't healthy right now)."""
        sid = self.cfg.get("scenes", "backup_stream")
        scene = self.cfg.get("scenes", "backup_scene")
        if not sid or not scene or sid == self.stream_id:
            return ""
        if state == StreamState.LOW_BITRATE and not self.cfg.get("scenes", "backup_on_low"):
            return ""
        if state == StreamState.NORMAL:
            return ""
        return scene if self.arbiter.feed_health.get(sid) else ""

    @property
    def waiting(self) -> bool:
        """True until the ingest server first reports the stream live, when
        the stream's "wait for the stream to go live" setting is on."""
        return (not self._ever_online and self._test_state is None
                and bool(self.cfg.get("thresholds", "wait_for_first_publish")))

    @pyqtSlot(dict)
    def set_link_stats(self, stats: dict):
        """Connected to ingest_client.link_stats. stats is either
        {"available": False} or per-poll deltas:
        {"available": True, "received": n, "lost": n, "dropped": n, "rtt_ms": x,
        "loss_known": bool} (loss_known False: the server reports RTT only)."""
        if not stats.get("available"):
            self._link_available = False
            self._link_history.clear()
            return
        self._link_available = True
        self._link_history.append((
            time.time(),
            max(int(stats.get("received", 0)), 0),
            max(int(stats.get("lost", 0)), 0),
            max(int(stats.get("dropped", 0)), 0),
            float(stats.get("rtt_ms", 0.0)),
            bool(stats.get("loss_known", True)),
        ))

    def _summarize_link(self) -> dict:
        """Loss and drop percentages over the averaging window, latest RTT."""
        if not self._link_available or not self._link_history:
            return {"available": False}
        known = [h for h in self._link_history if h[5]]
        rtt = self._link_history[-1][4]
        if not known:
            return {"available": True, "loss_pct": None, "drop_pct": None, "rtt_ms": rtt}
        received = sum(h[1] for h in known)
        lost = sum(h[2] for h in known)
        dropped = sum(h[3] for h in known)
        total = received + lost
        return {
            "available": True,
            "loss_pct": (lost / total * 100.0) if total else 0.0,
            "drop_pct": (dropped / total * 100.0) if total else 0.0,
            "rtt_ms": rtt,
        }

    def _link_problem(self, for_disconnect: bool = False) -> str:
        """Reason text if SRT link quality crosses a configured limit, else "".
        for_disconnect checks the round-trip time that counts as disconnected."""
        link = self._link_summary
        if not link.get("available"):
            return ""
        if for_disconnect:
            limit = self.cfg.get("thresholds", "max_rtt_disconnect_ms") or 0
            if limit > 0 and link["rtt_ms"] > limit:
                return f"round-trip time {link['rtt_ms']:.0f} ms, disconnect limit {limit} ms"
            return ""
        max_loss = self.cfg.get("thresholds", "max_packet_loss_pct")
        max_rtt = self.cfg.get("thresholds", "max_rtt_ms")
        if max_loss > 0 and link["loss_pct"] is not None and link["loss_pct"] > max_loss:
            return f"packet loss {link['loss_pct']:.1f}%, limit {max_loss}%"
        if max_rtt > 0 and link["rtt_ms"] > max_rtt:
            return f"round-trip time {link['rtt_ms']:.0f} ms, limit {max_rtt} ms"
        return ""

    def _target_state(self, avg_kbps: float) -> StreamState:
        low_thresh = self.cfg.get("thresholds", "low_bitrate_kbps")
        disc_thresh = self.cfg.get("thresholds", "disconnect_kbps")
        trust_offline = self.cfg.get("thresholds", "trust_ingest_offline_for_disconnect")
        adaptive_floor = self.cfg.get("thresholds", "adaptive_floor_kbps")
        cv_thresh = self.cfg.get("thresholds", "stability_cv_threshold")

        # DISCONNECTED:
        #   - With trust_ingest_offline on (default), only when the ingest
        #     server reports the stream is gone. This is the authoritative
        #     signal and avoids the false positive where an adaptive encoder
        #     (Moblin SRT, x264 capped CRF, etc.) legitimately drops bitrate
        #     on a static or dark scene.
        #   - Otherwise, legacy behaviour: bitrate below the disconnect threshold.
        #
        # LOW_BITRATE:
        #   - avg < low threshold, BUT suppressed if the stream looks like a
        #     stable adaptive coast: avg >= adaptive_floor AND coefficient of
        #     variation (std/avg) < cv_thresh. A real network problem produces
        #     erratic bitrate (high CV); a static scene at low encoder cost
        #     produces a smooth low plateau (low CV).
        #   - OR the SRT link is in trouble (packet loss / RTT limits, off by
        #     default). Not subject to the adaptive suppression: loss is a
        #     network problem regardless of what the encoder is doing.
        if trust_offline:
            disconnected = not self._stream_online
        else:
            disconnected = avg_kbps < disc_thresh

        if disconnected or self._link_problem(for_disconnect=True):
            return StreamState.DISCONNECTED
        if self._link_problem():
            return StreamState.LOW_BITRATE
        if avg_kbps < low_thresh:
            if (
                adaptive_floor > 0
                and avg_kbps >= adaptive_floor
                and avg_kbps > 0
                and (self._last_std / avg_kbps) < cv_thresh
            ):
                return StreamState.NORMAL
            return StreamState.LOW_BITRATE
        return StreamState.NORMAL

    def _evaluate_thresholds(self, avg_kbps: float, now: float):
        grace_s = self.cfg.get("thresholds", "grace_period_s")
        recovery_s = self.cfg.get("thresholds", "recovery_delay_s")
        target = self._target_state(avg_kbps)

        # Timers are started and checked in the same call, so a 0 s grace or
        # recovery fires immediately. Timers are only cleared once the
        # transition actually happens: if the cooldown blocks it, the next
        # sample retries straight away instead of waiting a full grace period
        # again.

        if self._state == StreamState.NORMAL:
            if target == StreamState.NORMAL:
                self._in_grace = False
                return
            if not self._in_grace:
                self._in_grace = True
                self._grace_start = now
            if now - self._grace_start < grace_s:
                return
            if self._transition_to(target, now, avg_kbps):
                self._in_grace = False
            return

        # In a protection state
        if target == self._state:
            self._in_recovery = False
            return

        if self._state == StreamState.LOW_BITRATE and target == StreamState.DISCONNECTED:
            # Escalation is immediate: the stream is already known to be in trouble
            if self._transition_to(target, now, avg_kbps):
                self._in_recovery = False
            return

        # Moving to a less severe state (LOW->NORMAL, DISC->NORMAL, DISC->LOW)
        if not self._in_recovery:
            self._in_recovery = True
            self._recovery_start = now
        if now - self._recovery_start < recovery_s:
            return
        if self._transition_to(target, now, avg_kbps):
            self._in_recovery = False

    def _log_once(self, msg: str):
        if msg != self._last_once_msg:
            self._last_once_msg = msg
            self._log(msg)


    def _accumulate_time(self, now: float):
        """Credit time since the last accumulation to the current state, unless
        the current period is a test."""
        if not self._period_is_test:
            self._time_in_state[self._state] += max(now - self._accum_from, 0.0)
        self._accum_from = now

    def _transition_to(self, new_state: StreamState, now: float, avg_kbps: float,
                       test: bool = False) -> bool:
        """Change state and run the matching OBS action. Returns False if the
        cooldown blocked it (state unchanged). Test transitions skip the
        cooldown, don't start one, and are kept out of session stats."""
        old_state = self._state
        cooldown_s = self.cfg.get("thresholds", "cooldown_s")
        since_last = now - self._last_switch_time
        # Cooldown exists to stop flapping. It must not keep a disconnected
        # stream on the low-bitrate scene, so LOW -> DISCONNECTED bypasses it.
        escalation = old_state == StreamState.LOW_BITRATE and new_state == StreamState.DISCONNECTED

        if since_last < cooldown_s and not escalation and not test:
            # Stable text so _log_once prints it once per blocked transition
            self._log_once(
                f"Cooldown: waiting {cooldown_s}s since the last switch before "
                f"acting on '{STATE_LOG[new_state]}'"
            )
            return False

        self._last_once_msg = ""
        reason = ""
        if not test and new_state == StreamState.LOW_BITRATE:
            reason = self._link_problem()
        elif not test and new_state == StreamState.DISCONNECTED:
            reason = self._link_problem(for_disconnect=True)
        self._log(
            f"{'Test: ' if test else ''}Stream {STATE_LOG[new_state]} "
            f"(average {avg_kbps:.0f} kbps" + (f", {reason}" if reason else "") + ")"
        )

        # Session bookkeeping (real transitions only)
        self._accumulate_time(now)
        if not test:
            if old_state == StreamState.NORMAL and new_state != StreamState.NORMAL:
                self._drop_count += 1
                self._outage_start = now
            elif new_state == StreamState.NORMAL and self._outage_start is not None:
                self._longest_outage = max(self._longest_outage, now - self._outage_start)
                self._outage_start = None
        self._period_is_test = test and new_state != StreamState.NORMAL
        self._pending_event = f"{'TEST ' if test else ''}{old_state.name}->{new_state.name}"

        self._state = new_state
        if not test:
            self._last_switch_time = now

        if new_state == StreamState.NORMAL:
            self._action_applied = True
            self._using_backup = False
            self._restore_all()
        else:
            if old_state != StreamState.NORMAL:
                # Leaving one protection state for the other: undo its source
                # toggle first. Scene handling happens in _apply_protection.
                self._undo_source_toggle(old_state.name)
            self._action_applied = False
            self._apply_protection(now)

        self._fire_notifications(new_state, avg_kbps, test=test)
        self._notify_obs(new_state, old_state, avg_kbps, test)
        self.state_changed.emit(new_state.name, old_state.name)
        return True

    def _notify_obs(self, new_state: StreamState, old_state: StreamState, avg_kbps: float, test: bool):
        """obs-websocket CustomEvent for other tools, and a recording chapter."""
        if not self.obs.is_connected:
            return
        if self.cfg.get("integrations", "obs_custom_event"):
            self.obs.broadcast_event({
                "source": APP_INTERNAL_NAME,
                "event": "state_changed",
                "stream": self.stream_name,
                "state": new_state.name,
                "previous": old_state.name,
                "test": bool(test),
                "avg_kbps": round(avg_kbps),
            })
        if not test and self.cfg.get("integrations", "record_chapters"):
            ok, why = self.obs.add_record_chapter(f"{self.stream_name}: {new_state.name}")
            if not ok and why:
                self._log_once(f"Recording chapter not added: {why}")

    # --- OBS actions ---

    def _state_key(self, state: StreamState) -> str:
        return "low_bitrate" if state == StreamState.LOW_BITRATE else "disconnect"

    def _reconcile(self, now: float):
        """Retry OBS work that could not be done at transition time: OBS was
        disconnected, the request failed, or the streamer was on a whitelisted
        scene. Throttled so a persistent failure doesn't hammer OBS."""
        if now - self._last_action_attempt < 3.0 or not self.obs.is_connected:
            return
        if self.arbiter.pending:
            self._last_action_attempt = now
            self.arbiter.reconcile()
        if self._state != StreamState.NORMAL:
            if not self._action_applied:
                self._apply_protection(now)
            elif bool(self._backup_scene_now(self._state)) != self._using_backup \
                    and not self.is_backup_feed:
                name = self._stream_name_of(self.cfg.get("scenes", "backup_stream"))
                self._log(f"Backup feed '{name}' is {'healthy' if not self._using_backup else 'no longer healthy'}")
                self._apply_protection(now)
        elif self.arbiter.holds(self.stream_id) or self._source_restore:
            self._last_action_attempt = now
            self._restore_all()

    def _apply_protection(self, now: float):
        self._last_action_attempt = now
        key = self._state_key(self._state)

        if self.is_backup_feed:
            # A standby feed dropping is not an on-air problem
            self._action_applied = True
            return

        if not self.obs.is_connected:
            self._log_once(f"OBS not connected: the {KEY_WORDS[key]} action will run when it reconnects")
            return

        current = self.obs.current_scene
        whitelist = self.cfg.get("scenes", "whitelist")
        # Whitelist only blocks leaving the streamer's own scene. Once the
        # arbiter has switched away, moving between protection scenes is fine.
        if current in whitelist and not self.arbiter.active:
            self._log_once(
                f"Scene '{current}' is whitelisted: the {KEY_WORDS[key]} action waits until you change scenes"
            )
            return

        backup_scene = self._backup_scene_now(self._state)
        if backup_scene:
            # The backup is healthy: show it instead of the protection action
            self._undo_source_toggle(self._state.name)
            ok = self._execute_backup_switch(key, backup_scene)
            self._using_backup = ok
            self._action_applied = ok
            if ok:
                self._last_once_msg = ""
            return
        self._using_backup = False

        mode = self.cfg.get("scenes", f"{key}_mode")
        if mode == "source":
            # A previous scene-mode state may have switched away; go back to
            # the streamer's scene before applying an in-scene toggle.
            if not self._restore_saved_scene():
                return
            ok = self._execute_source_toggle(key)
        else:
            ok = self._execute_scene_switch(key)
        self._action_applied = ok
        if ok:
            self._last_once_msg = ""

    def _scene_target(self, state_key: str) -> str:
        """Target scene for this state, honouring per-scene targets: if the
        streamer was on a scene listed in scene_overrides, use its target."""
        origin = self.arbiter.original_scene if self.arbiter.active else self.obs.current_scene
        short = "low" if state_key == "low_bitrate" else "disconnect"
        for rule in self.cfg.get("scenes", "scene_overrides") or []:
            if isinstance(rule, dict) and rule.get("when_on") == origin and rule.get(short):
                return rule[short]
        return self.cfg.get("scenes", f"{state_key}_scene")

    def _execute_scene_switch(self, state_key: str) -> bool:
        """Ask the arbiter to show this state's scene. True when done or when
        there is nothing to do."""
        target_scene = self._scene_target(state_key)
        reason = "Low bitrate" if state_key == "low_bitrate" else "Disconnect"

        if not target_scene:
            self._log_once(f"No {KEY_WORDS[state_key]} scene is set, so nothing was switched (Settings > Protection)")
            return True

        before = self.obs.current_scene
        label = f"{self.stream_name}: {reason}" if self.prefix_logs else reason
        if not self.arbiter.request(self.stream_id, target_scene, SEVERITY[state_key], label):
            self._log_once(f"Could not switch OBS to scene '{target_scene}'; retrying")
            return False

        now_on = self.obs.current_scene
        if now_on == target_scene and before != target_scene:
            self.scene_switch_triggered.emit(target_scene, reason)
            self._log(f"Switched OBS to scene '{target_scene}'")
        elif now_on == target_scene:
            self._log(f"OBS is already on scene '{target_scene}'")
        else:
            self._log(f"Kept scene '{now_on}' instead of '{target_scene}': another stream has a worse problem")
        return True

    def _execute_backup_switch(self, state_key: str, scene: str) -> bool:
        backup_name = self._stream_name_of(self.cfg.get("scenes", "backup_stream"))
        label = f"{self.stream_name}: backup feed {backup_name}"
        before = self.obs.current_scene
        if not self.arbiter.request(self.stream_id, scene, SEVERITY[state_key], label):
            self._log_once(f"Could not switch OBS to backup scene '{scene}'; retrying")
            return False
        if self.obs.current_scene == scene and before != scene:
            self._log(f"Switched OBS to backup scene '{scene}' (backup feed '{backup_name}' is healthy)")
        elif self.obs.current_scene != scene:
            self._log(f"Kept scene '{self.obs.current_scene}' instead of backup scene '{scene}': "
                      "another stream has a worse problem")
        return True

    def _execute_source_toggle(self, state_key: str) -> bool:
        """Show or hide the configured source for this state. True when done
        or when nothing is configured."""
        scene = self.cfg.get("scenes", f"{state_key}_source_scene")
        source = self.cfg.get("scenes", f"{state_key}_source_name")
        action = self.cfg.get("scenes", f"{state_key}_source_action")
        state_name = "LOW_BITRATE" if state_key == "low_bitrate" else "DISCONNECTED"

        if not scene or not source:
            self._log_once(f"No {KEY_WORDS[state_key]} source is set, so nothing was changed (Settings > Protection)")
            return True

        current_vis = self.obs.get_source_visibility(scene, source)
        if current_vis is None:
            self._log_once(f"Source '{source}' not found in scene '{scene}'; retrying")
            return False

        target_vis = (action == "show")
        # Keep the first recorded original so a retry doesn't save our own change
        self._source_restore.setdefault(state_name, (scene, source, current_vis))

        if not self.obs.set_source_visibility(scene, source, target_vis):
            self._log_once(f"Could not {'show' if target_vis else 'hide'} '{source}' in scene '{scene}'; retrying")
            return False

        self.source_toggle_triggered.emit(scene, source, target_vis, state_name)
        self._log(f"{'Showed' if target_vis else 'Hid'} source '{source}' in scene '{scene}'")
        return True

    def _restore_all(self):
        """Undo every outstanding protection action."""
        for state_name in list(self._source_restore):
            self._undo_source_toggle(state_name)
        self._restore_saved_scene()

    def _restore_saved_scene(self) -> bool:
        """Withdraw this stream's scene request. The arbiter switches back
        once no stream needs a protection scene. False only if a needed
        switch failed (kept for retry)."""
        return self.arbiter.release(self.stream_id)

    def _undo_source_toggle(self, state_name: str):
        """Restore a source to its original visibility for the given state.
        The record is kept if OBS refuses, so _reconcile can retry."""
        if state_name not in self._source_restore:
            return
        scene, source, original_vis = self._source_restore[state_name]
        if original_vis is None or self.obs.set_source_visibility(scene, source, original_vis):
            del self._source_restore[state_name]
            if original_vis is not None:
                self._log(
                    f"Restored source '{source}' in scene '{scene}' "
                    f"({'visible' if original_vis else 'hidden'})"
                )


    # --- Logging ---

    def start_logging(self):
        log_dir = self.cfg.get("logging", "directory")
        if not log_dir:
            log_dir = str(Path.home() / APP_INTERNAL_NAME / "logs")
        Path(log_dir).mkdir(parents=True, exist_ok=True)

        slug = "".join(c if c.isalnum() or c in "-_" else "_" for c in self.stream_name) or "stream"
        filename = f"bitrate_{slug}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        filepath = os.path.join(log_dir, filename)
        self._log_file = open(filepath, "w", newline="", encoding="utf-8")
        self._csv_writer = csv.writer(self._log_file)
        # New columns are appended after the original four so existing
        # spreadsheets/scripts that read by position keep working.
        self._csv_writer.writerow([
            "timestamp", "bitrate_kbps", "avg_kbps", "state",
            "event", "packet_loss_pct", "rtt_ms",
        ])
        self._log(f"Logging started: {filepath}")

    def stop_logging(self):
        if self._log_file:
            self._log_file.close()
            self._log_file = None
            self._csv_writer = None
            self._log("Logging stopped")

    def _write_log(self, ts: float, bitrate: float, avg: float, state: str):
        event, self._pending_event = self._pending_event, ""
        if self._csv_writer:
            dt = datetime.fromtimestamp(ts).isoformat()
            link = self._link_summary
            loss = f"{link['loss_pct']:.2f}" if link.get("available") and link.get("loss_pct") is not None else ""
            rtt = f"{link['rtt_ms']:.0f}" if link.get("available") else ""
            self._csv_writer.writerow([dt, f"{bitrate:.1f}", f"{avg:.1f}", state, event, loss, rtt])
            self._log_file.flush()

    # --- Session summary ---

    def log_summary(self) -> str:
        """Log the session summary and, if CSV logging is on, write it as a
        row too (the Log tab is gone once the app has quit)."""
        text = self.session_summary()
        self.log_entry.emit(text)  # already names the stream; no [prefix]
        if self._csv_writer:
            self._csv_writer.writerow([datetime.now().isoformat(), "", "", self._state.name, text, "", ""])
            self._log_file.flush()
        return text

    def session_summary(self, now: float = None) -> str:
        """One-line summary of the session so far (real outages only)."""
        now = time.time() if now is None else now
        times = dict(self._time_in_state)
        if not self._period_is_test:
            times[self._state] += max(now - self._accum_from, 0.0)
        longest = self._longest_outage
        if self._outage_start is not None:
            longest = max(longest, now - self._outage_start)
        parts = [
            f"SESSION SUMMARY ({self.stream_name}): {format_duration(now - self._session_start)} monitored",
            f"{self._drop_count} drop{'s' if self._drop_count != 1 else ''}",
            f"low bitrate {format_duration(times[StreamState.LOW_BITRATE])}",
            f"disconnected {format_duration(times[StreamState.DISCONNECTED])}",
        ]
        if self._drop_count:
            parts.append(f"longest outage {format_duration(longest)}")
        if self._total_samples:
            parts.append(f"avg {self._total_bitrate / self._total_samples:.0f} kbps")
        return ", ".join(parts)
