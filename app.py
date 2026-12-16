import os, sqlite3
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, flash, g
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
        created_at TEXT DEFAULT CURRENT_TIMESTAMP, FOREIGN KEY(user_id) REFERENCES users(user_id));
    CREATE TABLE IF NOT EXISTS order_items(
        item_id INTEGER PRIMARY KEY AUTOINCREMENT, order_id INTEGER NOT NULL, food_id INTEGER NOT NULL,
        quantity INTEGER NOT NULL, price REAL NOT NULL,
        FOREIGN KEY(order_id) REFERENCES orders(order_id), FOREIGN KEY(food_id) REFERENCES food_items(food_id));
    """)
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

@app.context_processor
def inject():
    return dict(cart_count=sum(session.get("cart", {}).values()), statuses=STATUSES)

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
            db().execute("INSERT INTO users(name,email,password_hash,role) VALUES(?,?,?,'student')",
                         (name, email, generate_password_hash(pw)))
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
    items, total = cart_items()
    pickup = request.form.get("pickup_time", "")
    if not items or not pickup:
        flash("Your cart is empty or pickup time is missing."); return redirect(url_for("cart"))
    if any(i["food"]["availability"] != "Available" for i in items):
        flash("Remove out-of-stock items before ordering."); return redirect(url_for("cart"))
    cur = db().execute("INSERT INTO orders(user_id,total_amount,pickup_time) VALUES(?,?,?)",
                       (session["user_id"], total, pickup))
    for i in items:
        db().execute("INSERT INTO order_items(order_id,food_id,quantity,price) VALUES(?,?,?,?)",
                     (cur.lastrowid, i["food"]["food_id"], i["qty"], i["food"]["price"]))
    db().commit()
    session.pop("cart", None)
    return redirect(url_for("confirmation", order_id=cur.lastrowid))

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
    stats = dict(total=c("SELECT COUNT(*) FROM orders"),
                 pending=c("SELECT COUNT(*) FROM orders WHERE order_status='Pending'"),
                 foods=c("SELECT COUNT(*) FROM food_items WHERE availability='Available'"))
    return render_template("admin_dashboard.html", stats=stats)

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
        else:
            db().execute("INSERT INTO food_items(food_name,description,price,category,availability,image) VALUES(?,?,?,?,?,?)",
                         vals + (fname,))
        db().commit(); flash("Food item saved.")
        return redirect(url_for("admin_foods"))
    return render_template("food_form.html", food=food, categories=CATEGORIES)

@app.route("/admin/foods/delete/<int:food_id>", methods=["POST"])
@admin_required
def delete_food(food_id):
    if db().execute("SELECT 1 FROM order_items WHERE food_id=?", (food_id,)).fetchone():
        flash("This item is in past orders, so it was marked Out of Stock instead of deleted.")
        db().execute("UPDATE food_items SET availability='Out of Stock' WHERE food_id=?", (food_id,))
    else:
        db().execute("DELETE FROM food_items WHERE food_id=?", (food_id,)); flash("Item deleted.")
    db().commit()
    return redirect(url_for("admin_foods"))

@app.route("/admin/foods/toggle/<int:food_id>", methods=["POST"])
@admin_required
def toggle_food(food_id):
    db().execute("""UPDATE food_items SET availability=CASE availability WHEN 'Available'
                    THEN 'Out of Stock' ELSE 'Available' END WHERE food_id=?""", (food_id,))
    db().commit()
    return redirect(url_for("admin_foods"))

@app.route("/admin/orders")
@admin_required
def admin_orders():
    return render_template("admin_orders.html", orders=orders_with_items())

@app.route("/admin/orders/<int:order_id>/status", methods=["POST"])
@admin_required
def update_status(order_id):
    status = request.form["status"]
    if status in STATUSES + ["Rejected"]:
        db().execute("UPDATE orders SET order_status=? WHERE order_id=?", (status, order_id)); db().commit()
    return redirect(url_for("admin_orders"))

if __name__ == "__main__":
    init_db()
    app.run(debug=True)
