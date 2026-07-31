"""
MeshNet-AI — tests/test_backend.py
===================================
Unit and integration tests for backend_server.py.
Asserts correct responses for:
  - GET /api/mesh/topology
  - POST /api/mesh/topology (Register/update node)
  - POST /api/mesh/message (Route / broadcast SOS)
  - WebRTC signaling endpoints (offer, answer, candidates)
  - OPTIONS preflight request / CORS handling
"""

import os
import sys
import json
import urllib.request
import urllib.error
import types
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# ── Stub Kivy modules so messaging.py imports without a display ───────────────
kivy_stub  = types.ModuleType("kivy")
clock_stub = types.ModuleType("kivy.clock")
utils_stub = types.ModuleType("kivy.utils")

class _ClockStub:
    """Synchronously executes Clock.schedule_once callbacks in tests."""
    @staticmethod
    def schedule_once(cb, delay=0):
        try:
            cb(delay)
        except Exception:
            pass  # swallow any GUI-only errors

clock_stub.Clock    = _ClockStub()
utils_stub.platform = "linux"   # non-Android → log dir falls back to ./logs/

kivy_stub.clock = clock_stub
kivy_stub.utils = utils_stub
sys.modules.setdefault("kivy",       kivy_stub)
sys.modules.setdefault("kivy.clock", clock_stub)
sys.modules.setdefault("kivy.utils", utils_stub)
# ─────────────────────────────────────────────────────────────────────────────

from backend_server import start_backend_server, stop_backend_server


TEST_PORT = 4099
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"


@pytest.fixture(scope="module", autouse=True)
def backend_server():
    """Starts the backend server on a test port before tests and stops it after."""
    start_backend_server(host="127.0.0.1", port=TEST_PORT)
    yield
    stop_backend_server()


def _make_request(url, data=None, method="GET", headers=None):
    """Helper to perform HTTP requests."""
    if headers is None:
        headers = {}

    req_data = json.dumps(data).encode("utf-8") if data is not None else None
    if req_data:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=req_data, method=method, headers=headers)

    try:
        with urllib.request.urlopen(req, timeout=3.0) as response:
            res_headers = response.info()
            body = response.read().decode("utf-8")
            return response.status, res_headers, body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read().decode("utf-8")


def test_cors_preflight_options():
    status, headers, body = _make_request(
        f"{BASE_URL}/api/mesh/topology", method="OPTIONS"
    )
    assert status == 204
    assert headers.get("Access-Control-Allow-Origin") == "*"
    assert "GET" in headers.get("Access-Control-Allow-Methods")


def test_get_topology():
    status, headers, body = _make_request(f"{BASE_URL}/api/mesh/topology")
    assert status == 200
    assert headers.get("Access-Control-Allow-Origin") == "*"

    data = json.loads(body)
    assert data["status"] == "SUCCESS"
    assert "nodes" in data
    assert len(data["nodes"]) > 0

    # Check node fields are serialized
    node = data["nodes"][0]
    assert "node_id" in node
    assert "battery_level" in node
    assert "is_active" in node


def test_post_topology_register_and_update():
    # Register new node
    test_node_data = {
        "node_id": "TEST-NODE-XYZ",
        "battery_level": 82.5,
        "is_active": True,
        "device_type": "tablet",
        "has_weather_hq_signal": True,
        "lat": 12.34,
        "lon": 56.78
    }
    status, headers, body = _make_request(
        f"{BASE_URL}/api/mesh/topology", data=test_node_data, method="POST"
    )
    assert status == 200
    res = json.loads(body)
    assert res["status"] == "SUCCESS"

    # Query topology again to verify it exists
    status, headers, body = _make_request(f"{BASE_URL}/api/mesh/topology")
    assert status == 200
    topology_data = json.loads(body)
    nodes = {n["node_id"]: n for n in topology_data["nodes"]}

    assert "TEST-NODE-XYZ" in nodes
    registered = nodes["TEST-NODE-XYZ"]
    assert registered["battery_level"] == 82.5
    assert registered["device_type"] == "tablet"
    assert registered["has_weather_hq_signal"] is True
    assert registered["lat"] == 12.34
    assert registered["lon"] == 56.78


def test_post_message_route():
    # Route SOS message
    msg_data = {
        "scenario": "Earthquake",
        "message": "URGENT SOS - Bridge collapse near downtown!",
        "origin_node": "TEST-NODE-XYZ"
    }
    status, headers, body = _make_request(
        f"{BASE_URL}/api/mesh/message", data=msg_data, method="POST"
    )
    assert status == 200
    res = json.loads(body)
    assert res["status"] == "SUCCESS"
    assert "packet_id" in res
    assert res["scenario"] == "Earthquake"
    assert len(res["optimal_path"]) > 0


def test_webrtc_signaling_flow():
    # 1. Post WebRTC offer for target node TEST-TARGET
    offer_payload = {
        "target_node_id": "TEST-TARGET",
        "sender_node_id": "TEST-SENDER",
        "offer": {"type": "offer", "sdp": "v=0..."}
    }
    status, headers, body = _make_request(
        f"{BASE_URL}/api/webrtc/offer", data=offer_payload, method="POST"
    )
    assert status == 200
    assert json.loads(body)["status"] == "SUCCESS"

    # 2. Get WebRTC offer for TEST-TARGET
    status, headers, body = _make_request(f"{BASE_URL}/api/webrtc/offer/TEST-TARGET")
    assert status == 200
    offers = json.loads(body)["offers"]
    assert len(offers) == 1
    assert offers[0]["sender_node_id"] == "TEST-SENDER"
    assert offers[0]["offer"]["type"] == "offer"

    # 3. Post WebRTC answer
    answer_payload = {
        "target_node_id": "TEST-SENDER",
        "sender_node_id": "TEST-TARGET",
        "answer": {"type": "answer", "sdp": "v=0...-answer"}
    }
    status, headers, body = _make_request(
        f"{BASE_URL}/api/webrtc/answer", data=answer_payload, method="POST"
    )
    assert status == 200

    # 4. Get WebRTC answer for TEST-SENDER
    status, headers, body = _make_request(f"{BASE_URL}/api/webrtc/answer/TEST-SENDER")
    assert status == 200
    answers = json.loads(body)["answers"]
    assert len(answers) == 1
    assert answers[0]["sender_node_id"] == "TEST-TARGET"
    assert answers[0]["answer"]["type"] == "answer"


def test_frontend_backend_seamless_integration():
    """
    Simulates frontend connectivity and data flow with the offline backend server.
    Ensures they are connected and work seamlessly together:
      1. Query backend for active node topology
      2. Parse the fetched JSON nodes into MeshNode models (mirroring frontend logic)
      3. Run RoutingEngine computations on the parsed dataset
      4. Simulate frontend triggering an SOS broadcast on the computed path
    """
    from routing import RoutingEngine, parse_backend_node

    # Step 1: Query backend topology
    status, headers, body = _make_request(f"{BASE_URL}/api/mesh/topology")
    assert status == 200
    data = json.loads(body)
    assert data["status"] == "SUCCESS"
    assert "nodes" in data

    # Step 2: Parse fetched JSON nodes into MeshNode models (frontend simulation)
    nodes_fetched = data["nodes"]
    assert len(nodes_fetched) > 0
    parsed_nodes = []
    for node_dict in nodes_fetched:
        parsed_nodes.append(parse_backend_node(node_dict))

    # Step 3: Run RoutingEngine computation on the parsed dataset
    router = RoutingEngine()
    result = router.compute(parsed_nodes)
    assert len(result.stable_nodes) > 0
    assert len(result.optimal_path) > 0
    assert result.path_quality > 0.0

    # Step 4: Simulate frontend triggering an SOS broadcast along the computed path
    msg_payload = {
        "scenario": "Flood",
        "message": f"[FLOOD] SOS - Help requested. Path Quality: {result.path_quality:.2%}",
        "origin_node": result.optimal_path[0]
    }
    status, headers, body = _make_request(
        f"{BASE_URL}/api/mesh/message", data=msg_payload, method="POST"
    )
    assert status == 200
    res_data = json.loads(body)
    assert res_data["status"] == "SUCCESS"
    assert "packet_id" in res_data
    assert res_data["scenario"] == "Flood"
    assert res_data["optimal_path"] == result.optimal_path
