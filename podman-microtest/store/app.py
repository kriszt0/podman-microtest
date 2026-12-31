import json, os, re, socket, time
from contextlib import contextmanager
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import pymysql

NODE = socket.gethostname()
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS parcels(id INT AUTO_INCREMENT PRIMARY KEY, sender VARCHAR(100) NOT NULL,"
    " recipient VARCHAR(100) NOT NULL, city VARCHAR(100) NOT NULL, weight DECIMAL(6,2) NOT NULL,"
    " status TINYINT NOT NULL DEFAULT 0) CHARACTER SET utf8mb4",
    "CREATE TABLE IF NOT EXISTS parcel_events(id INT AUTO_INCREMENT PRIMARY KEY, parcel_id INT NOT NULL,"
    " status TINYINT NOT NULL, created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP, node VARCHAR(64) NOT NULL,"
    " FOREIGN KEY(parcel_id) REFERENCES parcels(id) ON DELETE CASCADE)",
    "ALTER TABLE parcels ADD COLUMN IF NOT EXISTS phone VARCHAR(30) NOT NULL DEFAULT '',"
    " ADD COLUMN IF NOT EXISTS zip VARCHAR(10) NOT NULL DEFAULT '', ADD COLUMN IF NOT EXISTS address VARCHAR(150) NOT NULL DEFAULT '',"
    " ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'Normál', ADD COLUMN IF NOT EXISTS cod INT NOT NULL DEFAULT 0",
    "CREATE TABLE IF NOT EXISTS request_log(id BIGINT AUTO_INCREMENT PRIMARY KEY, created TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,"
    " api_node VARCHAR(64), node VARCHAR(64), op VARCHAR(80), status SMALLINT, ms FLOAT)",
    "CREATE TABLE IF NOT EXISTS test_runs(id INT AUTO_INCREMENT PRIMARY KEY, data TEXT NOT NULL)",
)
ready = False

@contextmanager
def db():
    global ready
    with open("/run/secrets/mt-db-pass") as f:
        password = f.read().strip()
    con = pymysql.connect(host=os.environ.get("DB_HOST", "db"), user="app", password=password,
                          database="microtest", charset="utf8mb4", connect_timeout=2)
    try:
        with con.cursor() as cur:
            if not ready:
                for statement in SCHEMA:
                    cur.execute(statement)
                ready = True
            yield cur
        con.commit()
    finally:
        con.close()

def add_event(cur, parcel_id):
    cur.execute("INSERT INTO parcel_events(parcel_id, status, node) "
                "SELECT id, status, %s FROM parcels WHERE id=%s", (NODE, parcel_id))

FIELDS = ("sender", "recipient", "phone", "zip", "city", "address", "kind")
LIMITS = (100, 100, 30, 10, 100, 150, 20)

def list_parcels():
    with db() as cur:
        cur.execute(f"SELECT id, {', '.join(FIELDS)}, weight, cod, status FROM parcels ORDER BY id DESC LIMIT 100")
        parcels = {}
        for i, *texts, w, cod, st in cur.fetchall():
            parcels[i] = dict(zip(FIELDS, texts), id=i, code=f"CS{i:06d}", weight=float(w), cod=cod, status=st, events=[])
        cur.execute("SELECT parcel_id, status, UNIX_TIMESTAMP(created), node FROM parcel_events "
                    "WHERE parcel_id >= %s ORDER BY id", (min(parcels, default=0),))
        for pid, status, ts, node in cur.fetchall():
            if pid in parcels:
                parcels[pid]["events"].append({"status": status, "time": int(ts), "node": node})
    return list(parcels.values())

def stats():
    with db() as cur:
        def q(sql):
            cur.execute(sql)
            return cur.fetchall()
        total, errors, avg, top = q("SELECT COUNT(*), COALESCE(SUM(status>=400),0), COALESCE(AVG(ms),0), COALESCE(MAX(ms),0) FROM request_log")[0]
        p95 = q(f"SELECT ms FROM request_log ORDER BY ms LIMIT 1 OFFSET {int(total * 0.95)}")[0][0] if total else 0
        group = lambda col: [[k, n, float(a)] for k, n, a in q(f"SELECT {col}, COUNT(*), AVG(ms) FROM request_log GROUP BY {col} ORDER BY {col}")]
        return {"parcels": q("SELECT COUNT(*) FROM parcels")[0][0], "total": total, "errors": int(errors),
                "avg": float(avg), "p95": float(p95), "max": float(top),
                "nodes": group("api_node") + group("node"), "ops": group("op"),
                "timeline": [[int(t), n] for t, n in q("SELECT UNIX_TIMESTAMP(created), COUNT(*) FROM request_log "
                             "WHERE created > NOW() - INTERVAL 5 MINUTE GROUP BY created ORDER BY created")],
                "runs": [json.loads(r[0]) for r in q("SELECT data FROM test_runs ORDER BY id DESC LIMIT 10")]}

def guard(fn):
    def wrapped(self):
        self.start = time.perf_counter()
        try:
            fn(self)
        except pymysql.MySQLError as e:
            self.send(503, {"error": f"Adatbázishiba: {e}"})
    return wrapped

class Handler(BaseHTTPRequestHandler):
    def send(self, code, data):
        if self.path.startswith("/parcels"):
            op = self.command + " " + re.sub(r"\d+", "{id}", self.path)
            try:
                with db() as cur:
                    cur.execute("INSERT INTO request_log(api_node, node, op, status, ms) VALUES (%s,%s,%s,%s,%s)",
                                (self.headers.get("X-Api-Node", "?"), NODE, op, code, (time.perf_counter() - self.start) * 1000))
            except pymysql.MySQLError:
                pass
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    @guard
    def do_GET(self):
        if self.path == "/health":
            try:
                with db() as cur:
                    cur.execute("SELECT 1")
                ok = True
            except pymysql.MySQLError:
                ok = False
            return self.send(200, {"host": NODE, "db": ok})
        if self.path == "/stats":
            return self.send(200, stats())
        if self.path == "/parcels":
            return self.send(200, list_parcels())
        self.send(404, {"error": "Ismeretlen végpont"})

    @guard
    def do_POST(self):
        if self.path == "/runs":
            run = json.dumps(json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 2000))))
            with db() as cur:
                cur.execute("INSERT INTO test_runs(data) VALUES (%s)", (run,))
            return self.send(201, {})
        m = re.fullmatch(r"/parcels/(\d+)/advance", self.path)
        if m:
            with db() as cur:
                changed = cur.execute("UPDATE parcels SET status=status+1 WHERE id=%s AND status<3", (m[1],))
                if changed:
                    add_event(cur, m[1])
            if not changed:
                return self.send(409, {"error": "Nincs ilyen csomag, vagy már kézbesítették"})
            return self.send(200, {"id": int(m[1])})
        if self.path != "/parcels":
            return self.send(404, {"error": "Ismeretlen végpont"})
        try:
            d = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            texts = [str(d.get(k) or "").strip() for k in FIELDS]
            texts[6] = texts[6] or "Normál"
            weight, cod = float(d["weight"]), int(float(d.get("cod") or 0))
            valid = (all(len(t) <= n for t, n in zip(texts, LIMITS)) and all(texts[i] for i in (0, 1, 4))
                     and 0 < weight <= 100 and 0 <= cod <= 10_000_000)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            valid = False
        if not valid:
            return self.send(400, {"error": "Feladó, címzett, célváros és 100 kg-nál nem nagyobb súly kell"})
        with db() as cur:
            cur.execute(f"INSERT INTO parcels({', '.join(FIELDS)}, weight, cod) VALUES ({','.join(['%s'] * 9)})",
                        (*texts, weight, cod))
            new_id = cur.lastrowid
            add_event(cur, new_id)
        self.send(201, {"id": new_id})

    @guard
    def do_DELETE(self):
        m = re.fullmatch(r"/parcels/(\d+)", self.path)
        if self.path == "/stats":
            with db() as cur:
                cur.execute("TRUNCATE request_log")
                cur.execute("TRUNCATE test_runs")
            return self.send(200, {})
        found = 0
        if m:
            with db() as cur:
                found = cur.execute("DELETE FROM parcels WHERE id=%s", (m[1],))
        if not found:
            return self.send(404, {"error": "Nincs ilyen csomag"})
        self.send(200, {"deleted": int(m[1])})

ThreadingHTTPServer.request_queue_size = 128
ThreadingHTTPServer(("0.0.0.0", 9000), Handler).serve_forever()
