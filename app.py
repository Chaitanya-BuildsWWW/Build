import csv
import io
import os
from datetime import datetime
from flask import Flask, Response, jsonify, request
from flask_cors import CORS

app = Flask(__name__)

# Allow requests from GitHub Pages (you can replace "*" with "https://chaitanya-buildswww.github.io")
CORS(app, resources={r"/api/*": {"origins": "*"}})

# In-memory queue state (resets on server restart; can be extended to SQLite/CSV)
state = {
    "queue_count": 0,
    "last_event": None,
    "updated_at": None,
    "avg_service_min": 0.5,  # Adjust based on canteen counter speed
    "history": [],
}


def compute_metrics(count: int, avg_service_min: float) -> dict:
    est_wait_min = round(max(0, count) * avg_service_min, 1)

    if count <= 5:
        status = "QUIET"
        recommendation = "1 counter is enough; minimal wait."
        recommended_counter = "Counter 1"
        open_second_counter = False
        alert = None
    elif count <= 12:
        status = "MODERATE"
        recommendation = "Keep main counter active; prepare backup staff."
        recommended_counter = "Counter 1 (Prep Counter 2)"
        open_second_counter = False
        alert = "Moderate queue buildup: prepare backup staff for Counter 2."
    else:
        status = "BUSY"
        recommendation = "Open 2nd counter immediately to reduce queue buildup."
        recommended_counter = "Counter 1 & Counter 2"
        open_second_counter = True
        alert = "High queue buildup: open 2nd counter immediately!"

    return {
        "queue_count": count,
        "status": status,
        "estimated_wait_min": est_wait_min,
        "wait_minutes": est_wait_min,
        "open_second_counter": open_second_counter,
        "recommendation": recommendation,
        "recommended_counter": recommended_counter,
        "alert": alert,
    }


@app.route("/", methods=["GET", "HEAD"])
def index():
    if request.method == "HEAD":
        return ("", 200)
    return jsonify({
        "ok": True,
        "service": "canteen-queue-backend",
        "frontend": "Hosted separately on GitHub Pages (index.html)",
    })


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "canteen-queue-backend"})


@app.route("/api/event", methods=["POST"])
def receive_event():
    data = request.get_json(silent=True) or {}
    event = str(data.get("event", "")).upper()
    counter = str(data.get("counter") or "Counter 1")

    if event not in {"ENTRY", "EXIT"}:
        return jsonify({"error": "Invalid event. Expected ENTRY or EXIT."}), 400

    # Prefer explicit count if sent by ESP32, otherwise adjust incrementally
    if "count" in data and isinstance(data["count"], int):
        new_count = max(0, data["count"])
    else:
        current = state["queue_count"]
        new_count = current + 1 if event == "ENTRY" else max(0, current - 1)

    now_iso = datetime.now().isoformat(timespec="seconds")
    state["queue_count"] = new_count
    state["last_event"] = event
    state["updated_at"] = now_iso
    state["history"].append(
        {
            "event": event,
            "event_type": event,
            "counter": counter,
            "count": new_count,
            "queue_count": new_count,
            "timestamp": now_iso,
        }
    )
    # Keep recent 100 events in memory
    state["history"] = state["history"][-100:]

    metrics = compute_metrics(new_count, state["avg_service_min"])
    return jsonify(
        {
            "ok": True,
            "event": event,
            "counter": counter,
            "updated_at": now_iso,
            **metrics,
        }
    ), 200


@app.route("/api/status", methods=["GET"])
def get_status():
    metrics = compute_metrics(state["queue_count"], state["avg_service_min"])
    recent = list(reversed(state["history"][-10:]))
    return jsonify(
        {
            "last_event": state["last_event"],
            "updated_at": state["updated_at"],
            "avg_service_min": state["avg_service_min"],
            **metrics,
            "recent_events": recent,
        }
    )


@app.route("/api/reset", methods=["POST"])
def reset_queue():
    now_iso = datetime.now().isoformat(timespec="seconds")
    state["queue_count"] = 0
    state["last_event"] = "RESET"
    state["updated_at"] = now_iso
    state["history"].append(
        {
            "event": "RESET",
            "event_type": "RESET",
            "counter": "System",
            "count": 0,
            "queue_count": 0,
            "timestamp": now_iso,
        }
    )
    return jsonify({"ok": True, "queue_count": 0, "status": "QUIET"})


@app.route("/api/export.csv", methods=["GET"])
def export_csv():
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["timestamp", "counter", "event_type", "queue_count"])
    for item in state["history"]:
        writer.writerow([
            item.get("timestamp", ""),
            item.get("counter", "Counter 1"),
            item.get("event_type", item.get("event", "")),
            item.get("queue_count", item.get("count", 0)),
        ])
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=queue_events.csv"},
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    # host="0.0.0.0" allows ESP32 and other devices on the same Wi-Fi to connect
    app.run(host="0.0.0.0", port=port, debug=True)
