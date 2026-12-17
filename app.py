import csv, io, os, secrets, sqlite3
from datetime import date
from functools import wraps
from flask import Flask, Response, render_template, request, redirect, url_for, session, flash, g, jsonify
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

app = Flask(__name__)
app.secret_key = "change-this-secret-key"
DB = "canteen.db"
UPLOAD = os.path.join("static", "images")
STATUSES = ["Pending", "Accepted", "Preparing", "Ready", "Collected"]
CATEGORIES = ["Snacks", "Meals", "Beverages", "Fast Food"]
os.makedirs(UPLOAD, exist_ok=True)

# ---------- Database ----------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    d = g.pop("db", None)
    if d: d.close()

def init_db():
    con = sqlite3.connect(DB)
    con.executescript("""
    CREATE TABLE IF NOT EXISTS users(
        user_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
        email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'student');
    CREATE TABLE IF NOT EXISTS food_items(
        food_id INTEGER PRIMARY KEY AUTOINCREMENT, food_name TEXT NOT NULL, description TEXT,
        price REAL NOT NULL, category TEXT NOT NULL, image TEXT, availability TEXT DEFAULT 'Available');
    CREATE TABLE IF NOT EXISTS orders(
        order_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, total_amount REAL NOT NULL,
        pickup_time TEXT NOT NULL, order_status TEXT DEFAULT 'Pending',
        pickup_token TEXT, payment_status TEXT DEFAULT 'Unpaid', payment_method TEXT DEFAULT 'Counter',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(user_id));
    CREATE TABLE IF NOT EXISTS order_items(
        item_id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, food_id INTEGER NOT NULL,
        quantity INTEGER NOT NULL, price REAL NOT NULL,
        FOREIGN KEY(order_id) REFERENCES orders(order_id), FOREIGN KEY(food_id) REFERENCES food_items(food_id));
    CREATE TABLE IF NOT EXISTS notifications(
        notif_id INTEGER PRIMARY KEY AUTOINCREMENT, target_role TEXT NOT NULL,
        target_user_id INTEGER, title TEXT NOT NULL, message TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'info', link TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP);
    CREATE TABLE IF NOT EXISTS notification_reads(
        notif_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
        read_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(notif_id, user_id),
        FOREIGN KEY(notif_id) REFERENCES notifications(notif_id),
        FOREIGN KEY(user_id) REFERENCES users(user_id));
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """)
    existing_cols = {r[1] for r in con.execute("PRAGMA table_info(orders)").fetchall()}
    for col, ddl in [
        ("pickup_token", "TEXT"),
        ("payment_status", "TEXT DEFAULT 'Unpaid'"),
        ("payment_method", "TEXT DEFAULT 'Counter'"),
    ]:
        if col not in existing_cols:
            con.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
    for row in con.execute("SELECT order_id FROM orders WHERE pickup_token IS NULL OR pickup_token=''").fetchall():
        con.execute("UPDATE orders SET pickup_token=? WHERE order_id=?",
                    (str(secrets.randbelow(9000) + 1000), row[0]))
    con.execute("UPDATE orders SET payment_status='Unpaid' WHERE payment_status IS NULL OR payment_status=''")
    con.execute("UPDATE orders SET payment_method='Counter' WHERE payment_method IS NULL OR payment_method=''")
    if not con.execute("SELECT 1 FROM users WHERE role='admin'").fetchone():
        con.execute("INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,?)",
                    ("Canteen Admin", "admin@canteen.com", generate_password_hash("admin123"), "admin"))
    if not con.execute("SELECT 1 FROM food_items").fetchone():
        sample = [("Samosa", "Crispy potato samosa (2 pcs)", 20, "Snacks"),
                  ("Veg Meals", "Rice, chapati, dal, sabzi", 70, "Meals"),
                  ("Masala Dosa", "With chutney and sambar", 50, "Meals"),
                  ("Cold Coffee", "Chilled coffee", 40, "Beverages"),
                  ("Masala Tea", "Hot ginger tea", 15, "Beverages"),
                  ("Veg Burger", "Burger with fries", 60, "Fast Food"),
                  ("Veg Noodles", "Hakka noodles", 55, "Fast Food")]
        con.executemany("INSERT INTO food_items(food_name,description,price,category) VALUES(?,?,?,?)", sample)
    con.commit(); con.close()

# ---------- Helpers ----------
def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if session.get("role") != "student":
            flash("Please log in first."); return redirect(url_for("login"))
        return f(*a, **k)
    return w

def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if session.get("role") != "admin":
            flash("Admin login required."); return redirect(url_for("admin_login"))
        return f(*a, **k)
    return w

def add_notification(target_role, title, message, kind="info", target_user_id=None, link=None):
    db().execute(
        """INSERT INTO notifications(target_role, target_user_id, title, message, kind, link)
           VALUES(?,?,?,?,?,?)""",
        (target_role, target_user_id, title, message, kind, link),
    )

def get_setting(key, default=""):
    row = db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default

def set_setting(key, value):
    db().execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )

def is_canteen_open():
    return get_setting("canteen_open", "1") == "1"

STATUS_META = {
    "Accepted": ("Order Accepted", "Order #{oid} accepted! Scheduled pickup at {pickup}.", "success"),
    "Preparing": ("Preparing Your Order", "The kitchen is now preparing Order #{oid}.", "status"),
    "Ready": ("Order Ready for Pickup!", "Order #{oid} is ready at the canteen counter.", "ready"),
    "Collected": ("Order Collected", "Order #{oid} marked collected. Enjoy your meal!", "success"),
    "Rejected": ("Order Rejected", "Sorry, Order #{oid} was rejected by the canteen.", "danger"),
    "Pending": ("Order Status Updated", "Order #{oid} status set to Pending.", "status"),
}

def apply_status_to_orders(order_ids, new_status):
    """Update order_status for one or many orders and notify each affected student."""
    if not order_ids or new_status not in STATUSES + ["Rejected"]:
        return 0
    placeholders = ",".join("?" for _ in order_ids)
    rows = db().execute(
        f"SELECT order_id, user_id, pickup_time, order_status FROM orders WHERE order_id IN ({placeholders})",
        order_ids,
    ).fetchall()
    if not rows:
        return 0
    db().execute(
        f"UPDATE orders SET order_status=? WHERE order_id IN ({placeholders})",
        [new_status] + list(order_ids),
    )
    title, msg_tpl, kind = STATUS_META[new_status]
    changed = 0
    for r in rows:
        if r["order_status"] != new_status:
            changed += 1
            add_notification(
                "student",
                title,
                msg_tpl.format(oid=r["order_id"], pickup=r["pickup_time"]),
                kind=kind,
                target_user_id=r["user_id"],
                link=url_for("my_orders"),
            )
    db().commit()
    return len(rows) if changed == 0 else changed

@app.context_processor
def inject():
    pending_orders = 0
    if session.get("role") == "admin":
        pending_orders = db().execute("SELECT COUNT(*) FROM orders WHERE order_status='Pending'").fetchone()[0]
    return dict(
        cart_count=sum(session.get("cart", {}).values()),
        statuses=STATUSES,
        pending_orders=pending_orders,
        canteen_open=is_canteen_open(),
    )

def cart_items():
    items, total = [], 0
    for fid, qty in session.get("cart", {}).items():
        food = db().execute("SELECT * FROM food_items WHERE food_id=?", (fid,)).fetchone()
        if food:
            sub = food["price"] * qty; total += sub
            items.append(dict(food=food, qty=qty, sub=sub))
    return items, total

def orders_with_items(where="", args=()):
    rows = db().execute(f"""SELECT o.*, u.name, u.email FROM orders o JOIN users u ON u.user_id=o.user_id
                            {where} ORDER BY o.order_id DESC""", args).fetchall()
    out = []
    for r in rows:
        items = db().execute("""SELECT f.food_name, oi.quantity, oi.price FROM order_items oi
                                JOIN food_items f ON f.food_id=oi.food_id WHERE oi.order_id=?""",
                             (r["order_id"],)).fetchall()
        out.append((r, items))
    return out

# ---------- Public / Student ----------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form["name"].strip()
        email = request.form["email"].strip().lower()
        pw = request.form["password"]
        if not name or not email or len(pw) < 6:
            flash("Fill all fields. Password needs at least 6 characters.")
        elif db().execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            flash("Email already registered.")
        else:
            cur = db().execute("INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,'student')",
                               (name, email, generate_password_hash(pw)))
            db().execute("""INSERT OR IGNORE INTO notification_reads(notif_id, user_id)
                            SELECT notif_id, ? FROM notifications WHERE target_user_id IS NULL""",
                         (cur.lastrowid,))
            db().commit()
            flash("Registration successful! Please log in.")
            return redirect(url_for("login"))
    return render_template("register.html")

def do_login(role, template, dest):
    if request.method == "POST":
        u = db().execute("SELECT * FROM users WHERE email=? AND role=?",
                         (request.form["email"].strip().lower(), role)).fetchone()
        if u and check_password_hash(u["password_hash"], request.form["password"]):
            session.clear()
            session.update(user_id=u["user_id"], name=u["name"], role=role)
            return redirect(url_for(dest))
        flash("Invalid email or password.")
    return render_template(template)

@app.route("/login", methods=["GET", "POST"])
def login():
    return do_login("student", "login.html", "menu")

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    return do_login("admin", "admin_login.html", "admin_dashboard")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/menu")
@login_required
def menu():
    q = request.args.get("q", "").strip()
    cat = request.args.get("category", "")
    sql, args = "SELECT * FROM food_items WHERE food_name LIKE ?", [f"%{q}%"]
    if cat in CATEGORIES:
        sql += " AND category=?"; args.append(cat)
    foods = db().execute(sql, args).fetchall()
    return render_template("menu.html", foods=foods, q=q, cat=cat, categories=CATEGORIES)

@app.route("/cart")
@login_required
def cart():
    items, total = cart_items()
    return render_template("cart.html", items=items, total=total)

@app.route("/cart/add/<int:food_id>", methods=["POST"])
@login_required
def add_to_cart(food_id):
    if not is_canteen_open():
        flash("Canteen is currently closed. Ordering is paused.")
        return redirect(request.referrer or url_for("menu"))
    food = db().execute("SELECT * FROM food_items WHERE food_id=?", (food_id,)).fetchone()
    if food and food["availability"] == "Available":
        cart = session.get("cart", {})
        cart[str(food_id)] = cart.get(str(food_id), 0) + 1
        session["cart"] = cart
        flash(f"{food['food_name']} added to cart.")
    else:
        flash("Item is not available.")
    return redirect(request.referrer or url_for("menu"))

@app.route("/cart/update/<int:food_id>/<action>", methods=["POST"])
@login_required
def update_cart(food_id, action):
    cart, k = session.get("cart", {}), str(food_id)
    if action == "inc": cart[k] = cart.get(k, 0) + 1
    elif action == "dec": cart[k] = cart.get(k, 0) - 1
    elif action == "remove": cart[k] = 0
    if cart.get(k, 0) <= 0: cart.pop(k, None)
    session["cart"] = cart
    return redirect(url_for("cart"))

@app.route("/checkout", methods=["POST"])
@login_required
def checkout():
    if not is_canteen_open():
        flash("Canteen is currently closed. Ordering is paused.")
        return redirect(url_for("cart"))
    items, total = cart_items()
    pickup = request.form.get("pickup_time", "")
    payment_method = request.form.get("payment_method", "Counter")
    if payment_method not in ("Counter", "UPI"):
        payment_method = "Counter"
    if not items or not pickup:
        flash("Your cart is empty or pickup time is missing."); return redirect(url_for("cart"))
    if any(i["food"]["availability"] != "Available" for i in items):
        flash("Remove out-of-stock items before ordering."); return redirect(url_for("cart"))
    auto_accept = get_setting("auto_accept", "0") == "1"
    initial_status = "Accepted" if auto_accept else "Pending"
    pickup_token = str(secrets.randbelow(9000) + 1000)
    cur = db().execute(
        """INSERT INTO orders(user_id,total_amount,pickup_time,order_status,pickup_token,payment_status,payment_method)
           VALUES(?,?,?,?,?,'Unpaid',?)""",
        (session["user_id"], total, pickup, initial_status, pickup_token, payment_method),
    )
    order_id = cur.lastrowid
    for i in items:
        db().execute("INSERT INTO order_items(order_id,food_id,quantity,price) VALUES(?,?,?,?)",
                     (order_id, i["food"]["food_id"], i["qty"], i["food"]["price"]))
    summary = ", ".join(f"{i['food']['food_name']} x {i['qty']}" for i in items)
    admin_title = f"New Order #{order_id}" + (" (Auto-Accepted)" if auto_accept else "")
    add_notification(
        "admin",
        admin_title,
        f"{session['name']} ordered {summary} (₹{total:.2f}) • Token {pickup_token} • Pickup {pickup}",
        kind="order",
        link=url_for("admin_orders"),
    )
    db().commit()
    session.pop("cart", None)
    if auto_accept:
        flash(f"Order #{order_id} placed & accepted! Pickup Token: {pickup_token}.")
    else:
        flash(f"Order #{order_id} placed! Pickup Token: {pickup_token}.")
    return redirect(url_for("confirmation", order_id=order_id))

@app.route("/confirmation/<int:order_id>")
@login_required
def confirmation(order_id):
    res = orders_with_items("WHERE o.order_id=? AND o.user_id=?", (order_id, session["user_id"]))
    if not res: return redirect(url_for("my_orders"))
    return render_template("confirmation.html", order=res[0][0], items=res[0][1])

@app.route("/my-orders")
@login_required
def my_orders():
    return render_template("my_orders.html", orders=orders_with_items("WHERE o.user_id=?", (session["user_id"],)))

# ---------- Admin ----------
@app.route("/admin")
@admin_required
def admin_dashboard():
    c = lambda sql: db().execute(sql).fetchone()[0]
    stats = dict(
        total=c("SELECT COUNT(*) FROM orders"),
        pending=c("SELECT COUNT(*) FROM orders WHERE order_status='Pending'"),
        foods=c("SELECT COUNT(*) FROM food_items WHERE availability='Available'"),
        today_orders=c("SELECT COUNT(*) FROM orders WHERE DATE(created_at, 'localtime') = DATE('now', 'localtime')"),
        today_revenue=c("""SELECT COALESCE(SUM(total_amount), 0) FROM orders
                           WHERE DATE(created_at, 'localtime') = DATE('now', 'localtime')
                             AND order_status != 'Rejected'"""),
        paid_today=c("""SELECT COALESCE(SUM(total_amount), 0) FROM orders
                        WHERE DATE(created_at, 'localtime') = DATE('now', 'localtime')
                          AND order_status != 'Rejected' AND payment_status='Paid'"""),
        total_revenue=c("SELECT COALESCE(SUM(total_amount), 0) FROM orders WHERE order_status != 'Rejected'"),
    )
    top_items = db().execute(
        """SELECT f.food_name, f.category, SUM(oi.quantity) AS qty_sold,
                  SUM(oi.quantity * oi.price) AS revenue
           FROM order_items oi
           JOIN orders o ON o.order_id = oi.order_id
           JOIN food_items f ON f.food_id = oi.food_id
           WHERE o.order_status != 'Rejected'
           GROUP BY f.food_id, f.food_name, f.category
           ORDER BY qty_sold DESC, revenue DESC
           LIMIT 5"""
    ).fetchall()
    return render_template("admin_dashboard.html", stats=stats, top_items=top_items)

def safe_csv_cell(val):
    s = "" if val is None else str(val)
    return ("'" + s) if s and s[0] in ("=", "+", "-", "@") else s

@app.route("/admin/export-sales")
@admin_required
def export_sales():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Order ID", "Created At", "Student Name", "Email", "Items",
        "Total Amount", "Payment Method", "Payment Status", "Pickup Time", "Pickup Token", "Order Status"
    ])
    for o, items in orders_with_items():
        item_str = "; ".join(f"{i['food_name']} x {i['quantity']}" for i in items)
        writer.writerow([
            o["order_id"],
            o["created_at"],
            safe_csv_cell(o["name"]),
            safe_csv_cell(o["email"]),
            safe_csv_cell(item_str),
            f"{o['total_amount']:.2f}",
            o["payment_method"] or "Counter",
            o["payment_status"] or "Unpaid",
            o["pickup_time"],
            o["pickup_token"] or "",
            o["order_status"],
        ])
    filename = f"canteen_sales_{date.today().isoformat()}.csv"
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )

@app.route("/admin/canteen/toggle-open", methods=["POST"])
@admin_required
def toggle_canteen_open():
    new_val = "0" if is_canteen_open() else "1"
    set_setting("canteen_open", new_val)
    if new_val == "1":
        add_notification("student", "Canteen is Now Open", "Pre-ordering is open! Browse the menu to place an order.", kind="food", link=url_for("menu"))
        flash("Canteen is now OPEN for student orders.")
    else:
        add_notification("student", "Canteen Closed", "The canteen is closed for now. New orders are paused.", kind="warning", link=url_for("menu"))
        flash("Canteen is now CLOSED. New student orders are paused.")
    db().commit()
    return redirect(request.referrer or url_for("admin_dashboard"))

@app.route("/admin/foods")
@admin_required
def admin_foods():
    return render_template("admin_foods.html", foods=db().execute("SELECT * FROM food_items ORDER BY food_id DESC").fetchall())

@app.route("/admin/foods/add", methods=["GET", "POST"])
@app.route("/admin/foods/edit/<int:food_id>", methods=["GET", "POST"])
@admin_required
def food_form(food_id=None):
    food = db().execute("SELECT * FROM food_items WHERE food_id=?", (food_id,)).fetchone() if food_id else None
    if request.method == "POST":
        f, img, fname = request.form, request.files.get("image"), None
        if img and img.filename:
            fname = secure_filename(img.filename); img.save(os.path.join(UPLOAD, fname))
        vals = (f["food_name"], f["description"], float(f["price"]), f["category"], f["availability"])
        if food:
            db().execute("""UPDATE food_items SET food_name=?,description=?,price=?,category=?,availability=?,
                            image=COALESCE(?,image) WHERE food_id=?""", vals + (fname, food_id))
            if f["availability"] != food["availability"]:
                add_notification(
                    "student",
                    f"Menu Status: {f['food_name']}",
                    f"{f['food_name']} is now {f['availability']}.",
                    kind="food" if f["availability"] == "Available" else "warning",
                    link=url_for("menu"),
                )
            elif float(f["price"]) != float(food["price"]):
                add_notification(
                    "student",
                    f"Menu Updated: {f['food_name']}",
                    f"{f['food_name']} price updated to ₹{float(f['price']):.2f}.",
                    kind="food",
                    link=url_for("menu"),
                )
        else:
            db().execute("INSERT INTO food_items(food_name,description,price,category,availability,image) VALUES(?,?,?,?,?,?)",
                         vals + (fname,))
            add_notification(
                "student",
                f"New Dish: {f['food_name']}",
                f"{f['food_name']} (₹{float(f['price']):.2f}) added — {f['availability']}.",
                kind="food",
                link=url_for("menu"),
            )
        db().commit(); flash(f"{f['food_name']} saved ({f['availability']}).")
        return redirect(url_for("admin_foods"))
    return render_template("food_form.html", food=food, categories=CATEGORIES)

@app.route("/admin/foods/delete/<int:food_id>", methods=["POST"])
@admin_required
def delete_food(food_id):
    food = db().execute("SELECT food_name, availability FROM food_items WHERE food_id=?", (food_id,)).fetchone()
    if db().execute("SELECT 1 FROM order_items WHERE food_id=?", (food_id,)).fetchone():
        flash("This item is in past orders, so it was marked Out of Stock instead of deleted.")
        db().execute("UPDATE food_items SET availability='Out of Stock' WHERE food_id=?", (food_id,))
        if food and food["availability"] == "Available":
            add_notification(
                "student",
                f"Menu Status: {food['food_name']}",
                f"{food['food_name']} is now Out of Stock.",
                kind="warning",
                link=url_for("menu"),
            )
    else:
        db().execute("DELETE FROM food_items WHERE food_id=?", (food_id,)); flash("Item deleted.")
    db().commit()
    return redirect(url_for("admin_foods"))

@app.route("/admin/foods/toggle/<int:food_id>", methods=["POST"])
@admin_required
def toggle_food(food_id):
    food = db().execute("SELECT food_name, availability FROM food_items WHERE food_id=?", (food_id,)).fetchone()
    if food:
        new_avail = "Out of Stock" if food["availability"] == "Available" else "Available"
        db().execute("UPDATE food_items SET availability=? WHERE food_id=?", (new_avail, food_id))
        add_notification(
            "student",
            f"Menu Status: {food['food_name']}",
            f"{food['food_name']} is now {new_avail}.",
            kind="food" if new_avail == "Available" else "warning",
            link=url_for("menu"),
        )
        db().commit()
        flash(f"{food['food_name']} marked {new_avail}.")
    return redirect(url_for("admin_foods"))

@app.route("/admin/orders")
@admin_required
def admin_orders():
    status_filter = request.args.get("status", "").strip()
    q = request.args.get("q", "").strip()
    pickup = request.args.get("pickup", "").strip()

    clauses, args = [], []
    if status_filter in STATUSES + ["Rejected"]:
        clauses.append("o.order_status=?"); args.append(status_filter)
    if pickup:
        clauses.append("o.pickup_time=?"); args.append(pickup)
    if q:
        clauses.append("(CAST(o.order_id AS TEXT)=? OR o.pickup_token=? OR u.name LIKE ? OR u.email LIKE ?)")
        args.extend([q.lstrip("#"), q.lstrip("#"), f"%{q}%", f"%{q}%"])

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    orders = orders_with_items(where, tuple(args))

    prep_sql = """SELECT f.food_name, SUM(oi.quantity) AS total_qty,
                         SUM(CASE WHEN o.order_status='Accepted' THEN oi.quantity ELSE 0 END) AS accepted_qty,
                         SUM(CASE WHEN o.order_status='Preparing' THEN oi.quantity ELSE 0 END) AS preparing_qty
                  FROM order_items oi
                  JOIN orders o ON o.order_id = oi.order_id
                  JOIN food_items f ON f.food_id = oi.food_id
                  WHERE o.order_status IN ('Accepted', 'Preparing')"""
    prep_args = []
    if pickup:
        prep_sql += " AND o.pickup_time=?"; prep_args.append(pickup)
    prep_sql += " GROUP BY f.food_id, f.food_name ORDER BY total_qty DESC, f.food_name ASC"
    prep_items = db().execute(prep_sql, prep_args).fetchall()

    raw_counts = db().execute("SELECT order_status, COUNT(*) AS cnt FROM orders GROUP BY order_status").fetchall()
    counts = {s: 0 for s in STATUSES + ["Rejected"]}
    for row in raw_counts:
        counts[row["order_status"]] = row["cnt"]
    total_orders = sum(counts.values())

    pickup_slots = [
        r["pickup_time"]
        for r in db().execute(
            """SELECT DISTINCT pickup_time FROM orders
               WHERE order_status NOT IN ('Collected', 'Rejected')
               ORDER BY pickup_time ASC"""
        ).fetchall()
    ]
    return render_template(
        "admin_orders.html",
        orders=orders,
        prep_items=prep_items,
        status_filter=status_filter,
        q=q,
        pickup=pickup,
        counts=counts,
        total_orders=total_orders,
        pickup_slots=pickup_slots,
        auto_accept=(get_setting("auto_accept", "0") == "1"),
    )

def admin_orders_redirect(form):
    return redirect(
        url_for(
            "admin_orders",
            status=form.get("filter_status") or None,
            q=form.get("filter_q") or None,
            pickup=form.get("filter_pickup") or None,
        )
    )

@app.route("/admin/orders/<int:order_id>/status", methods=["POST"])
@admin_required
def update_status(order_id):
    status = request.form.get("status", "")
    if apply_status_to_orders([order_id], status):
        flash(f"Order #{order_id} status updated to {status}.")
    return admin_orders_redirect(request.form)

@app.route("/admin/orders/bulk-status", methods=["POST"])
@admin_required
def bulk_update_status():
    status = request.form.get("status", "")
    from_status = request.form.get("from_status", "").strip()
    pickup = request.form.get("filter_pickup", "").strip()

    if status not in STATUSES + ["Rejected"]:
        flash("Choose a valid target status.")
        return admin_orders_redirect(request.form)

    if from_status in STATUSES + ["Rejected"]:
        sql = "SELECT order_id FROM orders WHERE order_status=?"
        args = [from_status]
        if pickup:
            sql += " AND pickup_time=?"; args.append(pickup)
        order_ids = [r["order_id"] for r in db().execute(sql, args).fetchall()]
    else:
        order_ids = [int(x) for x in request.form.getlist("order_ids") if x.isdigit()]

    if not order_ids:
        flash("No matching orders selected to update.")
        return admin_orders_redirect(request.form)

    updated = apply_status_to_orders(order_ids, status)
    flash(f"Updated {updated} order{'s' if updated != 1 else ''} to {status}.")
    return admin_orders_redirect(request.form)

@app.route("/admin/orders/<int:order_id>/payment", methods=["POST"])
@admin_required
def toggle_payment(order_id):
    order = db().execute(
        "SELECT order_id, user_id, payment_status, pickup_token FROM orders WHERE order_id=?",
        (order_id,),
    ).fetchone()
    if order:
        new_pay = "Paid" if order["payment_status"] != "Paid" else "Unpaid"
        db().execute("UPDATE orders SET payment_status=? WHERE order_id=?", (new_pay, order_id))
        if new_pay == "Paid":
            add_notification(
                "student",
                "Payment Confirmed",
                f"Payment for Order #{order_id} (Token {order['pickup_token']}) marked Paid.",
                kind="success",
                target_user_id=order["user_id"],
                link=url_for("my_orders"),
            )
        db().commit()
        flash(f"Order #{order_id} marked {new_pay}.")
    return admin_orders_redirect(request.form)

@app.route("/admin/orders/auto-accept", methods=["POST"])
@admin_required
def toggle_auto_accept():
    new_val = "0" if get_setting("auto_accept", "0") == "1" else "1"
    set_setting("auto_accept", new_val)
    db().commit()
    flash(f"Auto-Accept New Orders turned {'ON' if new_val == '1' else 'OFF'}.")
    return admin_orders_redirect(request.form)

# ---------- Live Notifications API ----------
@app.route("/api/notifications")
def api_notifications():
    role, uid = session.get("role"), session.get("user_id")
    if role not in ("student", "admin") or not uid:
        return jsonify(notifications=[], recent=[], pending_orders=0)

    unread = db().execute(
        """SELECT notif_id, title, message, kind, link, created_at
           FROM notifications n
           WHERE n.target_role=?
             AND (n.target_user_id=? OR (n.target_user_id IS NULL AND n.created_at >= datetime('now', '-2 hours')))
             AND NOT EXISTS (
               SELECT 1 FROM notification_reads r WHERE r.notif_id=n.notif_id AND r.user_id=?
             )
           ORDER BY n.notif_id ASC LIMIT 10""",
        (role, uid, uid),
    ).fetchall()

    if unread:
        db().executemany(
            "INSERT OR IGNORE INTO notification_reads(notif_id, user_id) VALUES(?,?)",
            [(r["notif_id"], uid) for r in unread],
        )
        db().commit()

    recent = db().execute(
        """SELECT notif_id, title, message, kind, link, created_at
           FROM notifications
           WHERE target_role=?
             AND (target_user_id=? OR (target_user_id IS NULL AND created_at >= datetime('now', '-24 hours')))
           ORDER BY notif_id DESC LIMIT 8""",
        (role, uid),
    ).fetchall()

    pending_orders = 0
    if role == "admin":
        pending_orders = db().execute("SELECT COUNT(*) FROM orders WHERE order_status='Pending'").fetchone()[0]

    return jsonify(
        notifications=[dict(r) for r in unread],
        recent=[dict(r) for r in recent],
        pending_orders=pending_orders,
    )

if __name__ == "__main__":
    init_db()
    app.run(debug=True)
