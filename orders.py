"""Transactional order storage. SQLite locally; PostgreSQL when DATABASE_URL is set."""
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

PACKAGES = {
    "nat_35": ("المشروع الوطني — 60 ميجا", 35000),
    "nat_45": ("المشروع الوطني — 125 ميجا", 45000),
    "nat_65": ("المشروع الوطني — 250 ميجا", 65000),
    "nat_100": ("المشروع الوطني — 500 ميجا", 100000),
    "sabah_35": ("شركة صباح — برونز 50 ميجا", 35000),
    "sabah_45": ("شركة صباح — سيلفر 100 ميجا", 45000),
    "sabah_65": ("شركة صباح — جولد 180 ميجا", 65000),
}
STATUS = {"pending":"قيد المراجعة","approved":"مقبول","rejected":"مرفوض","delivered":"تم التسليم","sending":"قيد الإرسال"}
MAX_QUANTITY = 100

def quantity_from(text):
    try:
        if not text or not text.strip().isdecimal():
            return None
        n = int(text.strip())
        return n if 1 <= n <= MAX_QUANTITY else None
    except (ValueError, OverflowError):
        return None

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

class Store:
    def __init__(self, path=None, database_url=None):
        self.url = database_url if database_url is not None else os.getenv("DATABASE_URL", "")
        self.path = path or os.getenv("ORDER_DB_PATH", "data/orders.sqlite3")
        if not self.url:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)

    @contextmanager
    def transaction(self):
        if self.url:
            import psycopg
            from psycopg.rows import dict_row
            conn = psycopg.connect(self.url, row_factory=dict_row, connect_timeout=10)
        else:
            conn = sqlite3.connect(self.path, timeout=15)
            conn.row_factory = sqlite3.Row
        try:
            if not self.url:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def sql(self, c, q, params=()):
        return c.execute(q.replace("?", "%s") if self.url else q, params)

    def init(self):
        with self.transaction() as c:
            self.sql(c, """CREATE TABLE IF NOT EXISTS orders (
              id TEXT PRIMARY KEY, user_id BIGINT NOT NULL, chat_id BIGINT NOT NULL,
              customer TEXT NOT NULL, package TEXT NOT NULL, quantity INTEGER NOT NULL,
              total INTEGER NOT NULL, payment TEXT NOT NULL, detail TEXT NOT NULL,
              status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
              admin_id BIGINT, delivery_codes TEXT, notification_id BIGINT, phone TEXT
            )""")
            if self.url:
                self.sql(c, "ALTER TABLE orders ADD COLUMN IF NOT EXISTS phone TEXT")
            elif "phone" not in {r["name"] for r in self.sql(c, "PRAGMA table_info(orders)").fetchall()}:
                self.sql(c, "ALTER TABLE orders ADD COLUMN phone TEXT")
            self.sql(c, "CREATE INDEX IF NOT EXISTS orders_user_idx ON orders(user_id, created)")
            self.sql(c, """CREATE TABLE IF NOT EXISTS vouchers (
              code TEXT PRIMARY KEY, package TEXT NOT NULL, order_id TEXT, created TEXT NOT NULL
            )""")
            self.sql(c, "CREATE INDEX IF NOT EXISTS vouchers_package_idx ON vouchers(package, order_id)")

    def create(self, oid, user_id, chat_id, customer, package, qty, payment, detail, phone=None):
        if package not in PACKAGES or not isinstance(qty, int) or not 1 <= qty <= MAX_QUANTITY:
            raise ValueError("invalid package or quantity")
        if payment not in ("cash", "transfer") or not detail:
            raise ValueError("invalid payment or detail")
        ts=now()
        with self.transaction() as c:
            cursor=self.sql(c, """INSERT INTO orders(id,user_id,chat_id,customer,package,quantity,total,payment,detail,status,created,updated,phone)
              VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO NOTHING""",
              (oid,user_id,chat_id,customer,package,qty,qty*PACKAGES[package][1],payment,detail,"pending",ts,ts,phone))
            return cursor.rowcount == 1

    def get(self, oid):
        with self.transaction() as c:
            r=self.sql(c,"SELECT * FROM orders WHERE id=?",(oid,)).fetchone()
            return dict(r) if r else None

    def recent(self, user_id=None, limit=10, active=False):
        with self.transaction() as c:
            q="SELECT * FROM orders WHERE 1=1"
            params=[]
            if user_id is not None:
                q+=" AND user_id=?"; params.append(user_id)
            if active:
                q+=" AND status IN ('pending','approved','sending')"
            q+=" ORDER BY created DESC, id DESC LIMIT ?"; params.append(limit)
            return [dict(r) for r in self.sql(c,q,tuple(params)).fetchall()]

    def decision(self, oid, status, admin_id):
        if status not in ("approved","rejected"):
            raise ValueError("invalid decision")
        with self.transaction() as c:
            cur=self.sql(c,"UPDATE orders SET status=?,updated=?,admin_id=? WHERE id=? AND status='pending'",(status,now(),admin_id,oid))
            return cur.rowcount == 1

    def add_stock(self, package, codes):
        if package not in PACKAGES or not codes or len(codes)>100:
            raise ValueError("invalid stock")
        if any(not code or len(code)>160 or any(ch.isspace() for ch in code) for code in codes):
            raise ValueError("invalid code")
        with self.transaction() as c:
            count=0
            for code in codes:
                count+=self.sql(c,"INSERT INTO vouchers(code,package,created) VALUES(?,?,?) ON CONFLICT(code) DO NOTHING",(code,package,now())).rowcount
            return count

    def inventory(self):
        with self.transaction() as c:
            return {r["package"]:r["n"] for r in self.sql(c,"SELECT package,COUNT(*) AS n FROM vouchers WHERE order_id IS NULL GROUP BY package").fetchall()}

    def reserve_delivery(self, oid, admin_id):
        """Reserve unique codes and lock status prior to sending; do not automatically retry uncertain sends."""
        with self.transaction() as c:
            if self.sql(c,"UPDATE orders SET status='sending',updated=?,admin_id=? WHERE id=? AND status='approved' AND payment='transfer'",(now(),admin_id,oid)).rowcount!=1:
                return "state", []
            r=self.sql(c,"SELECT package,quantity FROM orders WHERE id=?",(oid,)).fetchone()
            q="SELECT code FROM vouchers WHERE package=? AND order_id IS NULL ORDER BY code LIMIT ?"
            if self.url:
                q+=" FOR UPDATE SKIP LOCKED"
            codes=[v["code"] for v in self.sql(c,q,(r["package"],r["quantity"])).fetchall()]
            if len(codes)!=r["quantity"]:
                self.sql(c,"UPDATE orders SET status='approved',updated=? WHERE id=?",(now(),oid))
                return "stock", []
            for code in codes:
                self.sql(c,"UPDATE vouchers SET order_id=? WHERE code=? AND order_id IS NULL",(oid,code))
            self.sql(c,"UPDATE orders SET delivery_codes=? WHERE id=?",("\n".join(codes),oid))
            return "ok", codes

    def finish_delivery(self, oid, admin_id, message_id=None, cash=False):
        expected="approved" if cash else "sending"
        method="cash" if cash else "transfer"
        with self.transaction() as c:
            return self.sql(c,"UPDATE orders SET status='delivered',updated=?,admin_id=?,notification_id=? WHERE id=? AND status=? AND payment=?",(now(),admin_id,message_id,oid,expected,method)).rowcount==1

    def sales(self):
        with self.transaction() as c:
            return [dict(r) for r in self.sql(c,"SELECT payment,COUNT(*) AS n,COALESCE(SUM(total),0) AS total FROM orders WHERE status='delivered' GROUP BY payment").fetchall()]

def new_id():
    return uuid.uuid4().hex[:16].upper()
