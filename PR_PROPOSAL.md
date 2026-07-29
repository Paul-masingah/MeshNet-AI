# PR proposal — Resolved: backend topology + Android hotspot

This pull request proposes the following resolved changes from Paul-masingah:

- The local `backend_server.py` now handles topology updates, routing requests, and WebRTC signaling (offers, answers, candidates) over standard HTTP.
- The `enable_hotspot` method in `hardware.py` leverages `pyjnius` to invoke Android's `WifiManager.startLocalOnlyHotspot` with a proper callback class (`LocalOnlyHotspotCallback`) that retrieves the SSID and credentials.

Contact: Paul-masingah
