import base64
import hashlib
import json
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

import websocket  # pip install websocket-client

LOGIN_URL = "https://apifo88daigia.tele68.com/api"
LOBBY_URL = "https://wlb.tele68.com/v1/lobby/auth/login"
ACCOUNT_URL = "https://athirdparty.tele68.com/v1/via/account"
SESSIONS_URL = "https://wtx.tele68.com/v1/tx/sessions"
WS_URL = "wss://wtx.tele68.com/tx/?EIO=4&transport=websocket"
ORIGIN = "https://lc79c.vin"

POLL_SEC = 2
BET_DELAY_SEC = 15
SETTLE_WAIT_SEC = 3
MIN_BET = 1000
MAX_BET = 10000
STAKE_PCT = 0.02
LOSS_STREAK_REST = 3
REST_SESSIONS = 3
MAX_BETS_PER_RUN = 150

STATE_FILE = "lc79_state.json"
TZ_VN = timezone(timedelta(hours=7))


def now_hms() -> str:
    return datetime.now(TZ_VN).strftime("%H:%M:%S")


def http_json(url: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None) -> dict:
    hdrs = {
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    if headers:
        hdrs.update(headers)
    data = None
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("API trả dữ liệu không hợp lệ.")
    return parsed


def decode_jwt_nickname(token: str, fallback: str) -> str:
    part = token.replace("Bearer ", "").strip().split(".")
    b64 = part[1] if len(part) > 1 else part[0]
    b64 += "=" * ((4 - len(b64) % 4) % 4)
    try:
        obj = json.loads(base64.urlsafe_b64decode(b64).decode("utf-8"))
        return str(obj.get("nickname") or fallback)
    except Exception:
        return fallback


def api_login(username: str, password: str) -> dict:
    pw_md5 = hashlib.md5(password.encode("utf-8")).hexdigest()
    q = urllib.parse.urlencode({"c": "3", "un": username, "pw": pw_md5, "cp": "R", "cl": "R", "pf": "web", "at": ""})
    r = http_json(f"{LOGIN_URL}?{q}")
    if not r.get("success") or not r.get("sessionKey") or not r.get("accessToken"):
        raise RuntimeError("Đăng nhập LC79 thất bại.")
    nick = decode_jwt_nickname(str(r["sessionKey"]), username)
    access = str(r["accessToken"])
    lobby = http_json(
        f"{LOBBY_URL}?cp=R&cl=R&pf=web&at=",
        method="POST",
        payload={"nickName": nick, "accessToken": access},
    )
    if not lobby.get("token"):
        raise RuntimeError("Không lấy được token lobby.")
    return {"username": username, "nickname": nick, "access": access, "jwt": str(lobby["token"])}


def get_balance(client: dict) -> int | None:
    try:
        q = urllib.parse.urlencode({"cp": "R", "cl": "R", "pf": "web", "at": client["access"]})
        r = http_json(f"{ACCOUNT_URL}?{q}", headers={"Authorization": f"Bearer {client['jwt']}"})
        return int(r["balance"]) if "balance" in r and r["balance"] is not None else None
    except Exception:
        return None


def get_sessions() -> list[dict]:
    try:
        r = http_json(SESSIONS_URL)
        items = r.get("list") or []
        return items[:150] if isinstance(items, list) else []
    except Exception:
        return []


def results_of(sessions: list[dict]) -> list[str]:
    ordered = sorted(sessions, key=lambda s: int(s.get("id") or 0))
    return [s["resultTruyenThong"] for s in ordered if s.get("resultTruyenThong") in ("TAI", "XIU")]


def predict_side(results: list[str]) -> tuple[str | None, str]:
    r = results[-30:]
    n = len(r)
    if n < 5:
        return None, "Chưa đủ 5 phiên"
    h = [1 if v == "TAI" else 0 for v in r]
    p_bias = sum(h) / n

    trans = {0: {0: 0, 1: 0}, 1: {0: 0, 1: 0}}
    for i in range(n - 1):
        trans[h[i]][h[i + 1]] += 1
    row = trans[h[-1]]
    tot = row[0] + row[1]
    p_m1 = (row[1] / tot) if tot else 0.5

    pairs: dict[str, list[int]] = {}
    for i in range(n - 2):
        k = f"{h[i]}{h[i + 1]}"
        pairs.setdefault(k, [0, 0])[h[i + 2]] += 1
    key = f"{h[-2]}{h[-1]}"
    p_m2 = 0.5
    if key in pairs:
        z = pairs[key][0] + pairs[key][1]
        if z:
            p_m2 = pairs[key][1] / z

    recent = h[-5:]
    m = len(recent)
    pattern = "NONE"
    pattern_pred = None

    run = 1
    for i in range(m - 2, -1, -1):
        if recent[i] == recent[-1]:
            run += 1
        else:
            break
    if run >= 3:
        pattern, pattern_pred = "BET_TAIL", recent[-1]
    elif len(set(recent)) == 1:
        pattern, pattern_pred = "BET", recent[-1]
    elif m >= 2 and all(recent[i] != recent[i + 1] for i in range(m - 1)):
        pattern, pattern_pred = "1-1", 1 - recent[-1]

    if pattern_pred is None and m >= 3:
        tail3 = recent[-3:]
        if tail3 == [1, 0, 0]:
            pattern, pattern_pred = "1-2", 1
        elif tail3 == [0, 1, 1]:
            pattern, pattern_pred = "1-2", 0

    if pattern_pred is None and m >= 4:
        tail4 = recent[-4:]
        if tail4 in ([1, 1, 0, 0], [0, 0, 1, 1]):
            pattern, pattern_pred = "2-2", 1 - tail4[-1]
        elif tail4 in ([1, 1, 1, 0], [0, 0, 0, 1]):
            pattern, pattern_pred = "3-1", 1 - tail4[-1]

    p_pattern = 0.5 if pattern_pred is None else float(pattern_pred)
    score = 0.45 * p_pattern + 0.25 * p_m1 + 0.15 * p_m2 + 0.15 * p_bias
    if abs(score - 0.5) < 0.03:
        side = None
    else:
        side = "TAI" if score > 0.5 else "XIU"
    return side, f"{pattern} · 30 phiên · Tài {score * 100:.1f}%"


def place_bet_ws(client: dict, side: str, amount: int) -> tuple[bool, str]:
    ws = None
    try:
        ws = websocket.create_connection(
            WS_URL,
            timeout=8,
            origin=ORIGIN,
            header=["User-Agent: Mozilla/5.0"],
        )
        ws.settimeout(1.5)
        ws.recv()
        ws.send("40/tx," + json.dumps({"token": client["jwt"]}, separators=(",", ":")))
        authed = False
        deadline = time.time() + 4
        while time.time() < deadline:
            try:
                msg = ws.recv()
            except websocket.WebSocketTimeoutException:
                continue
            if not msg:
                continue
            if msg.startswith("40/tx"):
                authed = True
                break
            if msg.startswith("44") or msg.startswith("41"):
                return False, "Server từ chối xác thực."
        if not authed:
            return False, "Không nhận được xác nhận WebSocket."
        ws.send("42/tx," + json.dumps(["bet", {"type": side, "amount": amount}], separators=(",", ":")))
        deadline = time.time() + 1.5
        while time.time() < deadline:
            try:
                msg = ws.recv()
            except websocket.WebSocketTimeoutException:
                break
            if msg and (msg.startswith("44") or msg.startswith("41")):
                return False, "Server từ chối lệnh cược."
        return True, ""
    except Exception as exc:
        return False, str(exc)
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def save_state(state: dict) -> None:
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_FILE)


def add_log(bot: dict, kind: str, message: str, session: int | None = None) -> None:
    entry = {"time": now_hms(), "type": kind, "message": message}
    if session is not None:
        entry["session"] = session
    bot["logs"] = (bot.get("logs") or [])[-79:] + [entry]
    print(f"[{entry['time']}] {kind.upper()}: {message}", flush=True)


def run_loop(username: str, password: str, target_balance: int, stop_loss: int) -> None:
    client = api_login(username, password)
    bal = get_balance(client)
    if bal is None:
        raise RuntimeError("Không đọc được số dư ban đầu.")

    state = {
        "client": {"nickname": client["nickname"], "username": client["username"]},
        "bot": {
            "running": True,
            "status": "Đang chạy nền Python",
            "initial": bal,
            "balance": bal,
            "target_balance": target_balance,
            "stop_loss": stop_loss,
            "last_id": 0,
            "pending": None,
            "new_seen": None,
            "rest": 0,
            "loss_streak": 0,
            "bets": 0,
            "wins": 0,
            "losses": 0,
            "logs": [],
        },
    }
    bot = state["bot"]
    add_log(bot, "info", f"Bắt đầu · mục tiêu {target_balance:,}đ · vốn {bal:,}đ")
    save_state(state)

    while bot["running"]:
        sessions = get_sessions()
        if not sessions:
            bot["status"] = "Không lấy được dữ liệu phiên"
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        top_id = max(int(s.get("id") or 0) for s in sessions)
        if not bot["last_id"]:
            bot["last_id"] = top_id
            bot["new_seen"] = None
            bot["status"] = "Đã đồng bộ · chờ phiên mới"
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        if top_id > int(bot["last_id"]):
            bot["last_id"] = top_id
            bot["new_seen"] = {"id": top_id, "at": int(time.time())}

        pending = bot.get("pending")
        if pending:
            target = next(
                (s for s in sorted(sessions, key=lambda x: int(x.get("id") or 0)) if int(s.get("id") or 0) > int(pending["after_id"])),
                None,
            )
            res = (target or {}).get("resultTruyenThong")
            if res in ("TAI", "XIU"):
                won = res == pending["side"]
                new_bal = None
                for _ in range(2):
                    time.sleep(SETTLE_WAIT_SEC)
                    new_bal = get_balance(client)
                    if new_bal is not None:
                        break
                if new_bal is None:
                    new_bal = int(pending["bal_before"]) + (int(pending["amount"]) if won else -int(pending["amount"]))
                delta = new_bal - int(pending["bal_before"])
                bot["balance"] = new_bal
                bot["pending"] = None
                sid = int((target or {}).get("id") or 0)
                if won and delta > 0:
                    bot["wins"] += 1
                    bot["loss_streak"] = 0
                    add_log(bot, "win", f"THẮNG {pending['side']} · +{delta:,}đ", sid)
                elif (not won) and delta < 0:
                    bot["losses"] += 1
                    bot["loss_streak"] += 1
                    add_log(bot, "loss", f"THUA {pending['side']} · {delta:,}đ", sid)
                    if bot["loss_streak"] >= LOSS_STREAK_REST:
                        bot["rest"] = REST_SESSIONS
                        bot["loss_streak"] = 0
                        add_log(bot, "pause", f"Nghỉ {REST_SESSIONS} phiên sau chuỗi thua")
                else:
                    add_log(bot, "warn", "Chưa xác nhận biến động số dư", sid)
                save_state(state)

        bal = get_balance(client)
        if bal is not None:
            bot["balance"] = bal
        if bal is not None and bal >= target_balance:
            bot["running"] = False
            bot["status"] = "ĐÃ ĐẠT SỐ DƯ MỤC TIÊU"
            add_log(bot, "target", "Đạt mục tiêu · tự dừng")
            save_state(state)
            break
        if bal is not None and stop_loss > 0 and bal <= int(bot["initial"]) - stop_loss:
            bot["running"] = False
            bot["status"] = "ĐÃ CHẠM MỨC DỪNG LỖ"
            add_log(bot, "stop", "Chạm dừng lỗ · tự dừng")
            save_state(state)
            break
        if bot["bets"] >= MAX_BETS_PER_RUN or (bal is not None and bal < MIN_BET):
            bot["running"] = False
            bot["status"] = "Dừng theo giới hạn"
            save_state(state)
            break
        if bot["rest"] > 0:
            bot["rest"] -= 1
            bot["status"] = f"Nghỉ · còn {bot['rest']} phiên"
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        seen = bot.get("new_seen")
        if not seen or int(seen["id"]) != top_id or bot.get("pending"):
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        elapsed = int(time.time()) - int(seen["at"])
        if elapsed < BET_DELAY_SEC:
            bot["status"] = f"Đợi {BET_DELAY_SEC - elapsed}s"
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        side, label = predict_side(results_of(sessions))
        if not side:
            bot["status"] = "Chưa có mẫu hình · bỏ qua"
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        cur_bal = bal if bal is not None else int(bot["balance"])
        stake = int((cur_bal * STAKE_PCT) // 1000) * 1000
        stake = max(MIN_BET, min(MAX_BET, stake))
        if stake > cur_bal:
            bot["running"] = False
            bot["status"] = "Số dư không đủ cược tối thiểu"
            save_state(state)
            break

        ok, info = place_bet_ws(client, side, stake)
        if not ok:
            bot["status"] = f"Lỗi WS: {info}"
            add_log(bot, "error", f"WebSocket: {info}", top_id)
            save_state(state)
            time.sleep(POLL_SEC)
            continue

        bot["bets"] += 1
        bot["pending"] = {"side": side, "amount": stake, "after_id": top_id, "bal_before": cur_bal}
        bot["status"] = "Đã gửi lệnh · chờ kết quả"
        add_log(bot, "bet", f"ĐẶT {side} · {stake:,}đ · {label}", top_id)
        save_state(state)
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    run_loop(
        username=os.environ.get("LC79_USER", ""),
        password=os.environ.get("LC79_PASS", ""),
        target_balance=int(os.environ.get("LC79_TARGET", "200000")),
        stop_loss=int(os.environ.get("LC79_STOPLOSS", "50000")),
    )
