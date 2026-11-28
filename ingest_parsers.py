"""
Stats parsers for the ingest servers added in 2.2, kept free of Qt and
network code so they can be tested against sample responses.

Each parser returns a Reading:
  found: the stream is being published
  sid:   an id for the stream (shown on the dashboard)
  kbps:  total bitrate, or None when the server gave no usable rate
  link:  None, or SRT/RIST link figures:
           {"rtt_ms": x}                                   RTT only
           {"rtt_ms": x, "counters": (cid, rcv, lost, drop)} cumulative packets
           {"rtt_ms": x, "deltas": (rcv, lost, drop)}        packets this interval

Formats follow the servers' own stats pages as read by NOALBS
(github.com/NOALBS/nginx-obs-automatic-low-bitrate-switching), so a setup
that works there works here with the same stats URL.
"""
import xml.etree.ElementTree as ET
from typing import NamedTuple, Optional


class Reading(NamedTuple):
    found: bool
    sid: str = ""
    kbps: Optional[float] = None
    link: Optional[dict] = None


OFFLINE = Reading(False)


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_sls(data: dict, publisher: str) -> Reading:
    """SRT Live Server, its irl-srt-server fork and BELABOX cloud:
    {"publishers": {"<stream id>": {"bitrate": kbps, "rtt": ms, ...}}}.
    Packet counters there have no matching "received" count, so only RTT is
    used for link quality."""
    pubs = data.get("publishers") if isinstance(data, dict) else None
    if not isinstance(pubs, dict):
        return OFFLINE
    entry = pubs.get(publisher) if publisher else next(iter(pubs.values()), None)
    if not isinstance(entry, dict):
        return OFFLINE
    link = {"rtt_ms": _num(entry.get("rtt"))} if "rtt" in entry else None
    return Reading(True, publisher or next(iter(pubs)), _num(entry.get("bitrate")), link)


def parse_nginx(xml_text: str, application: str, key: str) -> Reading:
    """nginx-rtmp /stat XML. bw_in is bits per second over nginx's own
    measuring window (about 10 s), so it reacts more slowly than the others."""
    try:
        root = ET.fromstring(xml_text.strip())
    except ET.ParseError:
        return OFFLINE
    for app in root.iter("application"):
        if application and (app.findtext("name") or "") != application:
            continue
        for stream in app.iter("stream"):
            name = stream.findtext("name") or ""
            if key and name != key:
                continue
            if stream.find("publishing") is None and stream.find("active") is None:
                continue
            bw_in = _num(stream.findtext("bw_in"))
            if not bw_in:
                bw_in = _num(stream.findtext("bw_video")) + _num(stream.findtext("bw_audio"))
            return Reading(True, f"{app.findtext('name') or ''}/{name}", bw_in / 1000.0)
    return OFFLINE


def parse_nms(data: dict, key: str) -> Reading:
    """Node-Media-Server /api/streams/<app>/<key>: {"isLive", "bitrate" (kbps), ...}."""
    if not isinstance(data, dict) or not data.get("isLive"):
        return OFFLINE
    return Reading(True, key or "stream", _num(data.get("bitrate")))


def parse_nimble(srt_data: dict, rtmp_data, receiver_id: str, application: str, key: str) -> Reading:
    """Nimble Streamer: the SRT receiver (/manage/srt_receiver_stats) for link
    figures, and the outgoing stream (/manage/rtmp_status) for bitrate."""
    receivers = srt_data.get("SrtReceivers") if isinstance(srt_data, dict) else None
    if not isinstance(receivers, list):
        return OFFLINE
    receiver = next((r for r in receivers if isinstance(r, dict) and receiver_id
                     and receiver_id in str(r.get("id", ""))), None)
    if receiver is None or receiver.get("state") == "disconnected":
        return OFFLINE
    stream = None
    for app in rtmp_data if isinstance(rtmp_data, list) else []:
        if isinstance(app, dict) and app.get("app") == application:
            stream = next((s for s in app.get("streams", []) if s.get("strm") == key), None)
    if stream is None:
        return OFFLINE
    stats = receiver.get("stats") or {}
    recv = stats.get("recv") or {}
    link = {
        "rtt_ms": _num((stats.get("link") or {}).get("rtt")),
        "counters": (str(receiver.get("id", "")), int(_num(recv.get("packetsReceived"))),
                     int(_num(recv.get("packetsLost"))), int(_num(recv.get("packetsDropped")))),
    }
    return Reading(True, f"{application}/{key}", _num(stream.get("bandwidth")) / 1000.0, link)


def parse_rist(data: dict, multipath: bool) -> Reading:
    """librist ristreceiver stats: {"receiver-stats": {"flowinstant": {...}}}.
    Multipath (bonded) inputs use the flow's payload bitrate and weight RTT by
    each path's traffic, so one weak path with little traffic doesn't count
    as a problem."""
    rs = data.get("receiver-stats") if isinstance(data, dict) else None
    flow = rs.get("flowinstant") if isinstance(rs, dict) else None
    if not isinstance(flow, dict):
        return OFFLINE
    peers = [p for p in flow.get("peers", []) if isinstance(p, dict)]
    fstats = flow.get("stats") or {}

    def pstat(p, k):
        return _num((p.get("stats") or {}).get(k))

    if multipath:
        active = [p for p in peers if not p.get("dead") and pstat(p, "bitrate") > 0]
        bps = _num(fstats.get("bitrate_payload", fstats.get("bitrate")), sum(pstat(p, "bitrate") for p in active))
        weight = sum(pstat(p, "bitrate") for p in active)
        rtt = (sum(pstat(p, "rtt") * pstat(p, "bitrate") for p in active) / weight) if weight else 0.0
    else:
        bps = sum(pstat(p, "bitrate") for p in peers)
        rtts = [pstat(p, "rtt") for p in peers]
        rtt = sum(rtts) / len(rtts) if rtts else 0.0
    if bps <= 0:
        return OFFLINE
    link = {"rtt_ms": rtt}
    if "received" in fstats and "lost" in fstats:
        link["deltas"] = (int(_num(fstats["received"])), int(_num(fstats["lost"])),
                          int(_num(fstats.get("dropped_late"))) + int(_num(fstats.get("dropped_full"))))
    return Reading(True, str(flow.get("flow_id", "rist")), bps / 1000.0, link)


def link_from_counters(link: dict, prev):
    """Per-poll packet deltas from cumulative counters. Returns
    (deltas or None, counters to keep). A new connection id or a counter that
    went backwards restarts from zero."""
    counters = link.get("counters")
    if counters is None:
        return None, None
    if prev is None or prev[0] != counters[0] or any(c < p for c, p in zip(counters[1:], prev[1:])):
        return (0, 0, 0), counters
    return tuple(c - p for c, p in zip(counters[1:], prev[1:])), counters
