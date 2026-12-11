import os, tempfile
os.environ["TIENDA_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
import app as A

c = A.app.test_client()

pid = c.post("/api/products", json=dict(name="Gaseosa", code="G1", buy_price=1500, sell_price=2500, stock=10)).json["id"]
stock = lambda: [p for p in c.get("/api/products").json if p["id"] == pid][0]["stock"]
assert stock() == 10
assert c.post("/api/restock", json=dict(product_id=pid, qty=20, cost_total=30000)).status_code == 200
assert stock() == 30, "surtir debe SUMAR (10+20=30)"
assert c.post("/api/sales", json=dict(items=[dict(product_id=pid, qty=5)])).status_code == 200
assert stock() == 25, "vender debe RESTAR (30-5=25)"
r = c.post("/api/sales", json=dict(items=[dict(product_id=pid, qty=26)]))
assert r.status_code == 400 and stock() == 25

cu = c.post("/api/customers", json=dict(name="Doña Marta", phone="3001112233", note="Casa 4")).json
cid = cu["id"]
assert c.post("/api/sales", json=dict(
    items=[dict(product_id=pid, qty=4)],
    payment_type="fiado",
    customer_id=cid,
    initial_payment=3000,
    note="Paga el viernes"
)).status_code == 200
assert stock() == 21
assert c.get(f"/api/customers/{cid}/history").json["balance"] == 7000
assert c.post(f"/api/customers/{cid}/abonos", json=dict(amount=5000)).json["balance"] == 2000
assert c.get("/api/dashboard").json["fiados"]["total_debt"] == 2000
print("OK: todas las pruebas pasaron")
