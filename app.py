import os, json, sqlite3
from datetime import datetime, timedelta, timezone
from flask import Flask, request, jsonify, send_file

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("America/Bogota")
except Exception:
    TZ = timezone(timedelta(hours=-5))

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("TIENDA_DB", os.path.join(BASE, "data", "tienda.db"))
BK = os.path.join(BASE, "backups")
os.makedirs(os.path.dirname(DB), exist_ok=True)
os.makedirs(BK, exist_ok=True)
LOW = 5  # "poco inventario" = 5 unidades o menos

DB_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DB_URL.startswith("postgres://"):
    DB_URL = "postgresql://" + DB_URL[len("postgres://"):]

USE_PG = bool(DB_URL)
if USE_PG:
    import psycopg2
    import psycopg2.extras
    IntegrityErrors = (sqlite3.IntegrityError, psycopg2.IntegrityError)
else:
    IntegrityErrors = (sqlite3.IntegrityError,)

app = Flask(__name__, static_folder="static", static_url_path="")

SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  code TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  category TEXT DEFAULT '',
  buy_price REAL NOT NULL,
  sell_price REAL NOT NULL,
  stock INTEGER NOT NULL DEFAULT 0 CHECK(stock>=0),
  description TEXT DEFAULT '',
  active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sales(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL,
  total REAL NOT NULL,
  payment_type TEXT NOT NULL DEFAULT 'contado',
  customer_id INTEGER,
  paid_amount REAL NOT NULL DEFAULT 0,
  note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS movements(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  type TEXT NOT NULL,
  date TEXT NOT NULL,
  product_id INTEGER NOT NULL,
  product_name TEXT NOT NULL,
  qty INTEGER NOT NULL,
  unit_price REAL NOT NULL,
  unit_cost REAL NOT NULL,
  total REAL NOT NULL,
  stock_before INTEGER NOT NULL,
  stock_after INTEGER NOT NULL,
  sale_id INTEGER,
  note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS customers(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  phone TEXT DEFAULT '',
  note TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS credit_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  customer_id INTEGER NOT NULL,
  type TEXT NOT NULL,
  date TEXT NOT NULL,
  amount REAL NOT NULL,
  sale_id INTEGER,
  note TEXT DEFAULT ''
);
"""

SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS products(
  id SERIAL PRIMARY KEY,
  code TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  category TEXT DEFAULT '',
  buy_price DOUBLE PRECISION NOT NULL,
  sell_price DOUBLE PRECISION NOT NULL,
  stock INTEGER NOT NULL DEFAULT 0 CHECK(stock>=0),
  description TEXT DEFAULT '',
  active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS sales(
  id SERIAL PRIMARY KEY,
  date TEXT NOT NULL,
  total DOUBLE PRECISION NOT NULL,
  payment_type TEXT NOT NULL DEFAULT 'contado',
  customer_id INTEGER,
  paid_amount DOUBLE PRECISION NOT NULL DEFAULT 0,
  note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS movements(
  id SERIAL PRIMARY KEY,
  type TEXT NOT NULL,
  date TEXT NOT NULL,
  product_id INTEGER NOT NULL,
  product_name TEXT NOT NULL,
  qty INTEGER NOT NULL,
  unit_price DOUBLE PRECISION NOT NULL,
  unit_cost DOUBLE PRECISION NOT NULL,
  total DOUBLE PRECISION NOT NULL,
  stock_before INTEGER NOT NULL,
  stock_after INTEGER NOT NULL,
  sale_id INTEGER,
  note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS customers(
  id SERIAL PRIMARY KEY,
  name TEXT NOT NULL,
  phone TEXT DEFAULT '',
  note TEXT DEFAULT '',
  created_at TEXT NOT NULL,
  active INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS credit_ledger(
  id SERIAL PRIMARY KEY,
  customer_id INTEGER NOT NULL,
  type TEXT NOT NULL,
  date TEXT NOT NULL,
  amount DOUBLE PRECISION NOT NULL,
  sale_id INTEGER,
  note TEXT DEFAULT ''
);
"""

class DBConn:
    def __init__(self):
        if USE_PG:
            self.conn = psycopg2.connect(DB_URL, cursor_factory=psycopg2.extras.RealDictCursor)
            self.cur = self.conn.cursor()
        else:
            self.conn = sqlite3.connect(DB)
            self.conn.row_factory = sqlite3.Row
            self.cur = self.conn.cursor()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                self.conn.rollback()
            else:
                self.conn.commit()
        finally:
            self.cur.close()
            self.conn.close()

    def begin_write(self):
        if USE_PG:
            self.cur.execute("LOCK TABLE products, customers, sales, movements, credit_ledger IN SHARE ROW EXCLUSIVE MODE")
        else:
            self.cur.execute("BEGIN IMMEDIATE")

    def execute(self, sql, args=()):
        if USE_PG:
            sql = sql.replace("?", "%s")
        self.cur.execute(sql, args)
        return self.cur

    def insert(self, sql, args=()):
        if USE_PG:
            sql = sql.replace("?", "%s") + " RETURNING id"
            self.cur.execute(sql, args)
            return self.cur.fetchone()["id"]
        self.cur.execute(sql, args)
        return self.cur.lastrowid

def db():
    return DBConn()

def init():
    with db() as c:
        if USE_PG:
            c.execute(SCHEMA_PG)
        else:
            c.cur.executescript(SCHEMA_SQLITE)

def rows(c, sql, args=()):
    return [dict(r) for r in c.execute(sql, args).fetchall()]

def now_dt():
    return datetime.now(TZ)

def now():
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")

@app.errorhandler(ValueError)
def bad(e):
    return jsonify(error=str(e)), 400

@app.errorhandler(Exception)
def handle_err(e):
    if isinstance(e, IntegrityErrors):
        return jsonify(error="Ya existe un producto con ese código"), 400
    raise e

@app.get("/")
def index():
    return app.send_static_file("index.html")

def pdata(d):
    name, code = (d.get("name") or "").strip(), (d.get("code") or "").strip()
    if not name or not code:
        raise ValueError("Nombre y código son obligatorios")
    try:
        b, s, st = float(d["buy_price"]), float(d["sell_price"]), int(d.get("stock") or 0)
    except (KeyError, TypeError, ValueError):
        raise ValueError("Revisa los precios y la cantidad")
    if min(b, s, st) < 0:
        raise ValueError("No se permiten valores negativos")
    return name, code, (d.get("category") or "").strip(), b, s, st, (d.get("description") or "").strip()

def log(c, typ, date, p, qty, price, cost, total, before, after, sale_id=None, note=""):
    c.execute(
        "INSERT INTO movements(type,date,product_id,product_name,qty,unit_price,unit_cost,total,"
        "stock_before,stock_after,sale_id,note) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (typ, date, p["id"], p["name"], qty, price, cost, total, before, after, sale_id, note),
    )

def customer_balance(c, cid):
    r = c.execute(
        "SELECT COALESCE(SUM(CASE WHEN type='fiado' THEN amount ELSE -amount END), 0) AS bal "
        "FROM credit_ledger WHERE customer_id=?",
        (cid,),
    ).fetchone()
    return float(r["bal"] or 0)

# ---------- Productos ----------
@app.get("/api/products")
def products():
    q = "%" + (request.args.get("q") or "").strip().lower() + "%"
    with db() as c:
        return jsonify(
            rows(
                c,
                "SELECT * FROM products WHERE active=1 AND (LOWER(name) LIKE ? OR LOWER(code) LIKE ? OR LOWER(category) LIKE ?) "
                "ORDER BY name",
                (q, q, q),
            )
        )

@app.post("/api/products")
def product_new():
    name, code, cat, b, s, st, desc = pdata(request.json or {})
    with db() as c:
        pid = c.insert(
            "INSERT INTO products(code,name,category,buy_price,sell_price,stock,description) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, name, cat, b, s, st, desc),
        )
        if st > 0:
            log(c, "surtido", now(), dict(id=pid, name=name), st, b, b, b * st, 0, st, note="Inventario inicial")
    return jsonify(id=pid)

@app.put("/api/products/<int:pid>")
def product_edit(pid):
    d = request.json or {}
    name, code, cat, b, s, st, desc = pdata(d)
    with db() as c:
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            raise ValueError("El producto no existe")
        if "stock" in d and d["stock"] is not None:
            new_st = st
            c.execute(
                "UPDATE products SET code=?,name=?,category=?,buy_price=?,sell_price=?,stock=?,description=? WHERE id=? AND active=1",
                (code, name, cat, b, s, new_st, desc, pid),
            )
            if new_st != p["stock"]:
                diff = abs(new_st - p["stock"])
                log(c, "ajuste", now(), dict(id=pid, name=name), diff, b, b, b * diff, p["stock"], new_st, note="Ajuste manual de unidades")
        else:
            c.execute(
                "UPDATE products SET code=?,name=?,category=?,buy_price=?,sell_price=?,description=? WHERE id=? AND active=1",
                (code, name, cat, b, s, desc, pid),
            )
    return jsonify(ok=True)

@app.delete("/api/products/<int:pid>")
def product_del(pid):
    with db() as c:
        c.execute("UPDATE products SET active=0, code=code||'#del'||CAST(id AS TEXT) WHERE id=?", (pid,))
    return jsonify(ok=True)

# ---------- Surtidos (SUMAN) ----------
@app.post("/api/restock")
def restock():
    d = request.json or {}
    try:
        pid, qty, cost = int(d["product_id"]), int(d["qty"]), float(d["cost_total"])
        day = d.get("date") or now_dt().strftime("%Y-%m-%d")
        datetime.strptime(day, "%Y-%m-%d")
    except (KeyError, TypeError, ValueError):
        raise ValueError("Datos del surtido inválidos")
    if qty <= 0 or cost < 0:
        raise ValueError("La cantidad debe ser mayor a 0 y el costo no puede ser negativo")
    date = day + " " + now_dt().strftime("%H:%M:%S")
    with db() as c:
        c.begin_write()
        p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
        if not p:
            raise ValueError("El producto no existe")
        after = p["stock"] + qty
        unit = cost / qty
        c.execute("UPDATE products SET stock=?, buy_price=? WHERE id=?", (after, unit, pid))
        log(c, "surtido", date, p, qty, unit, unit, cost, p["stock"], after)
    return jsonify(stock=after)

# ---------- Personas que deben (Fiados) ----------
@app.get("/api/customers")
def customers_list():
    q = "%" + (request.args.get("q") or "").strip().lower() + "%"
    only_debt = request.args.get("debt") == "1"
    with db() as c:
        sql = """
            SELECT cu.*,
              COALESCE(SUM(CASE WHEN cl.type='fiado' THEN cl.amount ELSE 0 END), 0) AS total_fiado,
              COALESCE(SUM(CASE WHEN cl.type='abono' THEN cl.amount ELSE 0 END), 0) AS total_abonos,
              COALESCE(SUM(CASE WHEN cl.type='fiado' THEN cl.amount ELSE -cl.amount END), 0) AS balance,
              MAX(cl.date) AS last_activity
            FROM customers cu
            LEFT JOIN credit_ledger cl ON cl.customer_id = cu.id
            WHERE cu.active = 1 AND (LOWER(cu.name) LIKE ? OR LOWER(cu.phone) LIKE ? OR LOWER(cu.note) LIKE ?)
            GROUP BY cu.id
        """
        if only_debt:
            sql += " HAVING COALESCE(SUM(CASE WHEN cl.type='fiado' THEN cl.amount ELSE -cl.amount END), 0) > 0.001"
        sql += " ORDER BY balance DESC, cu.name ASC"
        return jsonify(rows(c, sql, (q, q, q)))

@app.post("/api/customers")
def customer_new():
    d = request.json or {}
    name = (d.get("name") or "").strip()
    if not name:
        raise ValueError("Escribe el nombre de la persona")
    phone = (d.get("phone") or "").strip()
    note = (d.get("note") or "").strip()
    with db() as c:
        cid = c.insert(
            "INSERT INTO customers(name,phone,note,created_at) VALUES(?,?,?,?)",
            (name, phone, note, now()),
        )
    return jsonify(id=cid, name=name, phone=phone, note=note, balance=0)

@app.put("/api/customers/<int:cid>")
def customer_edit(cid):
    d = request.json or {}
    name = (d.get("name") or "").strip()
    if not name:
        raise ValueError("Escribe el nombre de la persona")
    phone = (d.get("phone") or "").strip()
    note = (d.get("note") or "").strip()
    with db() as c:
        c.execute("UPDATE customers SET name=?, phone=?, note=? WHERE id=? AND active=1", (name, phone, note, cid))
    return jsonify(ok=True)

@app.delete("/api/customers/<int:cid>")
def customer_del(cid):
    with db() as c:
        bal = customer_balance(c, cid)
        if bal > 0.001:
            raise ValueError(f"No se puede borrar: todavía te debe ${bal:,.0f}")
        c.execute("UPDATE customers SET active=0 WHERE id=?", (cid,))
    return jsonify(ok=True)

@app.get("/api/customers/<int:cid>/history")
def customer_history(cid):
    with db() as c:
        cu = c.execute("SELECT * FROM customers WHERE id=?", (cid,)).fetchone()
        if not cu:
            raise ValueError("Persona no encontrada")
        entries = rows(
            c,
            "SELECT * FROM credit_ledger WHERE customer_id=? ORDER BY id DESC LIMIT 200",
            (cid,),
        )
        return jsonify(customer=dict(cu), balance=customer_balance(c, cid), entries=entries)

@app.post("/api/customers/<int:cid>/abonos")
def customer_abono(cid):
    d = request.json or {}
    try:
        amount = float(d["amount"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Ingresa un valor válido para el abono")
    if amount <= 0:
        raise ValueError("El abono debe ser mayor a 0")
    note = (d.get("note") or "").strip() or "Abono recibido"
    with db() as c:
        c.begin_write()
        cu = c.execute("SELECT * FROM customers WHERE id=? AND active=1", (cid,)).fetchone()
        if not cu:
            raise ValueError("La persona no existe")
        bal = customer_balance(c, cid)
        if amount > bal + 0.01:
            raise ValueError(f"El abono (${amount:,.0f}) es mayor a lo que debe (${bal:,.0f})")
        c.execute(
            "INSERT INTO credit_ledger(customer_id,type,date,amount,note) VALUES(?,?,?,?,?)",
            (cid, "abono", now(), amount, note),
        )
        new_bal = max(0.0, bal - amount)
    return jsonify(ok=True, balance=new_bal)

@app.post("/api/customers/<int:cid>/charge")
def customer_direct_charge(cid):
    d = request.json or {}
    try:
        amount = float(d["amount"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Ingresa un valor válido")
    if amount <= 0:
        raise ValueError("El valor anotado debe ser mayor a 0")
    note = (d.get("note") or "").strip()
    if not note:
        raise ValueError("Escribe qué llevó fiado")
    with db() as c:
        c.begin_write()
        cu = c.execute("SELECT * FROM customers WHERE id=? AND active=1", (cid,)).fetchone()
        if not cu:
            raise ValueError("La persona no existe")
        c.execute(
            "INSERT INTO credit_ledger(customer_id,type,date,amount,note) VALUES(?,?,?,?,?)",
            (cid, "fiado", now(), amount, note),
        )
        new_bal = customer_balance(c, cid)
    return jsonify(ok=True, balance=new_bal)

# ---------- Ventas (Contado y Fiado - RESTAN UNIDADES) ----------
@app.post("/api/sales")
def sale():
    payload = request.json or {}
    items = payload.get("items") or []
    if not items:
        raise ValueError("Agrega al menos un producto")
    payment_type = (payload.get("payment_type") or "contado").strip().lower()
    if payment_type not in ("contado", "fiado"):
        raise ValueError("Tipo de pago inválido")
    customer_id = payload.get("customer_id")
    sale_note = (payload.get("note") or "").strip()

    try:
        initial_payment = float(payload.get("initial_payment") or 0)
    except (TypeError, ValueError):
        raise ValueError("El abono inicial debe ser un número válido")
    if initial_payment < 0:
        raise ValueError("El abono inicial no puede ser negativo")

    merged = {}
    try:
        for it in items:
            merged[int(it["product_id"])] = merged.get(int(it["product_id"]), 0) + int(it["qty"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Datos de venta inválidos")

    date = now()
    with db() as c:
        c.begin_write()
        cu = None
        if payment_type == "fiado":
            if not customer_id:
                raise ValueError("Elige a quién se le va a fiar")
            cu = c.execute("SELECT * FROM customers WHERE id=? AND active=1", (int(customer_id),)).fetchone()
            if not cu:
                raise ValueError("La persona seleccionada no existe")

        lines, total = [], 0.0
        for pid, qty in merged.items():
            p = c.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
            if not p:
                raise ValueError("Un producto de la lista ya no existe")
            if qty <= 0:
                raise ValueError("Las cantidades deben ser mayores a 0")
            if qty > p["stock"]:
                raise ValueError(f"No alcanzan las unidades de {p['name']}: solo hay {p['stock']}")
            lines.append((p, qty))
            total += qty * p["sell_price"]

        if payment_type == "fiado" and initial_payment > total + 0.01:
            raise ValueError("El abono inicial no puede ser mayor al total")

        paid_amount = total if payment_type == "contado" else initial_payment
        cid_val = cu["id"] if cu else None

        sid = c.insert(
            "INSERT INTO sales(date,total,payment_type,customer_id,paid_amount,note) VALUES(?,?,?,?,?,?)",
            (date, total, payment_type, cid_val, paid_amount, sale_note),
        )

        summary_parts = []
        for p, qty in lines:
            after = p["stock"] - qty
            c.execute("UPDATE products SET stock=? WHERE id=?", (after, p["id"]))
            mov_note = f"Fiado a {cu['name']}" if cu else sale_note
            log(c, "venta", date, p, qty, p["sell_price"], p["buy_price"], qty * p["sell_price"], p["stock"], after, sid, mov_note)
            summary_parts.append(f"{p['name']} x{qty}")

        if payment_type == "fiado":
            items_desc = ", ".join(summary_parts)
            if sale_note:
                items_desc = f"{items_desc} ({sale_note})"
            c.execute(
                "INSERT INTO credit_ledger(customer_id,type,date,amount,sale_id,note) VALUES(?,?,?,?,?,?)",
                (cu["id"], "fiado", date, total, sid, items_desc),
            )
            if initial_payment > 0:
                c.execute(
                    "INSERT INTO credit_ledger(customer_id,type,date,amount,sale_id,note) VALUES(?,?,?,?,?,?)",
                    (cu["id"], "abono", date, initial_payment, sid, "Abono al momento de llevar"),
                )

    return jsonify(id=sid, total=total, payment_type=payment_type, paid_amount=paid_amount)

@app.delete("/api/sales/<int:sid>")
def sale_delete(sid):
    with db() as c:
        c.begin_write()
        s = c.execute("SELECT * FROM sales WHERE id=?", (sid,)).fetchone()
        if not s:
            raise ValueError("La venta no existe o ya fue eliminada")
        items = rows(c, "SELECT * FROM movements WHERE sale_id=? AND type='venta'", (sid,))
        for it in items:
            c.execute("UPDATE products SET stock = stock + ? WHERE id=?", (it["qty"], it["product_id"]))
        c.execute("DELETE FROM credit_ledger WHERE sale_id=?", (sid,))
        c.execute("DELETE FROM movements WHERE sale_id=?", (sid,))
        c.execute("DELETE FROM sales WHERE id=?", (sid,))
    return jsonify(ok=True)

# ---------- Historial ----------
@app.get("/api/movements")
def movements():
    a = request.args
    sql = [
        "SELECT m.*, s.payment_type, cu.name AS customer_name "
        "FROM movements m "
        "LEFT JOIN products p ON p.id=m.product_id "
        "LEFT JOIN sales s ON s.id=m.sale_id "
        "LEFT JOIN customers cu ON cu.id=s.customer_id "
        "WHERE 1=1"
    ]
    args = []
    if a.get("type") in ("venta", "surtido", "ajuste"):
        sql.append("AND m.type=?")
        args.append(a["type"])
    elif a.get("type") == "fiado":
        sql.append("AND m.type='venta' AND s.payment_type='fiado'")
    if a.get("q"):
        sql.append("AND (LOWER(m.product_name) LIKE ? OR LOWER(p.code) LIKE ? OR LOWER(cu.name) LIKE ? OR LOWER(m.note) LIKE ?)")
        args += ["%" + a["q"].lower() + "%"] * 4
    if a.get("from"):
        sql.append("AND m.date>=?")
        args.append(a["from"])
    if a.get("to"):
        sql.append("AND m.date<=?")
        args.append(a["to"] + " 23:59:59")
    sql.append("ORDER BY m.id DESC LIMIT 500")
    with db() as c:
        return jsonify(rows(c, " ".join(sql), args))

@app.get("/api/credit-movements")
def credit_movements():
    q = "%" + (request.args.get("q") or "").strip().lower() + "%"
    with db() as c:
        return jsonify(
            rows(
                c,
                "SELECT cl.*, cu.name AS customer_name FROM credit_ledger cl "
                "JOIN customers cu ON cu.id=cl.customer_id "
                "WHERE LOWER(cu.name) LIKE ? OR LOWER(cl.note) LIKE ? ORDER BY cl.id DESC LIMIT 300",
                (q, q),
            )
        )

# ---------- Panel y reportes ----------
def period(c, since):
    base = dict(
        c.execute(
            "SELECT COALESCE(SUM(total),0) AS sold, COALESCE(SUM(qty*(unit_price-unit_cost)),0) AS profit, "
            "COUNT(DISTINCT sale_id) AS sales FROM movements WHERE type='venta' AND date>=?",
            (since,),
        ).fetchone()
    )
    cash_sales = float(
        c.execute(
            "SELECT COALESCE(SUM(total),0) AS v FROM sales WHERE payment_type='contado' AND date>=?",
            (since,),
        ).fetchone()["v"]
        or 0
    )
    abonos = float(
        c.execute(
            "SELECT COALESCE(SUM(amount),0) AS v FROM credit_ledger WHERE type='abono' AND date>=?",
            (since,),
        ).fetchone()["v"]
        or 0
    )
    fiado_new = float(
        c.execute(
            "SELECT COALESCE(SUM(amount),0) AS v FROM credit_ledger WHERE type='fiado' AND date>=?",
            (since,),
        ).fetchone()["v"]
        or 0
    )
    restock_spent = float(
        c.execute(
            "SELECT COALESCE(SUM(total),0) AS v FROM movements WHERE type='surtido' AND date>=?",
            (since,),
        ).fetchone()["v"]
        or 0
    )
    base["cash_in"] = cash_sales + abonos
    base["abonos"] = abonos
    base["fiado_new"] = fiado_new
    base["restock_spent"] = restock_spent
    return base

def since_dates():
    t = now_dt().date()
    return {
        "day": str(t),
        "week": str(t - timedelta(days=t.weekday())),
        "month": t.replace(day=1).isoformat(),
        "all": "0000",
    }

def build_daily_reports(c):
    sales_list = rows(
        c,
        "SELECT s.id, s.date, s.total, s.payment_type, cu.name AS customer_name "
        "FROM sales s LEFT JOIN customers cu ON cu.id=s.customer_id "
        "ORDER BY s.date DESC, s.id DESC LIMIT 1500"
    )
    mov_list = rows(
        c,
        "SELECT sale_id, date, product_name, qty, total, qty*(unit_price-unit_cost) AS profit "
        "FROM movements WHERE type='venta' ORDER BY id ASC LIMIT 5000"
    )
    abono_list = rows(
        c,
        "SELECT date, amount FROM credit_ledger WHERE type='abono' ORDER BY id DESC LIMIT 1500"
    )

    sale_items = {}
    sale_profit = {}
    for m in mov_list:
        sid = m.get("sale_id")
        if sid is not None:
            sale_items.setdefault(sid, []).append(f"{m['product_name']} x{m['qty']}")
            sale_profit[sid] = sale_profit.get(sid, 0.0) + float(m.get("profit") or 0)

    days_map = {}

    def ensure_day(d_str):
        if d_str not in days_map:
            days_map[d_str] = {
                "day": d_str,
                "sales": 0,
                "sold": 0.0,
                "profit": 0.0,
                "contado": 0.0,
                "fiado": 0.0,
                "abonos": 0.0,
                "prod_qty": {},
                "details": [],
            }
        return days_map[d_str]

    for s in sales_list:
        d_str = (s.get("date") or "")[:10]
        if not d_str:
            continue
        rec = ensure_day(d_str)
        tot = float(s.get("total") or 0)
        prof = sale_profit.get(s["id"], 0.0)
        rec["sales"] += 1
        rec["sold"] += tot
        rec["profit"] += prof
        if s.get("payment_type") == "fiado":
            rec["fiado"] += tot
        else:
            rec["contado"] += tot
        rec["details"].append({
            "id": s["id"],
            "time": (s.get("date") or "")[11:16],
            "total": tot,
            "payment_type": s.get("payment_type") or "contado",
            "customer_name": s.get("customer_name") or "",
            "items": ", ".join(sale_items.get(s["id"], [])) or "Venta",
        })

    for m in mov_list:
        d_str = (m.get("date") or "")[:10]
        if d_str in days_map:
            pq = days_map[d_str]["prod_qty"]
            pname = m.get("product_name") or ""
            pq[pname] = pq.get(pname, 0) + int(m.get("qty") or 0)

    for a in abono_list:
        d_str = (a.get("date") or "")[:10]
        if d_str:
            rec = ensure_day(d_str)
            rec["abonos"] += float(a.get("amount") or 0)

    result = []
    for d_str in sorted(days_map.keys(), reverse=True):
        rec = days_map[d_str]
        pq = rec.pop("prod_qty")
        rec["items_summary"] = ", ".join(f"{k} x{v}" for k, v in pq.items())
        result.append(rec)
    return result

@app.get("/api/dashboard")
def dashboard():
    s = since_dates()
    agg_fn = "string_agg" if USE_PG else "group_concat"
    with db() as c:
        today = period(c, s["day"])
        t = now_dt().date()
        sold = {
            r["d"]: r["t"]
            for r in c.execute(
                "SELECT substr(date,1,10) AS d, SUM(total) AS t FROM movements WHERE type='venta' AND date>=? GROUP BY substr(date,1,10)",
                (str(t - timedelta(days=6)),),
            )
        }
        chart = [
            dict(label=(t - timedelta(days=i)).strftime("%d/%m"), value=sold.get(str(t - timedelta(days=i)), 0))
            for i in range(6, -1, -1)
        ]
        agg = dict(
            c.execute("SELECT COUNT(*) AS refs, COALESCE(SUM(stock),0) AS units FROM products WHERE active=1").fetchone()
        )
        debt_row = c.execute(
            "SELECT COALESCE(SUM(CASE WHEN cl.type='fiado' THEN cl.amount ELSE -cl.amount END), 0) AS total_debt "
            "FROM credit_ledger cl JOIN customers cu ON cu.id=cl.customer_id WHERE cu.active=1"
        ).fetchone()
        debtors_count = c.execute(
            "SELECT COUNT(*) AS cnt FROM ("
            "  SELECT cu.id "
            "  FROM customers cu JOIN credit_ledger cl ON cl.customer_id=cu.id "
            "  WHERE cu.active=1 GROUP BY cu.id "
            "  HAVING SUM(CASE WHEN cl.type='fiado' THEN cl.amount ELSE -cl.amount END) > 0.001"
            ") sub"
        ).fetchone()["cnt"]

        return jsonify(
            today=today,
            products=agg,
            fiados=dict(total_debt=float(debt_row["total_debt"] or 0), debtors=debtors_count),
            low_limit=LOW,
            chart=chart,
            low=rows(
                c,
                "SELECT id,name,code,stock,sell_price FROM products WHERE active=1 AND stock<=? ORDER BY stock LIMIT 10",
                (LOW,),
            ),
            last_sales=rows(
                c,
                f"SELECT s.id,s.date,s.total,s.payment_type,cu.name AS customer_name,"
                f"(SELECT {agg_fn}(product_name||' x'||CAST(qty AS TEXT), ', ') FROM movements WHERE sale_id=s.id) AS items "
                f"FROM sales s LEFT JOIN customers cu ON cu.id=s.customer_id "
                f"ORDER BY s.id DESC LIMIT 8",
            ),
        )

@app.get("/api/reports")
def reports():
    with db() as c:
        return jsonify(
            periods={k: period(c, v) for k, v in since_dates().items()},
            daily=build_daily_reports(c),
            top=rows(
                c,
                "SELECT product_name AS name, SUM(qty) AS qty, SUM(total) AS total FROM movements WHERE type='venta' "
                "GROUP BY product_id, product_name ORDER BY qty DESC LIMIT 10",
            ),
            most=rows(c, "SELECT name,stock FROM products WHERE active=1 ORDER BY stock DESC LIMIT 5"),
            least=rows(c, "SELECT name,stock FROM products WHERE active=1 ORDER BY stock ASC LIMIT 5"),
        )

# ---------- Copia de seguridad ----------
@app.get("/api/backup")
def backup():
    if USE_PG:
        f = os.path.join(BK, "tienda_backup_" + now_dt().strftime("%Y%m%d_%H%M%S") + ".json")
        with db() as c:
            data = {
                t: rows(c, f"SELECT * FROM {t} ORDER BY id")
                for t in ("products", "sales", "movements", "customers", "credit_ledger")
            }
        with open(f, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
        return send_file(f, as_attachment=True)
    f = os.path.join(BK, "tienda_" + now_dt().strftime("%Y%m%d_%H%M%S") + ".db")
    src, dst = sqlite3.connect(DB), sqlite3.connect(f)
    src.backup(dst)
    dst.close()
    src.close()
    return send_file(f, as_attachment=True)

init()

def lan_ip():
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "IP-DEL-PC"
    finally:
        s.close()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    if not os.environ.get("RENDER"):
        import threading, webbrowser
        print("\n==============================================")
        print("  MI TIENDA - Control personal de inventario y fiados")
        print(f"  En este computador:  http://localhost:{port}")
        print(f"  En tu celular (mismo WiFi):  http://{lan_ip()}:{port}")
        print("  Para cerrar el programa cierra esta ventana.")
        print("==============================================\n")
        threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=port, debug=False)
