"""
MeshNet-AI — backend_server.py
==============================
Thread-safe local Python HTTP API server.
Runs fully offline, binding to 0.0.0.0:4000.
Serves:
  • /api/mesh/topology (GET/POST) — retrieve or register mesh nodes
  • /api/mesh/message (POST) — route messages / SOS broadcasts using the RoutingEngine
  • WebRTC offline signaling (offers, answers, ICE candidates)
  • Full CORS support for hybrid/external frontend apps.
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

from routing import RoutingEngine, MeshNode, mock_topology, parse_backend_node
from messaging import HandshakeLogger, SOSPacket

logger = logging.getLogger(__name__)

# ── Thread-safe memory state ──────────────────────────────────────────────────
_state_lock = threading.Lock()
_registered_nodes: dict[str, MeshNode] = {}
_webrtc_offers: dict[str, list[dict]] = {}      # target_node_id -> list of offers
_webrtc_answers: dict[str, list[dict]] = {}     # target_node_id -> list of answers
_webrtc_candidates: dict[str, list[dict]] = {}  # target_node_id -> list of candidates

# Initialize memory state with default mock topology
try:
    for node in mock_topology():
        _registered_nodes[node.node_id] = node
except Exception as exc:
    logger.error("[BACKEND] Failed to load mock topology: %s", exc)

_routing_engine = RoutingEngine()
_hs_logger = HandshakeLogger()


# ── HTTP Request Handler ──────────────────────────────────────────────────────

class MeshNetHTTPHandler(BaseHTTPRequestHandler):

    def log_message(self, format, *args):
        # Suppress verbose standard library HTTP logging in main output
        logger.debug("[HTTP] " + format % args)

    def _set_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self):
        """Respond to preflight requests."""
        self.send_response(204)
        self._set_cors_headers()
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")

        # ── 1. GET /api/mesh/topology ─────────────────────────────────────────
        if path == "/api/mesh/topology":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()

            with _state_lock:
                nodes_list = []
                for node_id, node in _registered_nodes.items():
                    nodes_list.append({
                        "node_id": node.node_id,
                        "battery_level": node.battery_level,
                        "is_active": node.is_active,
                        "device_type": node.device_type,
                        "has_weather_hq_signal": node.has_weather_hq_signal,
                        "lat": node.lat,
                        "lon": node.lon,
                        "routing_score": getattr(node, "routing_score", 0.0)
                    })

            response = {"status": "SUCCESS", "nodes": nodes_list}
            self.wfile.write(json.dumps(response, indent=2).encode("utf-8"))
            return

        # ── 2. GET /api/webrtc/offer ──────────────────────────────────────────
        elif path.startswith("/api/webrtc/offer"):
            # Expecting node_id query param or path param: /api/webrtc/offer/<node_id>
            node_id = path.split("/")[-1] if len(path.split("/")) > 3 else "ALL"

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()

            with _state_lock:
                offers = _webrtc_offers.get(node_id, [])
                # Clear read offers to act as a queue / single delivery
                if node_id in _webrtc_offers:
                    _webrtc_offers[node_id] = []

            self.wfile.write(json.dumps({"offers": offers}).encode("utf-8"))
            return

        # ── 3. GET /api/webrtc/answer ─────────────────────────────────────────
        elif path.startswith("/api/webrtc/answer"):
            node_id = path.split("/")[-1] if len(path.split("/")) > 3 else "ALL"

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()

            with _state_lock:
                answers = _webrtc_answers.get(node_id, [])
                if node_id in _webrtc_answers:
                    _webrtc_answers[node_id] = []

            self.wfile.write(json.dumps({"answers": answers}).encode("utf-8"))
            return

        # ── 4. GET /api/webrtc/candidates ─────────────────────────────────────
        elif path.startswith("/api/webrtc/candidates"):
            node_id = path.split("/")[-1] if len(path.split("/")) > 3 else "ALL"

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()

            with _state_lock:
                candidates = _webrtc_candidates.get(node_id, [])
                if node_id in _webrtc_candidates:
                    _webrtc_candidates[node_id] = []

            self.wfile.write(json.dumps({"candidates": candidates}).encode("utf-8"))
            return

        # ── 5. Default Fallback ────────────────────────────────────────────────
        else:
            self.send_response(404)
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(b"Not Found")

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/")

        # Read request body
        content_length = int(self.headers.get('Content-Length', 0))
        post_data = self.rfile.read(content_length)

        try:
            body = json.loads(post_data.decode("utf-8")) if post_data else {}
        except Exception as exc:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ERROR", "reason": f"Invalid JSON: {exc}"}).encode("utf-8"))
            return

        # ── 1. POST /api/mesh/topology (Register / update node) ───────────────
        if path == "/api/mesh/topology":
            node_id = body.get("node_id")
            if not node_id:
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(json.dumps({"status": "ERROR", "reason": "Missing node_id"}).encode("utf-8"))
                return

            new_node = parse_backend_node(body)
            with _state_lock:
                _registered_nodes[node_id] = new_node

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({"status": "SUCCESS", "message": f"Node {node_id} registered/updated."}).encode("utf-8"))
            return

        # ── 2. POST /api/mesh/message (Route / broadcast SOS) ─────────────────
        elif path == "/api/mesh/message" or path == "/api/mesh/broadcast":
            scenario = body.get("scenario", "Flood")
            message = body.get("message", "Emergency SOS")
            origin = body.get("origin_node")

            with _state_lock:
                nodes_list = list(_registered_nodes.values())

            result = _routing_engine.compute(nodes_list)
            if not result.optimal_path:
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(json.dumps({"status": "FAILED", "reason": "No stable route available"}).encode("utf-8"))
                return

            path_nodes = result.optimal_path
            origin_node = origin if origin in path_nodes else path_nodes[0]

            packet = SOSPacket(
                scenario=scenario,
                message=message,
                origin_node=origin_node,
                path=path_nodes,
            )

            # Persist packet locally
            _hs_logger.append(packet)

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({
                "status": "SUCCESS",
                "packet_id": packet.packet_id,
                "scenario": scenario,
                "message": message,
                "optimal_path": path_nodes,
                "hq_anchor": result.hq_anchor,
                "path_quality": result.path_quality,
                "created_at": packet.created_at
            }, indent=2).encode("utf-8"))
            return

        # ── 3. POST /api/webrtc/offer ─────────────────────────────────────────
        elif path == "/api/webrtc/offer":
            target = body.get("target_node_id") or "ALL"
            offer = body.get("offer")
            sender = body.get("sender_node_id")

            if not offer:
                self.send_response(400)
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(b"Missing offer")
                return

            import time
            with _state_lock:
                if target not in _webrtc_offers:
                    _webrtc_offers[target] = []
                _webrtc_offers[target].append({
                    "sender_node_id": sender,
                    "offer": offer,
                    "timestamp": int(time.time())
                })

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({"status": "SUCCESS"}).encode("utf-8"))
            return

        # ── 4. POST /api/webrtc/answer ────────────────────────────────────────
        elif path == "/api/webrtc/answer":
            target = body.get("target_node_id") or "ALL"
            answer = body.get("answer")
            sender = body.get("sender_node_id")

            if not answer:
                self.send_response(400)
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(b"Missing answer")
                return

            with _state_lock:
                if target not in _webrtc_answers:
                    _webrtc_answers[target] = []
                _webrtc_answers[target].append({
                    "sender_node_id": sender,
                    "answer": answer
                })

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({"status": "SUCCESS"}).encode("utf-8"))
            return

        # ── 5. POST /api/webrtc/candidates ────────────────────────────────────
        elif path == "/api/webrtc/candidates":
            target = body.get("target_node_id") or "ALL"
            candidate = body.get("candidate")
            sender = body.get("sender_node_id")

            if not candidate:
                self.send_response(400)
                self._set_cors_headers()
                self.end_headers()
                self.wfile.write(b"Missing candidate")
                return

            with _state_lock:
                if target not in _webrtc_candidates:
                    _webrtc_candidates[target] = []
                _webrtc_candidates[target].append({
                    "sender_node_id": sender,
                    "candidate": candidate
                })

            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(json.dumps({"status": "SUCCESS"}).encode("utf-8"))
            return

        # ── 6. Default Fallback ────────────────────────────────────────────────
        else:
            self.send_response(404)
            self._set_cors_headers()
            self.end_headers()
            self.wfile.write(b"Not Found")


# ── Global Server Manager ─────────────────────────────────────────────────────

_server_instance: Optional[HTTPServer] = None
_server_thread: Optional[threading.Thread] = None

def start_backend_server(host: str = "0.0.0.0", port: int = 4000) -> None:
    """Start the offline backend HTTP server in a daemon thread."""
    global _server_instance, _server_thread

    with _state_lock:
        if _server_instance is not None:
            logger.info("[BACKEND] Server is already running.")
            return

        try:
            _server_instance = HTTPServer((host, port), MeshNetHTTPHandler)
            _server_thread = threading.Thread(
                target=_server_instance.serve_forever,
                daemon=True,
                name="offline-backend"
            )
            _server_thread.start()
            logger.info("[BACKEND] Offline Backend Server started on %s:%d.", host, port)
        except Exception as exc:
            logger.error("[BACKEND] Failed to start server: %s", exc)

def stop_backend_server() -> None:
    """Gracefully stop the offline backend HTTP server."""
    global _server_instance, _server_thread

    with _state_lock:
        if _server_instance is None:
            return

        try:
            _server_instance.shutdown()
            _server_instance.server_close()
            logger.info("[BACKEND] Offline Backend Server stopped.")
        except Exception as exc:
            logger.error("[BACKEND] Error stopping server: %s", exc)
        finally:
            _server_instance = None
            _server_thread = None
