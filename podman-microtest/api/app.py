import io, json, os, re, socket, time, urllib.request, urllib.error
import openpyxl
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

STORE = os.environ.get("STORE_URL", "http://store:9000")

def call_store(method, path, body=None):
    req = urllib.request.Request(STORE + path, data=body, method=method,
                                 headers={"X-Api-Node": socket.gethostname()})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"error": f"A store nem érhető el ({e.code})"}
    except (OSError, ValueError) as e:
        return 502, {"error": f"A store nem érhető el: {e}"}

COLUMNS = {"feladó": "sender", "címzett": "recipient", "telefon": "phone", "irányítószám": "zip",
           "város": "city", "cím": "address", "súly (kg)": "weight", "típus": "kind", "utánvét (ft)": "cod"}

def read_excel(raw):
    rows = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True).active.iter_rows(values_only=True)
    head = [COLUMNS.get(str(h or "").strip().lower()) for h in next(rows, [])]
    return [{k: "" if v is None else str(v) for k, v in zip(head, row) if k}
            for row in rows if any(v is not None for v in row)][:2000]

class Handler(BaseHTTPRequestHandler):
    def send(self, code, data):
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(self):
        if self.command == "GET" and self.path == "/api/health":
            start = time.perf_counter()
            code, data = call_store("GET", "/health")
            ms = round((time.perf_counter() - start) * 1000, 1)
            return self.send(200, {
                "api": {"host": socket.gethostname()},
                "store": {"ok": code == 200, "host": data.get("host"), "ms": ms},
                "db": {"ok": data.get("db") is True}})
        if self.command == "POST" and self.path == "/api/excel":
            try:
                rows = read_excel(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            except Exception:
                return self.send(400, {"error": "Nem olvasható .xlsx fájl"})
            return self.send(200, {"rows": rows})
        if re.fullmatch(r"/api/(parcels(/\d+(/advance)?)?|stats|runs)", self.path):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            return self.send(*call_store(self.command, self.path[4:], body))
        self.send(404, {"error": "Ismeretlen végpont"})

    do_GET = do_POST = do_DELETE = route

ThreadingHTTPServer.request_queue_size = 128
ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
