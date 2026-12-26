#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
LC79 Auto Bet - Render Web Service
- Flask dashboard + persistent background worker
- SQLite state on Render persistent disk
- Game credentials encrypted with FERNET_KEY
- Key verification through CHECKKEY_URL
"""
import os, time, json, base64, hashlib, threading, logging, secrets, sqlite3
from datetime import datetime, timezone
from urllib.parse import urlencode
from functools import wraps

import requests
import websocket
from flask import Flask, request, session, redirect, url_for, render_template_string, jsonify
from cryptography.fernet import Fernet, InvalidToken

# ---------------- CONFIG ----------------
LOGIN_URL = "https://apifo88daigia.tele68.com/api"
LOBBY_URL = "https://wlb.tele68.com/v1/lobby/auth/login"
ACCOUNT_URL = "https://athirdparty.tele68.com/v1/via/account"
SESSIONS_URL = "https://wtx.tele68.com/v1/tx/sessions"
WS_URL = "wss://wtx.tele68.com/tx/?EIO=4&transport=websocket"
ORIGIN = "https://lc79c.vin"

POLL_SEC = 2
BET_DELAY_SEC = 15
SETTLE_WAIT_SEC = 3
MIN_BET = 1_000
MAX_BET = 10_000
STAKE_PCT = 0.02
LOSS_STREAK_REST = 3
REST_SESSIONS = 3
MAX_BETS_PER_RUN = 150

APP_SECRET = os.environ.get("APP_SECRET", "118dc141cdd0460dc5691a66dc123c0bed8f6efcb61e14417cf05576b05e06c5")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "qanhno1bakhivcl")
FERNET_KEY = os.environ.get("FERNET_KEY", "Hm9z6f-Yz4d6gIASjknXWR1rREyacy2pwKjHlYZDt8M=")
CHECKKEY_URL = os.environ.get("CHECKKEY_URL", "https://ptavqamod.x10.mx/checkkey.php")
DEVICE_ID = os.environ.get("DEVICE_ID", "1")
DB_PATH = os.environ.get("DB_PATH", "/var/data/lc79.sqlite3")
PORT = int(os.environ.get("PORT", "10000"))

if not APP_SECRET or len(APP_SECRET) < 32:
    raise RuntimeError("Thiếu APP_SECRET (ít nhất 32 ký tự).")
if not ADMIN_PASSWORD or len(ADMIN_PASSWORD) < 12:
    raise RuntimeError("Thiếu ADMIN_PASSWORD (ít nhất 12 ký tự).")
if not FERNET_KEY:
    raise RuntimeError("Thiếu FERNET_KEY.")
if not CHECKKEY_URL.startswith("https://"):
    raise RuntimeError("CHECKKEY_URL phải là HTTPS.")
if not DEVICE_ID:
    raise RuntimeError("Thiếu DEVICE_ID.")

fernet = Fernet(FERNET_KEY.encode())
app = Flask(__name__)
app.secret_key = APP_SECRET
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 12,
)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("lc79")

db_lock = threading.RLock()
worker_lock = threading.Lock()
worker_started = False
stop_event = threading.Event()
client_cache = {"username": None, "client": None, "logged_at": 0.0}

# ---------------- STORAGE ----------------
def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=20, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=20000")
    return conn

def init_db():
    with db_lock:
        c = db()
        c.execute("""CREATE TABLE IF NOT EXISTS app_state (
            id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL, updated REAL NOT NULL
        )""")
        c.execute("""CREATE TABLE IF NOT EXISTS secrets_store (
            id INTEGER PRIMARY KEY CHECK(id=1), game_user TEXT NOT NULL,
            game_pass_enc TEXT NOT NULL, license_hash TEXT NOT NULL, license_key_enc TEXT NOT NULL,
            license_checked REAL NOT NULL, license_expires TEXT
        )""")
        c.commit()
        c.close()

def load_state():
    with db_lock:
        c = db()
        row = c.execute("SELECT data FROM app_state WHERE id=1").fetchone()
        c.close()
    if not row:
        return default_state()
    try:
        x = json.loads(row["data"])
        return x if isinstance(x, dict) else default_state()
    except Exception:
        return default_state()

def save_state(state):
    with db_lock:
        c = db()
        c.execute("INSERT INTO app_state(id,data,updated) VALUES(1,?,?) "
                  "ON CONFLICT(id) DO UPDATE SET data=excluded.data,updated=excluded.updated",
                  (json.dumps(state, ensure_ascii=False), time.time()))
        c.commit()
        c.close()

def default_state():
    return {
        "running": False, "status": "Chưa chạy", "initial": 0, "balance": 0,
        "target": 0, "stop_loss": 0, "last_id": 0, "new_seen": None,
        "pending": None, "rest": 0, "loss_streak": 0, "bets": 0,
        "wins": 0, "losses": 0, "logs": [], "updated": time.time()
    }

def add_log(st, kind, message, sid=None):
    item = {"time": datetime.now().strftime("%H:%M:%S"), "type": kind, "message": str(message)[:300]}
    if sid is not None:
        item["session"] = int(sid)
    st.setdefault("logs", []).append(item)
    st["logs"] = st["logs"][-100:]

def get_secret_row():
    with db_lock:
        c = db()
        row = c.execute("SELECT * FROM secrets_store WHERE id=1").fetchone()
        c.close()
    return dict(row) if row else None

def store_game_credentials(username, password, key):
    encrypted = fernet.encrypt(password.encode()).decode()
    with db_lock:
        c = db()
        c.execute("""INSERT INTO secrets_store(id,game_user,game_pass_enc,license_hash,license_key_enc,license_checked,license_expires)
            VALUES(1,?,?,?,?,?,NULL)
            ON CONFLICT(id) DO UPDATE SET game_user=excluded.game_user,
            game_pass_enc=excluded.game_pass_enc,license_hash=excluded.license_hash,
            license_key_enc=excluded.license_key_enc, license_checked=excluded.license_checked""",
            (username, encrypted, hashlib.sha256(key.encode()).hexdigest(),
             fernet.encrypt(key.encode()).decode(), time.time()))
        c.commit()
        c.close()

def decrypt_game_password(row):
    try:
        return fernet.decrypt(row["game_pass_enc"].encode()).decode()
    except (InvalidToken, Exception):
        raise RuntimeError("Không giải mã được mật khẩu game. Kiểm tra FERNET_KEY có bị thay đổi không.")

# ---------------- KEY CHECK ----------------
def verify_key(key):
    if not key or len(key) > 256:
        return False, "Key không hợp lệ", None
    try:
        r = requests.get(CHECKKEY_URL, params={"key": key, "device_id": DEVICE_ID},
                         headers={"Accept": "application/json", "User-Agent": "LC79-Render/1.0"},
                         timeout=(5, 10), allow_redirects=False)
        if r.status_code != 200:
            return False, f"API key trả HTTP {r.status_code}", None
        data = r.json()
        if data.get("valid") is not True:
            return False, str(data.get("message") or data.get("msg") or "Key không hợp lệ/hết hạn"), None
        expiry = data.get("expires_at") or (data.get("data") or {}).get("expires_at")
        return True, "OK", expiry
    except Exception as e:
        return False, f"Không kết nối được API xác thực: {type(e).__name__}", None

def license_still_valid(force=False):
    row = get_secret_row()
    if not row:
        return False, "Chưa kích hoạt key"
    if not force and time.time() - float(row["license_checked"]) < 600:
        exp = row.get("license_expires")
        if exp:
            try:
                if datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp() <= time.time():
                    return False, "Key đã hết hạn"
            except Exception:
                pass
        return True, "OK"
    try:
        key = fernet.decrypt(row["license_key_enc"].encode()).decode()
    except Exception:
        return False, "Không giải mã được key; kiểm tra FERNET_KEY."
    ok, message, expiry = verify_key(key)
    if not ok:
        return False, message
    with db_lock:
        c = db()
        c.execute("UPDATE secrets_store SET license_checked=?,license_expires=? WHERE id=1",
                  (time.time(), expiry))
        c.commit()
        c.close()
    return True, "OK"

# ---------------- GAME CLIENT ----------------
HEADERS_HTTP = {
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "application/json, text/plain, */*",
}
HEADERS_WS = {
    "Origin": ORIGIN, "User-Agent": "Mozilla/5.0",
    "Accept": "*/*", "Cache-Control": "no-cache",
}

def decode_token_payload(token):
    parts = token.replace("Bearer ", "").strip().split(".")
    raw = parts[1] if len(parts) == 3 else parts[0]
    raw += "=" * (-len(raw) % 4)
    return json.loads(base64.urlsafe_b64decode(raw))

class GameClient:
    def __init__(self, username, password):
        self.username, self.password = username, password
        self.jwt = self.access = self.nickname = ""

    def login(self):
        params = {"c": "3", "un": self.username,
                  "pw": hashlib.md5(self.password.encode()).hexdigest(),
                  "cp": "R", "cl": "R", "pf": "web", "at": ""}
        r = requests.get(LOGIN_URL, params=params, headers=HEADERS_HTTP, timeout=20).json()
        if not r.get("success") or not r.get("sessionKey") or not r.get("accessToken"):
            raise RuntimeError("Đăng nhập game thất bại. Kiểm tra tài khoản/mật khẩu.")
        self.nickname = decode_token_payload(r["sessionKey"]).get("nickname", self.username)
        self.access = r["accessToken"]
        lobby = requests.post(LOBBY_URL + "?cp=R&cl=R&pf=web&at=", headers=HEADERS_HTTP,
                              json={"nickName": self.nickname, "accessToken": self.access}, timeout=20).json()
        if not lobby.get("token"):
            raise RuntimeError("Không lấy được token lobby.")
        self.jwt = lobby["token"]

    def balance(self):
        url = ACCOUNT_URL + "?" + urlencode({"cp": "R", "cl": "R", "pf": "web", "at": self.access})
        try:
            r = requests.get(url, headers={**HEADERS_HTTP, "Authorization": "Bearer " + self.jwt},
                             json={}, timeout=8).json()
            return int(r["balance"]) if "balance" in r else None
        except Exception:
            return None

    def sessions(self):
        try:
            data = requests.get(SESSIONS_URL, headers=HEADERS_HTTP, timeout=8).json()
            items = data.get("list", [])
            return [x for x in items if isinstance(x, dict) and str(x.get("resultTruyenThong")) in ("TAI", "XIU")]
        except Exception:
            return []

    def place_bet(self, side, amount):
        ws = None
        try:
            ws = websocket.create_connection(WS_URL, header=HEADERS_WS, timeout=8,
                                             sslopt={"cert_reqs": 2, "check_hostname": True})
            ws.recv()
            ws.send("40/tx," + json.dumps({"token": self.jwt}, separators=(",", ":")))
            auth_ok = False
            deadline = time.time() + 4
            ws.settimeout(1)
            while time.time() < deadline:
                try:
                    msg = ws.recv()
                    if isinstance(msg, str) and msg.startswith("40/tx"):
                        auth_ok = True
                        break
                    if isinstance(msg, str) and msg[:2] in ("44", "41"):
                        return False, "WebSocket từ chối xác thực"
                except websocket.WebSocketTimeoutException:
                    pass
            if not auth_ok:
                return False, "Không nhận được xác nhận WebSocket"
            ws.send("42/tx," + json.dumps(["bet", {"type": side, "amount": amount}], separators=(",", ":")))
            frames, deadline = [], time.time() + 1.5
            ws.settimeout(.5)
            while time.time() < deadline:
                try:
                    frames.append(ws.recv())
                except websocket.WebSocketTimeoutException:
                    continue
                except websocket.WebSocketConnectionClosedException:
                    break
            for frame in frames:
                if isinstance(frame, str) and frame[:2] in ("44", "41"):
                    return False, "Máy chủ từ chối lệnh cược"
            return True, "Đã gửi lệnh (chưa phải xác nhận thanh toán)"
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:180]}"
        finally:
            if ws:
                try: ws.close()
                except Exception: pass

# ---------------- A1 ALGORITHM ----------------
def predict_a1(results):
    # Bias + Markov bậc 1/2 và nhận diện pattern đều chỉ dùng tối đa 5 kết quả gần nhất.
    if len(results) < 5:
        return None, "Chưa đủ 5 phiên", {}
    h = [1 if x == "TAI" else 0 for x in results[-5:]]
    n = len(h)
    p_bias = sum(h) / n if n else .5
    trans = {0: {0: 0, 1: 0}, 1: {0: 0, 1: 0}}
    for i in range(n - 1):
        trans[h[i]][h[i+1]] += 1
    row = trans[h[-1]]
    total = sum(row.values())
    p_m1 = row[1] / total if total else .5
    pairs = {}
    for i in range(n - 2):
        k = (h[i], h[i+1])
        pairs.setdefault(k, [0, 0])[h[i+2]] += 1
    p_m2 = .5
    if (h[-2], h[-1]) in pairs:
        a, b = pairs[(h[-2], h[-1])]
        if a + b:
            p_m2 = b / (a + b)

    recent = h[-5:]
    pattern, pp = "NONE", None
    run = 1
    for i in range(len(recent)-2, -1, -1):
        if recent[i] == recent[-1]: run += 1
        else: break
    if run >= 3:
        pattern, pp = "BET_TAIL", recent[-1]
    elif len(set(recent)) == 1:
        pattern, pp = "BET", recent[-1]
    elif all(recent[i] != recent[i+1] for i in range(len(recent)-1)):
        pattern, pp = "1-1", 1 - recent[-1]
    elif recent[-3:] in ([1,0,0], [0,1,1]):
        pattern, pp = "1-2", (1 if recent[-3:] == [1,0,0] else 0)
    elif recent[-4:] in ([1,1,0,0], [0,0,1,1]):
        pattern, pp = "2-2", (1 if recent[-4:] == [1,1,0,0] else 0)
    elif recent[-4:] in ([1,1,1,0], [0,0,0,1]):
        pattern, pp = "3-1", (1 if recent[-4:] == [1,1,1,0] else 0)

    p_pattern = float(pp) if pp is not None else .5
    score = .45*p_pattern + .25*p_m1 + .15*p_m2 + .15*p_bias
    side = None if abs(score-.5) < .03 else ("TAI" if score > .5 else "XIU")
    return side, pattern, {
        "p_bias": round(p_bias, 3), "p_markov1": round(p_m1, 3),
        "p_markov2": round(p_m2, 3), "p_pattern": round(p_pattern, 3),
        "score_tai": round(score, 3), "score_xiu": round(1-score, 3),
        "analyzed": n, "pattern": pattern
    }

def calc_stake(balance):
    amount = int(balance * STAKE_PCT) // 1000 * 1000
    amount = max(MIN_BET, min(MAX_BET, amount))
    return amount if amount <= balance else 0

# ---------------- BOT WORKER ----------------
def ordered_results(sessions):
    return [x["resultTruyenThong"] for x in sorted(sessions, key=lambda x: int(x.get("id", 0)))
            if x.get("resultTruyenThong") in ("TAI", "XIU")]

def worker_loop():
    log.info("Background worker started")
    while not stop_event.is_set():
        try:
            state = load_state()
            if state.get("running"):
                row = get_secret_row()
                if not row:
                    state["running"] = False
                    state["status"] = "Thiếu thông tin đăng nhập"
                    add_log(state, "error", state["status"])
                else:
                    ok, why = license_still_valid()
                    if not ok:
                        state["running"] = False
                        state["status"] = why
                        add_log(state, "error", why)
                    else:
                        username = row["game_user"]
                        if (client_cache["client"] is None or client_cache["username"] != username
                                or time.time() - client_cache["logged_at"] > 1200):
                            password = decrypt_game_password(row)
                            client = GameClient(username, password)
                            client.login()
                            client_cache.update({"username": username, "client": client, "logged_at": time.time()})
                        run_one_cycle(state, client_cache["client"])
                state["updated"] = time.time()
                save_state(state)
        except Exception as e:
            log.exception("Worker exception")
            state = load_state()
            state["status"] = "Lỗi worker: " + str(e)[:180]
            add_log(state, "error", state["status"])
            # Không tự gửi lệnh mới sau lỗi đăng nhập/kết nối.
            state["running"] = False
            client_cache.update({"username": None, "client": None, "logged_at": 0.0})
            save_state(state)
        stop_event.wait(POLL_SEC)
    log.info("Background worker stopped")

def run_one_cycle(st, client):
    sessions = client.sessions()
    if not sessions:
        st["status"] = "Không lấy được lịch sử phiên"
        return
    top = max(int(x.get("id", 0)) for x in sessions)
    bal = client.balance()
    if bal is not None:
        st["balance"] = bal
    if not st.get("last_id"):
        st["last_id"] = top
        st["status"] = "Đã đồng bộ lịch sử · chờ phiên mới"
        return

    # Xử lý kết quả của lệnh đã gửi
    if st.get("pending"):
        bet = st["pending"]
        candidates = [x for x in sessions if int(x.get("id", 0)) > int(bet["after_id"])]
        target = min(candidates, key=lambda x: int(x.get("id", 0))) if candidates else None
        result = target.get("resultTruyenThong") if target else None
        if result in ("TAI", "XIU"):
            time.sleep(SETTLE_WAIT_SEC)
            bal_after = client.balance()
            if bal_after is None:
                st["status"] = "Đã có kết quả nhưng chưa đọc được số dư"
                return
            delta = bal_after - int(bet["balance_before"])
            won = result == bet["side"]
            st["balance"] = bal_after
            st["pending"] = None
            if won and delta > 0:
                st["wins"] += 1
                st["loss_streak"] = 0
                add_log(st, "win", f"THẮNG {bet['side']} · +{delta:,}đ", target["id"])
            elif not won and delta < 0:
                st["losses"] += 1
                st["loss_streak"] += 1
                add_log(st, "loss", f"THUA {bet['side']} · {delta:,}đ", target["id"])
                if st["loss_streak"] >= LOSS_STREAK_REST:
                    st["rest"] = REST_SESSIONS
                    st["loss_streak"] = 0
                    add_log(st, "pause", f"Thua liên tiếp · nghỉ {REST_SESSIONS} phiên")
            else:
                add_log(st, "warn", "Kết quả và biến động số dư chưa khớp; không cộng thống kê.")
        else:
            st["status"] = "Đang chờ kết quả lệnh trước"
            return

    # Mỗi phiên mới chỉ xử lý một lần
    if top <= int(st["last_id"]):
        st["status"] = "Đang theo dõi phiên mới"
        return
    st["last_id"] = top
    st["new_seen"] = {"id": top, "at": time.time()}
    if st["rest"] > 0:
        st["rest"] -= 1
        st["status"] = f"Đang nghỉ sau chuỗi thua · còn {st['rest']} phiên"
        add_log(st, "pause", st["status"], top)
        return

    bal = client.balance()
    if bal is None:
        st["status"] = "Không đọc được số dư · bỏ lượt"
        return
    st["balance"] = bal
    if bal >= int(st["target"]):
        st["running"] = False
        st["status"] = "ĐÃ ĐẠT SỐ DƯ MỤC TIÊU"
        add_log(st, "target", st["status"])
        return
    if int(st["stop_loss"]) > 0 and bal <= int(st["initial"]) - int(st["stop_loss"]):
        st["running"] = False
        st["status"] = "ĐÃ CHẠM MỨC DỪNG LỖ"
        add_log(st, "stop", st["status"])
        return
    if st["bets"] >= MAX_BETS_PER_RUN or bal < MIN_BET:
        st["running"] = False
        st["status"] = "Đã chạm giới hạn lệnh hoặc số dư thấp"
        return

    side, pattern, info = predict_a1(ordered_results(sessions))
    if side is None:
        st["status"] = "Không có tín hiệu · bỏ qua phiên"
        return

    # Chờ đủ 15 giây nhưng vẫn kiểm tra phiên có thay đổi không
    start = time.time()
    while time.time() - start < BET_DELAY_SEC:
        if stop_event.wait(min(1, BET_DELAY_SEC - (time.time()-start))):
            return
        fresh = client.sessions()
        if fresh and max(int(x.get("id", 0)) for x in fresh) > top:
            st["status"] = "Phiên đổi trong lúc chờ · bỏ lượt"
            return

    # Đọc số dư lại ngay trước khi gửi cược
    bal = client.balance()
    if bal is None:
        st["status"] = "Không đọc được số dư trước cược"
        return
    if bal >= int(st["target"]) or (int(st["stop_loss"]) > 0 and bal <= int(st["initial"])-int(st["stop_loss"])):
        st["running"] = False
        st["status"] = "Đạt ngưỡng dừng"
        return
    stake = calc_stake(bal)
    if not stake:
        st["running"] = False
        st["status"] = "Không đủ số dư cược tối thiểu"
        return
    ok, message = client.place_bet(side, stake)
    if not ok:
        st["status"] = "Gửi cược lỗi: " + message
        add_log(st, "error", st["status"], top)
        return
    st["bets"] += 1
    st["pending"] = {"side": side, "amount": stake, "after_id": top, "balance_before": bal}
    st["status"] = f"Đã gửi {side} · {stake:,}đ · chờ kết quả"
    add_log(st, "bet", f"ĐẶT {side} · {stake:,}đ · {pattern}", top)

def start_worker():
    global worker_started
    with worker_lock:
        if worker_started:
            return
        t = threading.Thread(target=worker_loop, name="lc79-worker", daemon=True)
        t.start()
        worker_started = True

# ---------------- WEB UI ----------------
PAGE = r"""
<!doctype html><html lang="vi"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>LC79 Render Auto Bet</title>
<style>
:root{color-scheme:dark;--bg:#080d1a;--card:#121b30;--line:#283653;--muted:#9aa9c5;--blue:#6d8cff;--cyan:#48d9e8;--green:#37d69b;--red:#ff6685}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 10% 0,#1a3158,transparent 40%),var(--bg);font:15px system-ui;color:#edf3ff}
.wrap{max-width:980px;margin:auto;padding:24px 14px 60px}.card{background:linear-gradient(145deg,#151f35,#101729);border:1px solid var(--line);border-radius:20px;padding:20px;margin:0 0 15px;box-shadow:0 15px 45px #0004}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px}.brand{font-weight:900;letter-spacing:1px}.muted,.hint{color:var(--muted);font-size:12px;line-height:1.6}
h1{font-size:22px;margin:0 0 6px}h3{font-size:16px;margin:0 0 15px}
.grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px}.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px}.stat{padding:14px}.stat small{color:var(--muted)}.stat b{display:block;font-size:21px;margin-top:7px}
input{width:100%;padding:13px;border-radius:11px;border:1px solid #344462;background:#091222;color:white;margin:7px 0 13px;outline:none}
button{border:0;border-radius:11px;padding:13px 16px;font-weight:800;color:white;background:linear-gradient(110deg,#647fff,#43cbdc);cursor:pointer}
button.red{background:linear-gradient(110deg,#ef5578,#bd365e)}button.gray{background:#263550}button:disabled{opacity:.45}
.row{display:flex;gap:10px;align-items:center;padding:12px 0;border-bottom:1px solid #283653}.row:last-child{border:0}.tag{min-width:27px;height:27px;border-radius:9px;display:grid;place-items:center;background:#263550}
.win{color:#37d69b}.loss{color:#ff6685}.bet{color:#75b8ff}.err{color:#ff9aab}.empty{text-align:center;color:var(--muted);padding:25px}
@media(max-width:650px){.stats{grid-template-columns:repeat(2,1fr)}.grid{grid-template-columns:1fr}.wrap{padding-top:14px}}
</style></head><body><div class="wrap">
<header><div><div class="brand">🟦 LC79 AUTO BET · RENDER</div><div class="muted">Worker chạy trên máy chủ, không phụ thuộc trình duyệt đang mở</div></div>{% if logged %}<form method="post" action="/logout"><button class="gray">Đăng xuất</button></form>{% endif %}</header>
{% if not logged %}
<section class="card" style="max-width:470px;margin:7vh auto">
<h1>Đăng nhập quản trị</h1><p class="muted">Dùng mật khẩu ADMIN_PASSWORD đặt trong Render Environment.</p>
<form method="post" action="/login">
<label>Mật khẩu quản trị</label><input type="password" name="password" required autocomplete="current-password">
<button style="width:100%">ĐĂNG NHẬP</button></form>
{% if error %}<p class="err">{{error}}</p>{% endif %}
</section>
{% else %}
<section class="card">
<h1>Thiết lập key & tài khoản game</h1>
<p class="muted">Key được kiểm tra qua CHECKKEY_URL. Mật khẩu game được mã hóa trước khi lưu vào SQLite.</p>
<form method="post" action="/activate"><input type="hidden" name="csrf" value="{{ csrf }}">
<div class="grid"><div><label>KEY KÍCH HOẠT</label><input name="key" type="password" required autocomplete="off"></div><div><label>DEVICE ID</label><input name="device_id" value="{{device_id}}" readonly></div>
<div><label>Tài khoản LC79</label><input name="username" required></div><div><label>Mật khẩu LC79</label><input name="game_password" type="password" required autocomplete="new-password"></div></div>
<button>LƯU & KIỂM TRA KEY</button></form>
{% if msg %}<p class="muted">{{msg}}</p>{% endif %}
</section>
<section class="stats">
<div class="card stat"><small>SỐ DƯ</small><b id="balance">—</b></div><div class="card stat"><small>MỤC TIÊU</small><b id="target">—</b></div>
<div class="card stat"><small>THẮNG / THUA</small><b><span class="win" id="wins">0</span> / <span class="loss" id="losses">0</span></b></div>
<div class="card stat"><small>SỐ LỆNH</small><b id="bets">0</b></div></section>
<section class="card"><h3>⚙️ Cấu hình chạy nền</h3>
<form id="startForm"><div class="grid"><div><label>Số dư mục tiêu (VNĐ)</label><input name="target" type="number" min="1" step="1000" placeholder="VD 200000" required></div><div><label>Dừng lỗ (VNĐ, 0 = tắt)</label><input name="stop_loss" type="number" min="0" step="1000" value="50000"></div></div>
<p class="muted">Cược 2% số dư, làm tròn 1.000đ · min 1.000đ · max 10.000đ · không gấp thếp · chờ 15 giây sau phiên mới.</p>
<button id="start">▶ BẮT ĐẦU TREO BOT</button> <button class="red" type="button" id="stop">■ DỪNG BOT</button></form>
<p id="status" class="muted">Đang tải...</p></section>
<section class="card"><h3>📜 Lịch sử hoạt động</h3><div id="history" class="empty">Chưa có hoạt động</div></section>
{% endif %}
</div>
{% if logged %}
<script>
const CSRF={{ csrf|tojson }};
const fmt=n=>Number(n||0).toLocaleString('vi-VN')+'đ';
async function refresh(){try{let r=await fetch('/api/status',{cache:'no-store'});if(!r.ok)return;let s=await r.json();let b=s.bot;
document.getElementById('balance').textContent=fmt(b.balance);document.getElementById('target').textContent=fmt(b.target);document.getElementById('wins').textContent=b.wins;document.getElementById('losses').textContent=b.losses;document.getElementById('bets').textContent=b.bets;
document.getElementById('status').textContent=(b.running?'🟢 ':'🟡 ')+b.status;
let logs=(b.logs||[]).slice().reverse();document.getElementById('history').innerHTML=logs.length?logs.map(x=>`<div class="row"><div class="tag">${x.type==='win'?'✓':x.type==='loss'?'×':x.type==='bet'?'↗':'!'}</div><div><b class="${x.type==='win'?'win':x.type==='loss'?'loss':x.type==='bet'?'bet':'err'}">${safe(x.message)}</b><div class="muted">${safe(x.time)} ${x.session?'· phiên #'+x.session:''}</div></div></div>`).join(''):'<div class="empty">Chưa có hoạt động</div>';
document.getElementById('start').disabled=!!b.running;
}catch(e){}}
function safe(x){return String(x??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
document.getElementById('startForm').addEventListener('submit',async e=>{e.preventDefault();let d=Object.fromEntries(new FormData(e.target));let r=await fetch('/api/start',{method:'POST',headers:{'Content-Type':'application/json','X-CSRF-Token':CSRF},body:JSON.stringify(d)});let j=await r.json();alert(j.message||j.error||'OK');refresh()});
document.getElementById('stop').addEventListener('click',async()=>{let r=await fetch('/api/stop',{method:'POST',headers:{'X-CSRF-Token':CSRF}});let j=await r.json();alert(j.message||'Đã gửi yêu cầu dừng');refresh()});
refresh();setInterval(refresh,3000);
</script>
{% endif %}
</body></html>
"""

def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin_ok"):
            if request.path.startswith("/api/"):
                return jsonify(error="UNAUTHORIZED"), 401
            return redirect(url_for("index"))
        return fn(*args, **kwargs)
    return wrapper

@app.after_request
def secure_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'"
    return resp

@app.route("/", methods=["GET"])
def index():
    return render_template_string(PAGE, logged=bool(session.get("admin_ok")),
                                  error=None, msg=None, device_id=DEVICE_ID, csrf=session.get("csrf", ""))

@app.route("/login", methods=["POST"])
def do_login():
    supplied = request.form.get("password", "")
    if secrets.compare_digest(supplied, ADMIN_PASSWORD):
        session.clear()
        session.permanent = True
        session["admin_ok"] = True
        session["csrf"] = secrets.token_urlsafe(24)
        return redirect("/")
    return render_template_string(PAGE, logged=False, error="Mật khẩu không đúng.", msg=None, device_id=DEVICE_ID), 401

@app.route("/logout", methods=["POST"])
@login_required
def do_logout():
    session.clear()
    return redirect("/")

@app.route("/activate", methods=["POST"])
@login_required
def activate():
    if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "")):
        return jsonify(error="CSRF không hợp lệ. Tải lại trang."), 403
    key = request.form.get("key", "").strip()
    device = request.form.get("device_id", "")
    username = request.form.get("username", "").strip()
    password = request.form.get("game_password", "")
    if device != DEVICE_ID:
        return render_template_string(PAGE, logged=True, error=None, msg="DEVICE_ID không khớp.", device_id=DEVICE_ID, csrf=session.get("csrf", "")), 400
    if not username or not password:
        return render_template_string(PAGE, logged=True, error=None, msg="Thiếu tài khoản hoặc mật khẩu game.", device_id=DEVICE_ID, csrf=session.get("csrf", "")), 400
    ok, message, expiry = verify_key(key)
    if not ok:
        return render_template_string(PAGE, logged=True, error=None, msg=message, device_id=DEVICE_ID, csrf=session.get("csrf", "")), 403
    try:
        client = GameClient(username, password)
        client.login()
        balance = client.balance()
        if balance is None:
            raise RuntimeError("Đăng nhập game được nhưng không đọc được số dư.")
        store_game_credentials(username, password, key)
        with db_lock:
            c = db()
            c.execute("UPDATE secrets_store SET license_expires=? WHERE id=1", (expiry,))
            c.commit()
            c.close()
        st = load_state()
        st["balance"] = balance
        st["status"] = "Đã xác thực key và tài khoản game"
        add_log(st, "info", f"Đã kết nối tài khoản game · số dư {balance:,}đ")
        save_state(st)
        return render_template_string(PAGE, logged=True, error=None, msg="Kích hoạt thành công. Số dư: {:,}đ".format(balance), device_id=DEVICE_ID, csrf=session.get("csrf", ""))
    except Exception as e:
        return render_template_string(PAGE, logged=True, error=None, msg=str(e)[:220], device_id=DEVICE_ID, csrf=session.get("csrf", "")), 400

@app.route("/api/status")
@login_required
def api_status():
    st = load_state()
    return jsonify(bot={k: st.get(k) for k in ("running","status","balance","target","initial","stop_loss","bets","wins","losses","logs")})

@app.route("/api/start", methods=["POST"])
@login_required
def api_start():
    if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session.get("csrf", "")):
        return jsonify(error="CSRF không hợp lệ. Tải lại trang."), 403
    data = request.get_json(silent=True) or {}
    try:
        row = get_secret_row()
        if not row:
            return jsonify(error="Hãy kích hoạt key và tài khoản game trước."), 400
        ok, msg = license_still_valid(force=True)
        if not ok:
            return jsonify(error=msg), 403
        target = int(data.get("target", 0))
        sl = int(data.get("stop_loss", 0))
        if target <= 0 or sl < 0:
            return jsonify(error="Số dư mục tiêu/dừng lỗ không hợp lệ."), 400
        client = GameClient(row["game_user"], decrypt_game_password(row))
        client.login()
        bal = client.balance()
        if bal is None:
            return jsonify(error="Không đọc được số dư tài khoản."), 400
        if target <= bal:
            return jsonify(error=f"Mục tiêu phải lớn hơn số dư hiện tại ({bal:,}đ)."), 400
        st = default_state()
        st.update({"running": True, "status": "Worker đang khởi tạo", "initial": bal,
                   "balance": bal, "target": target, "stop_loss": sl, "updated": time.time()})
        add_log(st, "info", f"Bắt đầu · mục tiêu {target:,}đ · dừng lỗ {sl:,}đ")
        save_state(st)
        return jsonify(message="Đã bật worker chạy nền.")
    except Exception as e:
        return jsonify(error=str(e)[:220]), 400

def verify_key_again_from_hash(row):
    # Không thể khôi phục key gốc từ SHA256; yêu cầu người dùng nhập lại khi cần gia hạn.
    return False, "Phiên key cần được kích hoạt lại. Hãy gửi lại key trong mục Kích hoạt.", None

@app.route("/api/stop", methods=["POST"])
@login_required
def api_stop():
    if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), session.get("csrf", "")):
        return jsonify(error="CSRF không hợp lệ. Tải lại trang."), 403
    st = load_state()
    st["running"] = False
    st["status"] = "Đã dừng thủ công"
    add_log(st, "stop", st["status"])
    save_state(st)
    return jsonify(message="Đã gửi yêu cầu dừng.")

@app.route("/health")
def health():
    return jsonify(ok=True, worker=worker_started)

@app.route("/favicon.ico")
def favicon():
    return "", 204

# Gunicorn imports this module; start exactly one worker thread in its sole process.
init_db()
start_worker()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=PORT, threaded=True)
