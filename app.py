from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session
from functools import wraps
from datetime import datetime, timedelta
import sqlite3
import hashlib
import os
import json

app = Flask(__name__)
app.secret_key = "change-me-later-12345"

DATABASE = os.path.join(os.path.dirname(__file__), "warehouse.db")


# ── database helpers ────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'picker',
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS products (
            sku TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            category TEXT,
            zone TEXT NOT NULL,
            aisle INTEGER,
            shelf INTEGER,
            unit_weight REAL DEFAULT 0.0,
            reorder_point INTEGER DEFAULT 10,
            created_at TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS inventory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sku TEXT NOT NULL REFERENCES products(sku),
            quantity INTEGER NOT NULL DEFAULT 0,
            last_counted TEXT,
            last_updated TEXT DEFAULT (datetime('now'))
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_ref TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            priority INTEGER DEFAULT 0,
            assigned_to INTEGER REFERENCES users(id),
            created_at TEXT DEFAULT (datetime('now')),
            completed_at TEXT
        );

        CREATE TABLE IF NOT EXISTS order_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id INTEGER NOT NULL REFERENCES orders(id),
            sku TEXT NOT NULL REFERENCES products(sku),
            qty_requested INTEGER NOT NULL,
            qty_picked INTEGER DEFAULT 0,
            pick_status TEXT DEFAULT 'pending'
        );

        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            action TEXT NOT NULL,
            entity_type TEXT,
            entity_id TEXT,
            details TEXT,
            ts TEXT DEFAULT (datetime('now'))
        );
    """)
    # seed a default admin if the table is empty
    existing = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if existing == 0:
        pw = _hash_password("admin")
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            ("admin", pw, "manager"),
        )
    conn.commit()
    conn.close()


# ── auth helpers ────────────────────────────────────────────────────

def _hash_password(pw):
    return hashlib.md5(pw.encode()).hexdigest()


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in first.", "warning")
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated


def manager_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if session.get("role") != "manager":
            flash("Manager access required.", "danger")
            return redirect(url_for("dashboard"))
        return f(*args, **kwargs)
    return decorated


# ── auth routes ─────────────────────────────────────────────────────

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"]
        password = request.form["password"]
        conn = get_db()
        user = conn.execute(
            "SELECT * FROM users WHERE username = ? AND password_hash = ?",
            (username, _hash_password(password)),
        ).fetchone()
        conn.close()
        if user:
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["role"] = user["role"]
            _log_action(user["id"], "login", "user", str(user["id"]))
            return redirect(url_for("dashboard"))
        flash("Invalid credentials.", "danger")
    return render_template("login.html")


@app.route("/logout")
def logout():
    uid = session.get("user_id")
    if uid:
        _log_action(uid, "logout", "user", str(uid))
    session.clear()
    return redirect(url_for("login"))


# ── dashboard ───────────────────────────────────────────────────────

@app.route("/")
@login_required
def dashboard():
    conn = get_db()
    stats = {
        "pending_orders": conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'pending'"
        ).fetchone()[0],
        "in_progress": conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'in_progress'"
        ).fetchone()[0],
        "low_stock": conn.execute(
            "SELECT COUNT(*) FROM inventory WHERE quantity <= ("
            "  SELECT reorder_point FROM products WHERE products.sku = inventory.sku"
            ")"
        ).fetchone()[0],
        "completed_today": conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'completed' "
            "AND date(completed_at) = date('now')"
        ).fetchone()[0],
    }

    my_orders = []
    if session.get("role") == "picker":
        my_orders = conn.execute(
            "SELECT * FROM orders WHERE assigned_to = ? AND status = 'in_progress' "
            "ORDER BY priority DESC",
            (session["user_id"],),
        ).fetchall()

    recent_activity = conn.execute(
        "SELECT a.*, u.username FROM audit_log a "
        "LEFT JOIN users u ON a.user_id = u.id "
        "ORDER BY a.ts DESC LIMIT 20"
    ).fetchall()

    conn.close()
    return render_template(
        "dashboard.html", stats=stats, my_orders=my_orders, activity=recent_activity
    )


# ── order management ────────────────────────────────────────────────

@app.route("/orders")
@login_required
def list_orders():
    conn = get_db()
    status_filter = request.args.get("status", "all")
    if status_filter != "all":
        orders = conn.execute(
            "SELECT o.*, u.username AS picker_name FROM orders o "
            "LEFT JOIN users u ON o.assigned_to = u.id "
            "WHERE o.status = ? ORDER BY o.priority DESC, o.created_at",
            (status_filter,),
        ).fetchall()
    else:
        orders = conn.execute(
            "SELECT o.*, u.username AS picker_name FROM orders o "
            "LEFT JOIN users u ON o.assigned_to = u.id "
            "ORDER BY o.priority DESC, o.created_at"
        ).fetchall()
    conn.close()
    return render_template("orders.html", orders=orders, current_filter=status_filter)


@app.route("/orders/<int:order_id>")
@login_required
def view_order(order_id):
    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        flash("Order not found.", "danger")
        conn.close()
        return redirect(url_for("list_orders"))

    lines = conn.execute(
        "SELECT ol.*, p.name, p.zone, p.aisle, p.shelf "
        "FROM order_lines ol JOIN products p ON ol.sku = p.sku "
        "WHERE ol.order_id = ? ORDER BY p.zone, p.aisle, p.shelf",
        (order_id,),
    ).fetchall()
    conn.close()
    return render_template("order_detail.html", order=order, lines=lines)


@app.route("/orders/new", methods=["GET", "POST"])
@login_required
@manager_required
def create_order():
    conn = get_db()
    if request.method == "POST":
        ref = request.form["order_ref"].strip().upper()
        priority = int(request.form.get("priority", 0))
        items = json.loads(request.form.get("items_json", "[]"))

        if not ref or not items:
            flash("Order reference and at least one item required.", "danger")
            products = conn.execute("SELECT * FROM products ORDER BY name").fetchall()
            conn.close()
            return render_template("order_form.html", products=products)

        try:
            conn.execute(
                "INSERT INTO orders (order_ref, priority) VALUES (?, ?)",
                (ref, priority),
            )
            order_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

            for item in items:
                conn.execute(
                    "INSERT INTO order_lines (order_id, sku, qty_requested) "
                    "VALUES (?, ?, ?)",
                    (order_id, item["sku"], item["qty"]),
                )

            conn.commit()
            _log_action(
                session["user_id"], "create_order", "order", str(order_id),
                f"ref={ref}, lines={len(items)}"
            )
            flash(f"Order {ref} created.", "success")
            conn.close()
            return redirect(url_for("view_order", order_id=order_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Duplicate order reference.", "danger")

    products = conn.execute("SELECT * FROM products ORDER BY name").fetchall()
    conn.close()
    return render_template("order_form.html", products=products)


@app.route("/orders/<int:order_id>/assign", methods=["POST"])
@login_required
@manager_required
def assign_order(order_id):
    picker_id = request.form["picker_id"]
    conn = get_db()
    conn.execute(
        "UPDATE orders SET assigned_to = ?, status = 'in_progress' WHERE id = ?",
        (picker_id, order_id),
    )
    conn.commit()
    _log_action(
        session["user_id"], "assign_order", "order", str(order_id),
        f"picker={picker_id}"
    )
    conn.close()
    flash("Order assigned.", "success")
    return redirect(url_for("view_order", order_id=order_id))


# ── picking workflow ────────────────────────────────────────────────

@app.route("/pick/<int:order_id>", methods=["GET", "POST"])
@login_required
def pick_order(order_id):
    conn = get_db()
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()

    if not order or order["assigned_to"] != session["user_id"]:
        flash("This order is not assigned to you.", "warning")
        conn.close()
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        line_id = int(request.form["line_id"])
        qty_picked = int(request.form["qty_picked"])

        line = conn.execute(
            "SELECT * FROM order_lines WHERE id = ? AND order_id = ?",
            (line_id, order_id),
        ).fetchone()

        if line and qty_picked <= line["qty_requested"]:
            conn.execute(
                "UPDATE order_lines SET qty_picked = ?, pick_status = ? WHERE id = ?",
                (
                    qty_picked,
                    "complete" if qty_picked == line["qty_requested"] else "partial",
                    line_id,
                ),
            )
            # decrement inventory
            conn.execute(
                "UPDATE inventory SET quantity = quantity - ?, "
                "last_updated = datetime('now') WHERE sku = ?",
                (qty_picked, line["sku"]),
            )
            conn.commit()
            _log_action(
                session["user_id"], "pick_item", "order_line", str(line_id),
                f"sku={line['sku']}, qty={qty_picked}"
            )

        # check if all lines are complete
        remaining = conn.execute(
            "SELECT COUNT(*) FROM order_lines "
            "WHERE order_id = ? AND pick_status != 'complete'",
            (order_id,),
        ).fetchone()[0]

        if remaining == 0:
            conn.execute(
                "UPDATE orders SET status = 'completed', "
                "completed_at = datetime('now') WHERE id = ?",
                (order_id,),
            )
            conn.commit()
            _log_action(
                session["user_id"], "complete_order", "order", str(order_id)
            )
            flash("Order complete!", "success")
            conn.close()
            return redirect(url_for("dashboard"))

    lines = conn.execute(
        "SELECT ol.*, p.name, p.zone, p.aisle, p.shelf, p.unit_weight "
        "FROM order_lines ol JOIN products p ON ol.sku = p.sku "
        "WHERE ol.order_id = ? ORDER BY p.zone, p.aisle, p.shelf",
        (order_id,),
    ).fetchall()

    total_weight = sum(
        (l["qty_requested"] - l["qty_picked"]) * l["unit_weight"] for l in lines
    )

    conn.close()
    return render_template(
        "pick.html", order=order, lines=lines, total_weight=total_weight
    )


# ── inventory ───────────────────────────────────────────────────────

@app.route("/inventory")
@login_required
def list_inventory():
    conn = get_db()
    rows = conn.execute(
        "SELECT i.*, p.name, p.zone, p.aisle, p.shelf, p.reorder_point "
        "FROM inventory i JOIN products p ON i.sku = p.sku "
        "ORDER BY p.zone, p.aisle, p.shelf"
    ).fetchall()
    conn.close()
    return render_template("inventory.html", items=rows)


@app.route("/inventory/receive", methods=["POST"])
@login_required
@manager_required
def receive_stock():
    sku = request.form["sku"]
    qty = int(request.form["quantity"])
    conn = get_db()
    existing = conn.execute(
        "SELECT id FROM inventory WHERE sku = ?", (sku,)
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE inventory SET quantity = quantity + ?, "
            "last_updated = datetime('now') WHERE sku = ?",
            (qty, sku),
        )
    else:
        conn.execute(
            "INSERT INTO inventory (sku, quantity) VALUES (?, ?)", (sku, qty)
        )
    conn.commit()
    _log_action(
        session["user_id"], "receive_stock", "inventory", sku, f"qty={qty}"
    )
    conn.close()
    flash(f"Received {qty} units of {sku}.", "success")
    return redirect(url_for("list_inventory"))


@app.route("/inventory/count", methods=["POST"])
@login_required
def cycle_count():
    sku = request.form["sku"]
    actual_qty = int(request.form["actual_quantity"])
    conn = get_db()
    current = conn.execute(
        "SELECT quantity FROM inventory WHERE sku = ?", (sku,)
    ).fetchone()
    if current:
        variance = actual_qty - current["quantity"]
        conn.execute(
            "UPDATE inventory SET quantity = ?, last_counted = datetime('now'), "
            "last_updated = datetime('now') WHERE sku = ?",
            (actual_qty, sku),
        )
        conn.commit()
        _log_action(
            session["user_id"], "cycle_count", "inventory", sku,
            f"old={current['quantity']}, new={actual_qty}, variance={variance}"
        )
    conn.close()
    flash("Cycle count recorded.", "success")
    return redirect(url_for("list_inventory"))


# ── products ────────────────────────────────────────────────────────

@app.route("/products")
@login_required
def list_products():
    conn = get_db()
    products = conn.execute("SELECT * FROM products ORDER BY zone, aisle, shelf").fetchall()
    conn.close()
    return render_template("products.html", products=products)


@app.route("/products/new", methods=["GET", "POST"])
@login_required
@manager_required
def create_product():
    if request.method == "POST":
        conn = get_db()
        try:
            conn.execute(
                "INSERT INTO products (sku, name, category, zone, aisle, shelf, "
                "unit_weight, reorder_point) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    request.form["sku"].strip().upper(),
                    request.form["name"],
                    request.form.get("category", ""),
                    request.form["zone"],
                    int(request.form.get("aisle", 0)),
                    int(request.form.get("shelf", 0)),
                    float(request.form.get("unit_weight", 0)),
                    int(request.form.get("reorder_point", 10)),
                ),
            )
            conn.commit()
            flash("Product created.", "success")
        except sqlite3.IntegrityError:
            flash("SKU already exists.", "danger")
        finally:
            conn.close()
        return redirect(url_for("list_products"))
    return render_template("product_form.html")


# ── reports (JSON API) ──────────────────────────────────────────────

@app.route("/api/reports/low-stock")
@login_required
def api_low_stock():
    conn = get_db()
    rows = conn.execute(
        "SELECT i.sku, p.name, p.zone, i.quantity, p.reorder_point "
        "FROM inventory i JOIN products p ON i.sku = p.sku "
        "WHERE i.quantity <= p.reorder_point ORDER BY i.quantity"
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


@app.route("/api/reports/picker-performance")
@login_required
@manager_required
def api_picker_performance():
    days = int(request.args.get("days", 7))
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    conn = get_db()
    rows = conn.execute(
        "SELECT u.username, COUNT(o.id) AS completed, "
        "AVG(julianday(o.completed_at) - julianday(o.created_at)) AS avg_days "
        "FROM orders o JOIN users u ON o.assigned_to = u.id "
        "WHERE o.status = 'completed' AND o.completed_at >= ? "
        "GROUP BY u.username ORDER BY completed DESC",
        (cutoff,),
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# ── audit helper ────────────────────────────────────────────────────

def _log_action(user_id, action, entity_type=None, entity_id=None, details=None):
    try:
        conn = get_db()
        conn.execute(
            "INSERT INTO audit_log (user_id, action, entity_type, entity_id, details) "
            "VALUES (?, ?, ?, ?, ?)",
            (user_id, action, entity_type, entity_id, details),
        )
        conn.commit()
        conn.close()
    except Exception:
        pass  # don't let logging failures break the app


# ── bootstrap ───────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)
