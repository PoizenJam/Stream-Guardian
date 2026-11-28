"""
What each ingest backend needs on the Settings page, and the server templates
that fill those fields in. Kept free of Qt so it can be tested.
"""

# (backend id, name shown in Settings)
BACKENDS = [
    ("oryx", "Oryx / SRS"),
    ("mediamtx", "MediaMTX"),
    ("sls", "SRT Live Server (SLS, irl-srt-server)"),
    ("belabox", "BELABOX cloud"),
    ("nginx", "nginx-rtmp"),
    ("nms", "Node-Media-Server"),
    ("nimble", "Nimble Streamer (SRT)"),
    ("rist", "RIST (librist receiver)"),
    ("generic", "Generic JSON"),
]

# Field -> label, per backend. A field that isn't listed is hidden.
# Fields: host, port, ssl, api_path, stats_url, token, app, stream,
# receiver_id, multipath, raw, raw_window, generic_key
_HOST = {"host": "Host:", "port": "API Port:", "ssl": ""}
FIELDS = {
    "oryx": {**_HOST, "api_path": "API Path:", "token": "API Secret:", "app": "Stream App:",
             "stream": "Stream Name:", "raw": "", "raw_window": "Raw Avg Window:"},
    "mediamtx": {**_HOST, "token": "API Login:", "stream": "Path Name:", "raw_window": "Raw Avg Window:"},
    "generic": {**_HOST, "api_path": "API Path:", "token": "API Token:", "generic_key": "Bitrate JSON Key:"},
    "sls": {"stats_url": "Stats URL:", "stream": "Stream ID:", "token": "API Key:"},
    "belabox": {"stats_url": "Stats URL:", "stream": "Stream ID:"},
    "nginx": {"stats_url": "Stats URL:", "app": "Application:", "stream": "Stream Key:"},
    "nms": {"stats_url": "Stats URL:", "app": "Application:", "stream": "Stream Key:",
            "token": "API Login:"},
    "nimble": {"stats_url": "Server URL:", "receiver_id": "SRT Receiver:", "app": "Application:",
               "stream": "Stream Key:"},
    "rist": {"stats_url": "Stats URL:", "multipath": ""},
}

# One line under the backend picker: what to point Stream Guardian at
NOTES = {
    "oryx": "The HTTP API, not the ingest URL: http(s)://Host:Port/APIPath.",
    "mediamtx": "MediaMTX's API (port 9997 by default; api: yes in mediamtx.yml). SRT publishers "
                "also give packet loss and round-trip time.",
    "generic": "Any JSON page with the bitrate in kbps at the key path below.",
    "sls": "The stats page (http://host:8181/stats). Stream ID is the publisher, e.g. publish/live/feed1. "
           "irl-srt-server: put the API key from sls.conf in API Key. Gives round-trip time too.",
    "belabox": "Copy the stats URL and stream ID from your BELABOX cloud account. Gives round-trip time too.",
    "nginx": "nginx-rtmp's stat page (location /stat with rtmp_stat all). nginx measures bitrate over "
             "about 10 seconds, so it reacts more slowly than the others.",
    "nms": "Node-Media-Server's API (http://host:8000/api/streams). API Login is user:password if "
           "the API is protected.",
    "nimble": "Nimble's management API (enable it in nimble.conf), with an SRT receiver and an outgoing "
              "stream. SRT Receiver is its listener, e.g. 0.0.0.0:1234. Gives packet loss and round-trip time.",
    "rist": "librist ristreceiver's stats page. Tick Bonded for multipath inputs. Gives packet loss and "
            "round-trip time.",
}

# Templates: name -> settings to fill in (srs.* keys). Only listed keys change.
TEMPLATES = [
    ("Oryx", {"backend": "oryx", "host": "localhost", "port": 2022, "api_path": "/api/v1/streams/",
              "stream_app": "live"}),
    ("SRS (standalone)", {"backend": "oryx", "host": "localhost", "port": 1985,
                          "api_path": "/api/v1/streams/", "stream_app": "live"}),
    ("MediaMTX", {"backend": "mediamtx", "host": "localhost", "port": 9997}),
    ("SRT Live Server", {"backend": "sls", "stats_url": "http://localhost:8181/stats",
                         "stream_name": "publish/live/feed1"}),
    ("irl-srt-server", {"backend": "sls", "stats_url": "http://localhost:8181/stats",
                        "stream_name": "publish/live/feed1"}),
    ("BELABOX cloud", {"backend": "belabox", "stats_url": "", "stream_name": ""}),
    ("nginx-rtmp", {"backend": "nginx", "stats_url": "http://localhost/stat", "stream_app": "live"}),
    ("Node-Media-Server", {"backend": "nms", "stats_url": "http://localhost:8000/api/streams",
                           "stream_app": "live"}),
    ("Nimble Streamer (SRT)", {"backend": "nimble", "stats_url": "http://localhost:8082",
                               "srt_receiver_id": "0.0.0.0:1234", "stream_app": "live",
                               "stream_name": "srt"}),
    ("RIST (librist)", {"backend": "rist", "stats_url": "http://localhost:8681/stats",
                        "rist_multipath": False}),
    ("Generic JSON", {"backend": "generic"}),
]


def label_of(backend: str) -> str:
    return dict(BACKENDS).get(backend, backend)
