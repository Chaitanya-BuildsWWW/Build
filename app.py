import csv
import io
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, request
from flask_cors import CORS

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})

# On Render, point DB_PATH at a persistent disk (e.g. /var/data/canteen.db),
# otherwise the file is wiped on every redeploy/restart.
DB_PATH = os.environ.get("DB_PATH", "canteen.db")
AVG_SERVICE_MIN = float(os.environ.get("AVG_SERVICE_MIN", "0.5"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Asia/Kolkata"))


# ---------------------------------------------------------------- database
@contextmanager
def connect(write=False):
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except Exception:
        if write:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def init_db():
    with connect(write=True) as c:
        c.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        c.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                counter TEXT NOT NULL,
                event_type TEXT NOT NULL,
                queue_count INTEGER NOT NULL)"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                customer TEXT,
                item TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                counter TEXT NOT NULL,
                amount REAL NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING')"""
        )
        for k, v in (("queue_count", "0"), ("last_event", ""), ("updated_at", "")):
            c.execute("INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)", (k, v))


init_db()


def now_iso():
    return datetime.now(TZ).isoformat(timespec="seconds")


def get_meta(c):
    return {r["key"]: r["value"] for r in c.execute("SELECT key, value FROM meta")}


def set_meta(c, **kw):
    for k, v in kw.items():
        c.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, str(v)))


def order_stats(c):
    today = datetime.now(TZ).strftime("%Y-%m-%d") + "%"
    row = c.execute(
        """SELECT COUNT(*) AS total,
                  COALESCE(SUM(CASE WHEN status='PENDING' THEN 1 ELSE 0 END), 0) AS pending,
                  COALESCE(SUM(CASE WHEN status='SERVED'  THEN 1 ELSE 0 END), 0) AS served,
                  COALESCE(SUM(amount), 0) AS revenue
           FROM orders WHERE timestamp LIKE ?""",
        (today,),
    ).fetchone()
    return {
        "orders_today": row["total"],
        "pending_orders": row["pending"],
        "served_orders": row["served"],
        "revenue_today": round(row["revenue"], 2),
    }


# ----------------------------------------------------------------- metrics
def compute_metrics(count: int, avg_service_min: float) -> dict:
    count = max(0, count)
    est_wait_min = round(count * avg_service_min, 1)

    if count <= 5:
        status, alert = "QUIET", None
        recommendation = "1 counter is enough; minimal wait."
        recommended_counter, open_second = "Counter 1", False
    elif count <= 12:
        status = "MODERATE"
        recommendation = "Keep main counter active; prepare backup staff."
        recommended_counter, open_second = "Counter 1 (Prep Counter 2)", False
        alert = "Moderate queue buildup: prepare backup staff for Counter 2."
    else:
        status = "BUSY"
        recommendation = "Open 2nd counter immediately to reduce queue buildup."
        recommended_counter, open_second = "Counter 1 & Counter 2", True
        alert = "High queue buildup: open 2nd counter immediately!"

    return {
        "queue_count": count,
        "status": status,
        "estimated_wait_min": est_wait_min,
        "wait_minutes": est_wait_min,
        "open_second_counter": open_second,
        "recommendation": recommendation,
        "recommended_counter": recommended_counter,
        "alert": alert,
    }


# ------------------------------------------------------------------ routes
@app.route("/", methods=["GET", "HEAD"])
def index():
    if request.method == "HEAD":
        return ("", 200)
    return jsonify({"ok": True, "service": "canteen-queue-backend"})


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({"ok": True, "service": "canteen-queue-backend"})


@app.route("/api/event", methods=["POST"])
def receive_event():
    data = request.get_json(silent=True) or {}
    event = str(data.get("event", "")).upper()
    counter = str(data.get("counter") or "Counter 1")[:40]

    if event not in {"ENTRY", "EXIT"}:
        return jsonify({"error": "Invalid event. Expected ENTRY or EXIT."}), 400

    ts = now_iso()
    with connect(write=True) as c:
        current = int(get_meta(c)["queue_count"])
        explicit = data.get("count")
        if isinstance(explicit, int) and not isinstance(explicit, bool):
            new_count = max(0, explicit)
        else:
            new_count = current + 1 if event == "ENTRY" else max(0, current - 1)

        set_meta(c, queue_count=new_count, last_event=event, updated_at=ts)
        c.execute(
            "INSERT INTO events (timestamp, counter, event_type, queue_count) VALUES (?,?,?,?)",
            (ts, counter, event, new_count),
        )

    return jsonify({"ok": True, "event": event, "counter": counter,
                    "updated_at": ts, **compute_metrics(new_count, AVG_SERVICE_MIN)}), 200


@app.route("/api/orders", methods=["POST"])
def create_order():
    data = request.get_json(silent=True) or {}

    item = str(data.get("item", "")).strip()
    if not item:
        return jsonify({"error": "Item name is required."}), 400
    if len(item) > 100:
        return jsonify({"error": "Item name is too long (max 100)."}), 400

    try:
        quantity = int(data.get("quantity", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "Quantity must be a whole number."}), 400
    if not 1 <= quantity <= 100:
        return jsonify({"error": "Quantity must be between 1 and 100."}), 400

    try:
        amount = float(data.get("amount") or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Amount must be a number."}), 400
    if amount < 0:
        return jsonify({"error": "Amount cannot be negative."}), 400

    customer = str(data.get("customer", "")).strip()[:60]
    counter = str(data.get("counter") or "Counter 1")[:40]
    ts = now_iso()

    with connect(write=True) as c:
        cur = c.execute(
            """INSERT INTO orders (timestamp, customer, item, quantity, counter, amount)
               VALUES (?,?,?,?,?,?)""",
            (ts, customer, item, quantity, counter, amount),
        )
        order_id = cur.lastrowid
    return jsonify({"ok": True, "id": order_id, "timestamp": ts}), 201


@app.route("/api/orders/<int:order_id>/serve", methods=["POST"])
def serve_order(order_id):
    with connect(write=True) as c:
        cur = c.execute("UPDATE orders SET status='SERVED' WHERE id=?", (order_id,))
        if cur.rowcount == 0:
            return jsonify({"error": "Order not found."}), 404
    return jsonify({"ok": True, "id": order_id, "status": "SERVED"})


@app.route("/api/orders", methods=["GET"])
def list_orders():
    with connect() as c:
        rows = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 50").fetchall()
    return jsonify({"orders": [dict(r) for r in rows]})


@app.route("/api/status", methods=["GET"])
def get_status():
    with connect() as c:
        meta = get_meta(c)
        events = c.execute(
            "SELECT timestamp, counter, event_type, queue_count FROM events ORDER BY id DESC LIMIT 10"
        ).fetchall()
        orders = c.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 15").fetchall()
        stats = order_stats(c)

    return jsonify({
        "last_event": meta["last_event"] or None,
        "updated_at": meta["updated_at"] or None,
        "avg_service_min": AVG_SERVICE_MIN,
        **compute_metrics(int(meta["queue_count"]), AVG_SERVICE_MIN),
        **stats,
        "recent_events": [dict(r) for r in events],
        "recent_orders": [dict(r) for r in orders],
    })


@app.route("/api/reset", methods=["POST"])
def reset_queue():
    data = request.get_json(silent=True) or {}
    ts = now_iso()
    with connect(write=True) as c:
        set_meta(c, queue_count=0, last_event="RESET", updated_at=ts)
        c.execute(
            "INSERT INTO events (timestamp, counter, event_type, queue_count) VALUES (?,?,?,0)",
            (ts, "System", "RESET"),
        )
        if data.get("clear_orders"):
            c.execute("DELETE FROM orders")
    return jsonify({"ok": True, "queue_count": 0, "status": "QUIET",
                    "orders_cleared": bool(data.get("clear_orders"))})


def csv_response(rows, header, filename):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(header)
    w.writerows(rows)
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/api/export.csv", methods=["GET"])
def export_csv():
    with connect() as c:
        rows = c.execute(
            "SELECT timestamp, counter, event_type, queue_count FROM events ORDER BY id"
        ).fetchall()
    return csv_response([tuple(r) for r in rows],
                        ["timestamp", "counter", "event_type", "queue_count"],
                        "queue_events.csv")


@app.route("/api/orders.csv", methods=["GET"])
def export_orders_csv():
    with connect() as c:
        rows = c.execute(
            "SELECT id, timestamp, customer, item, quantity, counter, amount, status FROM orders ORDER BY id"
        ).fetchall()
    return csv_response([tuple(r) for r in rows],
                        ["id", "timestamp", "customer", "item", "quantity", "counter", "amount", "status"],
                        "orders.csv")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")
