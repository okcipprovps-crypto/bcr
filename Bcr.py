from flask import Flask, Response, jsonify
import requests
from bs4 import BeautifulSoup
from urllib.parse import unquote
import hashlib
import time
import threading
import json
import os
import re

# ======================
# Cấu hình
# ======================
BASE = "https://aibcr.me"
LOGIN_URL = f"{BASE}/login"
LOBBY_URL = f"{BASE}/ae/lobby"
GETNEWRESULT_URL = f"{BASE}/baccarat/getnewresult"

EXTRA_SHOE_ENDPOINTS = [
    f"{BASE}/baccarat/gettable",
    f"{BASE}/baccarat/table",
    f"{BASE}/baccarat/detail",
    f"{BASE}/baccarat/shoe",
    f"{BASE}/ae/tables",
]

USERNAME = os.environ.get("BCR_USERNAME", "tuanhkdepzai")
PASSWORD = os.environ.get("BCR_PASSWORD", "3245257860")
RAW_COOKIE = os.environ.get("BCR_COOKIE", "").strip()
HISTORY_FILE = os.environ.get("BCR_HISTORY_FILE", "bcr_history.json")
POLL_INTERVAL = float(os.environ.get("BCR_POLL_INTERVAL", "2"))
EXTRA_SHOE_TTL = float(os.environ.get("BCR_EXTRA_SHOE_TTL", "15"))

# ======================
# Biến toàn cục
# ======================
session = requests.Session()
session.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
})

session_lock = threading.Lock()
state_lock = threading.Lock()

last_results = {}          # {table_key: signature}
filtered_data = {}         # {table_key: record}
raw_sample = []            # mẫu JSON thô gần nhất
extra_shoe_cache = {}      # {table_key: {"shoe_id": str, "url": str, "ts": float}}
working_extra_url = None
last_sync_at = None
last_login_ok = False
last_error = None
login_backoff_until = 0.0
auto_running = True

SHOE_KEY_HINTS = (
    "shoe", "session", "issue", "period", "boot", "game_id", "gameid",
    "round_id", "roundid", "match", "code", "serial"
)

SHOE_PRIORITY_KEYS = (
    "shoeId", "shoe_id", "shoeCode", "shoe_code", "shoeNo", "shoe_no",
    "shoe", "bootId", "boot_id", "sessionId", "session_id",
    "gameId", "game_id", "roundId", "round_id", "period", "issue",
    "matchId", "match_id", "tableShoe", "table_shoe", "currentShoe",
)

# ======================
# Hàm phụ
# ======================
def apply_manual_cookie(cookie_str: str):
    if not cookie_str:
        return
    with session_lock:
        for part in cookie_str.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                session.cookies.set(k.strip(), v.strip(), domain="aibcr.me", path="/")


def get_csrf_token(html: str):
    soup = BeautifulSoup(html, "html.parser")
    t = soup.find("input", {"name": "_token"})
    if t and t.get("value"):
        return t["value"].strip()
    meta = soup.find("meta", {"name": "csrf-token"})
    if meta and meta.get("content"):
        return meta["content"].strip()
    return None


def collect_key_paths(obj, prefix="", out=None):
    if out is None:
        out = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else str(k)
            if isinstance(v, (dict, list)):
                collect_key_paths(v, path, out)
            else:
                out[path] = "" if v is None else str(v)[:100]
    elif isinstance(obj, list):
        for idx, v in enumerate(obj[:5]):
            collect_key_paths(v, f"{prefix}[{idx}]", out)
    return out


def deep_find_keys(obj, candidate_keys):
    if not isinstance(obj, dict):
        return ""
    for k in candidate_keys:
        if k in obj and obj[k] not in (None, "", []):
            val = str(obj[k]).strip()
            if val.lower() not in ("null", "none", "undefined"):
                return val
    for nested_key in ("meta", "info", "table", "shoe", "session", "current", "detail"):
        nested = obj.get(nested_key)
        if isinstance(nested, dict):
            found = deep_find_keys(nested, candidate_keys)
            if found:
                return found
    return ""


def _is_valid_shoe_value(val: str) -> bool:
    v = val.strip()
    if not v or v.lower() in ("null", "none", "undefined", "false", "true"):
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{2,50}", v))


def deep_find_shoe_id(obj, depth=0) -> str:
    if depth > 5 or obj is None:
        return ""

    if isinstance(obj, dict):
        for k in SHOE_PRIORITY_KEYS:
            if k in obj and obj[k] not in (None, "", []):
                val = str(obj[k]).strip()
                if _is_valid_shoe_value(val):
                    return val

        for k, v in obj.items():
            kl = str(k).lower()
            if any(h in kl for h in SHOE_KEY_HINTS) and not any(
                x in kl for x in ("result", "road", "name", "url", "status", "msg", "message")
            ):
                if isinstance(v, (str, int, float)):
                    val = str(v).strip()
                    if _is_valid_shoe_value(val):
                        return val

        for v in obj.values():
            found = deep_find_shoe_id(v, depth + 1)
            if found:
                return found

    elif isinstance(obj, list):
        for item in obj[:10]:
            found = deep_find_shoe_id(item, depth + 1)
            if found:
                return found

    return ""


def build_table_key(table_id: str, table_name: str) -> str:
    tid = (table_id or "").strip()
    tname = (table_name or "").strip()
    if tid and tname and tid != tname:
        return f"{tid}|{tname}"
    return tid or tname


def build_fallback_shoe_id(table_key: str, road: str) -> str:
    base_str = f"{table_key}|{road}"
    digest = hashlib.sha1(base_str.encode("utf-8")).hexdigest()[:8].upper()
    clean_tb = re.sub(r"[^A-Za-z0-9]", "", table_key) or "X"
    return f"AE-T{clean_tb[:12]}-{digest}"


def extract_table_name(t: dict) -> str:
    return deep_find_keys(t, [
        "table_name", "tableName", "name", "table_code", "tableCode",
        "desk", "room", "tableId", "table_id"
    ])


def extract_table_id(t: dict) -> str:
    return deep_find_keys(t, ["table_id", "tableId", "id", "desk_id", "deskId"])


def extract_result(t: dict) -> str:
    val = deep_find_keys(t, [
        "result", "road", "roads", "beadRoad", "bead_road", "history", "results"
    ])
    if isinstance(val, list):
        return "".join(str(x) for x in val)
    return val


def extract_round(t: dict) -> str:
    return deep_find_keys(t, [
        "round", "roundNum", "round_num", "hand", "handNum", "gameNum", "seq"
    ])


def extract_good_road(t: dict) -> str:
    val = deep_find_keys(t, [
        "goodRoad", "good_road", "trend", "suggest", "prediction"
    ])
    if isinstance(val, (list, dict)):
        return json.dumps(val, ensure_ascii=False)
    return val


def normalize_tables(payload):
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "tables", "list", "rows", "result"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
            if isinstance(val, dict):
                items = []
                for k, v in val.items():
                    if isinstance(v, dict):
                        v.setdefault("table_name", k)
                        items.append(v)
                if items:
                    return items
    return []


def save_history_snapshot():
    try:
        with state_lock:
            snapshot = {
                "updated_at": last_sync_at,
                "tables": list(filtered_data.values()),
            }
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def fetch_extra_shoe_id(table_key: str, table_name: str, table_id: str, headers: dict) -> str:
    global working_extra_url
    now = time.time()

    with state_lock:
        cached = extra_shoe_cache.get(table_key)
        if cached and (now - cached["ts"]) < EXTRA_SHOE_TTL:
            return cached["shoe_id"]
        preferred_url = working_extra_url

    urls = [preferred_url] if preferred_url else EXTRA_SHOE_ENDPOINTS
    params_candidates = [
        {"gameCode": "ae", "table_name": table_name, "tableId": table_id},
        {"table_id": table_id or table_name},
        {"table": table_name},
    ]

    for url in [u for u in urls if u]:
        for params in params_candidates:
            try:
                with session_lock:
                    r = session.get(url, params=params, headers=headers, timeout=6)
                if r.status_code == 404:
                    break
                if not r.ok:
                    continue
                payload = r.json()
                shoe = ""
                if isinstance(payload, dict):
                    rows = normalize_tables(payload)
                    for row in rows:
                        row_key = build_table_key(extract_table_id(row), extract_table_name(row))
                        if row_key == table_key or extract_table_name(row) == table_name:
                            shoe = deep_find_shoe_id(row)
                            if shoe:
                                break
                if not shoe:
                    shoe = deep_find_shoe_id(payload)
                if shoe:
                    with state_lock:
                        working_extra_url = url
                        extra_shoe_cache[table_key] = {"shoe_id": shoe, "url": url, "ts": now}
                    return shoe
            except Exception:
                continue

    with state_lock:
        extra_shoe_cache[table_key] = {"shoe_id": "", "url": "", "ts": now}
    return ""


def login(force: bool = False) -> bool:
    global last_error, last_login_ok, login_backoff_until
    now = time.time()
    if not force and now < login_backoff_until:
        return False

    apply_manual_cookie(RAW_COOKIE)
    try:
        with session_lock:
            r = session.get(LOGIN_URL, timeout=15)
            token = get_csrf_token(r.text)
            payload = {
                "username": USERNAME,
                "password": PASSWORD,
                "action": "Login",
            }
            if token:
                payload["_token"] = token

            headers = {
                "Referer": LOGIN_URL,
                "Origin": BASE,
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
            }
            resp = session.post(
                LOGIN_URL, data=payload, headers=headers, timeout=15, allow_redirects=True
            )
            ok = not resp.url.rstrip("/").endswith("/login")
            status_code = resp.status_code
            final_url = resp.url

        with state_lock:
            last_login_ok = ok
            if not ok:
                login_backoff_until = time.time() + 30
                last_error = "Vẫn ở /login (hãy cấu hình BCR_COOKIE trên Render nếu IP bị chặn)."
            else:
                login_backoff_until = 0.0
                last_error = None

        print(f"Đăng nhập trạng thái: {status_code} | URL: {final_url} | OK={ok}")
        return ok
    except Exception as e:
        with state_lock:
            last_login_ok = False
            login_backoff_until = time.time() + 30
            last_error = f"Lỗi đăng nhập: {e}"
        print(last_error)
        return False


def go_to_lobby():
    try:
        with session_lock:
            r = session.get(LOBBY_URL, timeout=15)
            token = get_csrf_token(r.text)
            if token:
                session.headers["X-CSRF-TOKEN"] = token
    except Exception as e:
        print("Lỗi truy cập lobby:", e)


def call_getnewresult():
    global raw_sample, last_sync_at, last_error

    with session_lock:
        xsrf_token = unquote(session.cookies.get("XSRF-TOKEN", ""))
        headers = {
            "Referer": LOBBY_URL,
            "Origin": BASE,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        }
        if xsrf_token:
            headers["X-XSRF-TOKEN"] = xsrf_token
        try:
            resp = session.post(
                GETNEWRESULT_URL, headers=headers, data={"gameCode": "ae"}, timeout=15
            )
            req_err = None
        except Exception as e:
            resp = None
            req_err = e

    if req_err is not None:
        with state_lock:
            last_error = f"Lỗi call_getnewresult: {req_err}"
        print(last_error)
        return

    if resp.status_code in (401, 419, 403):
        with state_lock:
            last_error = f"Session hết hạn/bị từ chối ({resp.status_code})"
        if login():
            go_to_lobby()
        return

    if not resp.ok:
        with state_lock:
            last_error = f"getnewresult HTTP {resp.status_code}"
        return

    try:
        json_data = resp.json()
    except Exception as e:
        with state_lock:
            last_error = f"Lỗi parse JSON: {e}"
        return

    tables = normalize_tables(json_data)
    now_str = time.strftime("%H:%M:%S")

    with state_lock:
        raw_sample = tables[:5]
        last_sync_at = now_str
        last_error = None

    updated_items = []
    for t in tables:
        tb_name = extract_table_name(t)
        if not tb_name:
            continue

        table_id = extract_table_id(t)
        table_key = build_table_key(table_id, tb_name)

        shoe_id = deep_find_shoe_id(t)
        shoe_source = "api" if shoe_id else ""

        curr_result = extract_result(t)
        round_no = extract_round(t)
        good_road = extract_good_road(t)

        with state_lock:
            prev_item = filtered_data.get(table_key, {})
            prev_sig = last_results.get(table_key)

        if not shoe_id:
            shoe_id = fetch_extra_shoe_id(table_key, tb_name, table_id, headers)
            if shoe_id:
                shoe_source = "extra"

        final_result = curr_result or prev_item.get("Chuỗi cầu", "")

        if shoe_id:
            final_shoe_id = shoe_id
            is_real_shoe = True
        elif (
            prev_item.get("Mã phiên thật") is True
            and prev_item.get("Chuỗi cầu") == final_result
            and prev_item.get("Mã phiên")
        ):
            final_shoe_id = prev_item["Mã phiên"]
            shoe_source = "api_cache"
            is_real_shoe = True
        else:
            final_shoe_id = build_fallback_shoe_id(table_key, final_result)
            shoe_source = "fallback_hash"
            is_real_shoe = False

        sig = f"{final_shoe_id}|{round_no}|{final_result}"

        if sig != prev_sig and (final_shoe_id or final_result):
            record = {
                "Key": table_key,
                "Bàn": tb_name,
                "TableID": table_id,
                "Mã phiên": final_shoe_id,
                "Mã phiên thật": is_real_shoe,
                "Nguồn mã phiên": shoe_source,
                "Chuỗi cầu": final_result,
                "Ván": round_no or prev_item.get("Ván", ""),
                "Cầu đẹp": good_road or prev_item.get("Cầu đẹp", ""),
                "Thời gian": now_str,
            }
            with state_lock:
                last_results[table_key] = sig
                filtered_data[table_key] = record
            updated_items.append(record)

    if updated_items:
        save_history_snapshot()
        for f in updated_items:
            print("-----------------------------------------")
            print(f"Bàn       : {f['Bàn']} ({f['TableID']})")
            print(f"Mã phiên  : {f['Mã phiên']} [{f['Nguồn mã phiên']}]")
            print(f"Chuỗi cầu : {f['Chuỗi cầu']}")
            print(f"Thời gian : {f['Thời gian']}")


def auto_loop():
    if login(force=True):
        go_to_lobby()
    while auto_running:
        call_getnewresult()
        time.sleep(POLL_INTERVAL)


threading.Thread(target=auto_loop, daemon=True).start()

# ======================
# Ứng dụng Flask
# ======================
app = Flask(__name__)


@app.route("/")
def home():
    return "Bot Baccarat API is running smoothly!"


@app.route("/status")
def status():
    with state_lock:
        real_count = sum(1 for v in filtered_data.values() if v.get("Mã phiên thật"))
        return jsonify({
            "tables_count": len(filtered_data),
            "real_shoe_tables": real_count,
            "last_sync_at": last_sync_at,
            "last_login_ok": last_login_ok,
            "last_error": last_error,
            "working_extra_url": working_extra_url,
            "has_xsrf_cookie": bool(session.cookies.get("XSRF-TOKEN")),
        })


@app.route("/keys")
def keys():
    with state_lock:
        sample = raw_sample[0] if raw_sample else {}
    return jsonify(collect_key_paths(sample))


@app.route("/raw")
def raw():
    with state_lock:
        payload = raw_sample
    return Response(
        json.dumps(payload, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
    )


@app.route("/data")
def get_data():
    with state_lock:
        sorted_data = sorted(filtered_data.values(), key=lambda x: str(x["Key"]))
    return Response(
        json.dumps(sorted_data, ensure_ascii=False, indent=4),
        mimetype="application/json; charset=utf-8",
    )


@app.route("/table/<name>")
def get_table(name):
    with state_lock:
        item = filtered_data.get(name)
        if not item:
            item = next(
                (v for v in filtered_data.values() if v.get("Bàn") == name or v.get("TableID") == name),
                None,
            )
    if not item:
        return jsonify({"error": "Table not found"}), 404
    return Response(
        json.dumps(item, ensure_ascii=False, indent=4),
        mimetype="application/json; charset=utf-8",
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
