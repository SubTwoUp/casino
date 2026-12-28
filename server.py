#!/usr/bin/env python3
"""Демо-казино на «NFT-подарках»: мини-приложение Telegram + бот.
Только игровой баланс: ни пополнений, ни вывода. Нужен лишь Python 3.10+."""
import base64, hashlib, hmac, json, math, os, random, re, sqlite3, threading, time
import urllib.parse, urllib.request
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).parent


def load_env():
    f = ROOT / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
TOKEN = os.getenv("BOT_TOKEN", "")
ADMINS = {int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x}
WEBAPP_URL = os.getenv("WEBAPP_URL", "")
DEV = os.getenv("DEV_MODE") == "1"          # вход без Telegram, только localhost
PORT = int(os.getenv("PORT", "8080"))
UPLOADS = Path(os.getenv("DB_PATH", str(ROOT / "casino.db"))).parent / "uploads"   # на Railway это диск /data
RNG = random.SystemRandom()
LOCK = threading.RLock()
CUR = ("rub", "gram", "star")


class Err(Exception):
    pass


# ---------- база ----------
DB = sqlite3.connect(os.getenv("DB_PATH", str(ROOT / "casino.db")),
                     check_same_thread=False, isolation_level=None)
DB.row_factory = sqlite3.Row
DB.executescript("""
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, rub INTEGER, gram INTEGER, banned INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS inv(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, gift TEXT);
CREATE TABLE IF NOT EXISTS promo(code TEXT PRIMARY KEY, amount INTEGER, cur TEXT, uses INTEGER, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS promo_used(code TEXT, uid INTEGER, PRIMARY KEY(code, uid));
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS advent(season TEXT, uid INTEGER, day INTEGER, PRIMARY KEY(season, uid, day));
CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, descr TEXT, link TEXT, channel TEXT, amount INTEGER, cur TEXT);
CREATE TABLE IF NOT EXISTS task_done(task INTEGER, uid INTEGER, status TEXT, note TEXT, PRIMARY KEY(task, uid));
""")
if "star" not in [r["name"] for r in DB.execute("PRAGMA table_info(users)")]:
    DB.execute("ALTER TABLE users ADD COLUMN star INTEGER DEFAULT 0")


def q(sql, *a):
    return DB.execute(sql, a).fetchall()


def q1(sql, *a):
    return DB.execute(sql, a).fetchone()


# Суммы хранятся целыми «копейками» (сотые доли), чтобы не было ошибок округления.
def cents(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        raise Err("Неверная сумма")
    if not math.isfinite(v) or v <= 0 or v > 1e9:
        raise Err("Неверная сумма")
    return int(round(v * 100))


def check_cur(c):
    if c not in CUR:
        raise Err("Неизвестная валюта")
    return c


def add(uid, cur, amount):
    check_cur(cur)
    DB.execute(f"UPDATE users SET {cur}={cur}+? WHERE id=?", (amount, uid))


def take(uid, cur, amount):
    check_cur(cur)
    if amount <= 0:
        raise Err("Ставка слишком мала")
    r = DB.execute(f"UPDATE users SET {cur}={cur}-? WHERE id=? AND {cur}>=?", (amount, uid, amount))
    if r.rowcount != 1:
        raise Err("Недостаточно средств")


# ---------- настройки (редактируются из админки) ----------
DEFAULTS = {
    "gram_rate": 150,       # сколько рублей стоит 1 грам
    "star_rate": 1.5,       # рублей за 1 звезду (официального API курса нет)
    "auto_rate": True,      # курс грама брать с биржи
    "bots": True,           # демо-боты в рулетке
    "advent": {"start": "2026-12-28", "rewards": [
        ["rub", 50], ["rub", 75], ["gift", "heart"], ["gram", 1], ["rub", 150], ["gift", "rose"], ["rub", 200],
        ["gram", 2], ["gift", "cake"], ["rub", 300], ["gift", "rocket"], ["gram", 3], ["rub", 500], ["gift", "ring"]]},
    "gifts": [  # id, название, цена в рублях, значок, цвет, своя картинка
        ["bear", "Мишка", 50, "🎁", "#8d6e63", ""],
        ["lolly", "Леденец", 70, "🎁", "#ec407a", ""],
        ["heart", "Сердце", 90, "🎁", "#ec407a", ""],
        ["cupcake", "Капкейк", 120, "🎁", "#f06292", ""],
        ["rose", "Роза", 150, "🎁", "#e53935", ""],
        ["star", "Звезда", 200, "🎁", "#fbc02d", ""],
        ["cake", "Торт", 250, "🎁", "#ffb74d", ""],
        ["potion", "Зелье", 320, "🎁", "#ab47bc", ""],
        ["globe", "Снежный шар", 380, "🎁", "#64b5f6", ""],
        ["rocket", "Ракета", 450, "🎁", "#42a5f5", ""],
        ["cat", "Кот", 550, "🎁", "#7e6cf0", ""],
        ["bear_love", "Мишка Love", 650, "🎁", "#ff5fa2", ""],
        ["cup", "Кубок", 800, "🎁", "#fbc02d", ""],
        ["bear_snow", "Снежный мишка", 1000, "🎁", "#8ecbff", ""],
        ["lamp", "Лампа джинна", 1200, "🎁", "#ffa726", ""],
        ["ring", "Кольцо", 1500, "🎁", "#26c6da", ""],
        ["ring_love", "Кольцо любви", 1900, "🎁", "#ff7ac0", ""],
        ["orb", "Шар судьбы", 2300, "🎁", "#26c6da", ""],
        ["ring_emerald", "Изумрудное кольцо", 2800, "🎁", "#35c97a", ""],
        ["gem", "Алмаз", 3500, "🎁", "#7e57c2", ""],
        ["mask", "Ледяная маска", 4200, "🎁", "#8fd0ff", ""],
        ["ring_ruby", "Рубиновое кольцо", 5000, "🎁", "#ff4466", ""],
        ["ring_frost", "Морозное кольцо", 6000, "🎁", "#aee4ff", ""],
        ["bear_angel", "Мишка-ангел", 7500, "🎁", "#5aa9ff", ""],
        ["crown", "Корона", 9000, "🎁", "#ff8f00", ""],
        ["gem_blue", "Сапфир", 11000, "🎁", "#38b6ff", ""],
        ["bear_hell", "Адский мишка", 13000, "🎁", "#ff5a1f", ""],
        ["gem_green", "Изумруд", 16000, "🎁", "#2ed573", ""],
        ["bear_boss", "Мишка-босс", 20000, "🎁", "#a06bff", ""],
        ["dragon", "Дракон", 25000, "🎁", "#00c853", ""],
        ["ring_shadow", "Кольцо тьмы", 35000, "🎁", "#8a4dff", ""],
        ["gem_red", "Кровавый рубин", 50000, "🎁", "#ff4757", ""],
        ["bear_gold", "Золотой мишка", 80000, "🎁", "#ffc233", ""]],
    "cases": [  # id, название, цена в рублях, {подарок: вес}
        ["farm", "Farm", 110, {"bear": 43.92, "lolly": 28.359, "cupcake": 14.073, "star": 7.244, "potion": 3.932, "cat": 1.945, "ring": 0.528}],
        ["bears", "Bears", 150, {"bear": 93.661, "bear_love": 3.794, "bear_snow": 2.214, "bear_angel": 0.178, "bear_hell": 0.09, "bear_boss": 0.052, "bear_gold": 0.009}],
        ["winter", "Winter", 230, {"lolly": 84.252, "globe": 11.065, "bear_snow": 3.465, "mask": 0.619, "ring_frost": 0.404, "gem_blue": 0.195}],
        ["rings", "Rings", 340, {"heart": 91.626, "ring": 3.132, "ring_love": 2.358, "ring_emerald": 1.481, "ring_ruby": 0.738, "ring_frost": 0.593, "ring_shadow": 0.071}],
        ["hell", "Hell", 490, {"rose": 65.037, "potion": 27.211, "lamp": 5.951, "ring_ruby": 1.153, "bear_hell": 0.384, "dragon": 0.181, "gem_red": 0.082}],
        ["heaven", "Heaven", 530, {"star": 64.922, "globe": 30.053, "orb": 3.464, "bear_angel": 0.839, "crown": 0.674, "bear_gold": 0.049}]],
}


def cfg(k):
    r = q1("SELECT v FROM kv WHERE k=?", k)
    return json.loads(r["v"] if r else json.dumps(DEFAULTS[k]))   # всегда копия


def set_cfg(k, v):
    DB.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False)))


TG_IMG = {}   # настоящие картинки подарков Telegram
TG_EMOJI = {"🧸": "bear", "💝": "heart", "🌹": "rose", "🎂": "cake", "🚀": "rocket",
            "💍": "ring", "💎": "gem", "🏆": "cup"}


def gifts():
    return {g[0]: {"id": g[0], "name": g[1], "price": g[2], "icon": g[3], "color": g[4],
                   "img": g[5] or TG_IMG.get(g[0]) or (f"gifts/{g[0]}.svg" if (ROOT / "static" / "gifts" / f"{g[0]}.svg").exists() else "")}
            for g in cfg("gifts")}


def in_cur(rub, cur):
    """Цена в рублях -> копейки выбранной валюты."""
    return int(round(rub * 100 / rates()[cur]))


LIVE = {"gram": None}


def rates():
    """Сколько рублей стоит одна единица каждой валюты."""
    gram = LIVE["gram"] if cfg("auto_rate") and LIVE["gram"] else cfg("gram_rate")
    return {"rub": 1, "gram": gram, "star": cfg("star_rate")}


def rate_loop():
    url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=rub"
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gift-demo"}), timeout=20) as r:
                v = float(json.load(r)["the-open-network"]["rub"])
            if 0 < v < 1e7:
                LIVE["gram"] = v
        except Exception as e:
            print("Курс:", type(e).__name__)
        time.sleep(300)


def exchange(u, p):
    src, dst = check_cur(p.get("from")), check_cur(p.get("to"))
    amount = cents(p.get("amount"))
    if src == dst:
        raise Err("Выберите разные валюты")
    r = rates()
    got = int(amount * r[src] / r[dst])
    if got < 1:
        raise Err("Сумма слишком мала")
    take(u["id"], src, amount)
    add(u["id"], dst, got)
    return {"got": got / 100, "cur": dst}


# ---------- пользователи ----------
def touch(uid, name):
    DB.execute("INSERT OR IGNORE INTO users(id,name,rub,gram) VALUES(?,?,?,?)", (uid, name, 100000, 1000))
    DB.execute("UPDATE users SET name=? WHERE id=?", (name, uid))
    return q1("SELECT * FROM users WHERE id=?", uid)


def me(u):
    r = q1("SELECT * FROM users WHERE id=?", u["id"])
    inv = [{"id": x["id"], "gift": x["gift"]} for x in q("SELECT * FROM inv WHERE uid=? ORDER BY id DESC", u["id"])]
    return {"id": r["id"], "name": r["name"], "rub": r["rub"] / 100, "gram": r["gram"] / 100, "star": r["star"] / 100,
            "admin": r["id"] in ADMINS, "inv": inv}


def check_init_data(init):
    """Проверка подписи Telegram, чтобы нельзя было выдать себя за админа."""
    data = dict(urllib.parse.parse_qsl(init, keep_blank_values=True))
    got = data.pop("hash", "")
    check = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    good = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    if not TOKEN or not hmac.compare_digest(good, got):
        raise Err("Откройте приложение через бота")
    if time.time() - int(data.get("auth_date", 0)) > 86400:
        raise Err("Сессия устарела, откройте приложение заново")
    u = json.loads(data["user"])
    return u["id"], u.get("first_name", "Игрок")[:32]


# ---------- кейсы ----------
DROPS = []    # последние настоящие выпадения
SEEN = {}     # кто заходил за последние 5 минут


def open_case(u, p):
    case = next((c for c in cfg("cases") if c[0] == p.get("case")), None)
    if not case:
        raise Err("Нет такого кейса")
    cur, n = check_cur(p.get("cur")), int(p.get("count", 1))
    if not 1 <= n <= 5:
        raise Err("Можно открыть от 1 до 5")
    g = gifts()
    pool = [(k, w) for k, w in case[3].items() if k in g and w > 0]
    if not pool:
        raise Err("Кейс пуст")
    take(u["id"], cur, in_cur(case[2], cur) * n)
    won = []
    for win in RNG.choices([k for k, _ in pool], [w for _, w in pool], k=n):
        item = DB.execute("INSERT INTO inv(uid,gift) VALUES(?,?)", (u["id"], win)).lastrowid
        won.append({"gift": win, "item": item})
        DROPS.insert(0, {"name": u["name"], "gift": win})
    del DROPS[20:]
    return {"won": won}


def sell(u, p):
    cur = check_cur(p.get("cur"))
    r = q1("SELECT * FROM inv WHERE id=? AND uid=?", p.get("item"), u["id"])
    if not r or r["gift"] not in gifts():
        raise Err("Предмет не найден")
    DB.execute("DELETE FROM inv WHERE id=?", (r["id"],))
    add(u["id"], cur, in_cur(gifts()[r["gift"]]["price"], cur))
    return {}


# ---------- мины ----------
MINES = {}


def mines_mult(n_mines, opened):
    return round(0.97 * math.comb(25, opened) / math.comb(25 - n_mines, opened), 2) if opened else 1.0


def mines_view(g, **extra):
    return {"open": g["open"], "mult": mines_mult(g["n"], len(g["open"])),
            "next": mines_mult(g["n"], min(len(g["open"]) + 1, 25 - g["n"])),
            "bet": g["bet"] / 100, "cur": g["cur"], "n": g["n"], **extra}


def mines_start(u, p):
    if u["id"] in MINES:
        raise Err("Игра уже идёт")
    n, bet, cur = int(p.get("mines", 3)), cents(p.get("bet")), check_cur(p.get("cur"))
    if not 1 <= n <= 24:
        raise Err("Мин от 1 до 24")
    take(u["id"], cur, bet)
    MINES[u["id"]] = {"n": n, "bet": bet, "cur": cur, "open": [], "bombs": set(RNG.sample(range(25), n))}
    return mines_view(MINES[u["id"]])


def mines_finish(uid):
    g = MINES.pop(uid)
    win = int(g["bet"] * mines_mult(g["n"], len(g["open"])))
    add(uid, g["cur"], win)
    return mines_view(g, over=True, win=win / 100, bombs=sorted(g["bombs"]))


def mines_open(u, p):
    g, c = MINES.get(u["id"]), int(p.get("cell", -1))
    if not g or not 0 <= c < 25 or c in g["open"]:
        raise Err("Неверный ход")
    if c in g["bombs"]:
        MINES.pop(u["id"])
        return mines_view(g, over=True, boom=c, win=0, bombs=sorted(g["bombs"]))
    g["open"].append(c)
    if len(g["open"]) == 25 - g["n"]:
        return mines_finish(u["id"])
    return mines_view(g)


def mines_cash(u, p):
    if u["id"] not in MINES or not MINES[u["id"]]["open"]:
        raise Err("Откройте хотя бы одну клетку")
    return mines_finish(u["id"])


# ---------- хило ----------
HILO = {}


def card():
    return {"r": RNG.randint(2, 14), "s": RNG.choice("♠♥♦♣")}


def odds(r):
    """Шансы и множители «выше или равно» / «ниже или равно» (туз старший)."""
    out = {}
    for side, n in (("hi", 15 - r), ("lo", r - 1)):
        p = n / 13
        out[side] = None if n == 13 else {"p": round(p * 100, 1), "x": round(0.97 / p, 2)}
    return out


def hilo_view(g, **extra):
    return {"card": g["card"], "mult": round(g["mult"], 2), "bet": g["bet"] / 100, "cur": g["cur"],
            "steps": g["steps"], "odds": odds(g["card"]["r"]), **extra}


def hilo_start(u, p):
    if u["id"] in HILO:
        raise Err("Игра уже идёт")
    bet, cur = cents(p.get("bet")), check_cur(p.get("cur"))
    take(u["id"], cur, bet)
    HILO[u["id"]] = {"bet": bet, "cur": cur, "card": card(), "mult": 1.0, "steps": 0}
    return hilo_view(HILO[u["id"]])


def hilo_guess(u, p):
    g, side = HILO.get(u["id"]), p.get("side")
    if not g or side not in ("hi", "lo", "skip"):
        raise Err("Неверный ход")
    old, new = g["card"]["r"], card()
    if side == "skip":
        g["card"] = new
        return hilo_view(g)
    o = odds(old)[side]
    if not o:
        raise Err("Этот вариант недоступен")
    g["card"] = new
    if (side == "hi" and new["r"] < old) or (side == "lo" and new["r"] > old):
        HILO.pop(u["id"])
        return hilo_view(g, over=True, win=0)
    g["mult"] = min(g["mult"] * o["x"], 10000)
    g["steps"] += 1
    return hilo_view(g)


def hilo_cash(u, p):
    g = HILO.get(u["id"])
    if not g or not g["steps"]:
        raise Err("Сделайте хотя бы один верный ход")
    HILO.pop(u["id"])
    win = int(g["bet"] * g["mult"])
    add(u["id"], g["cur"], win)
    return hilo_view(g, over=True, win=win / 100)


# ---------- краш (общий раунд для всех) ----------
GROW = 0.09
CRASH = {"state": "bet", "t": time.time() + 7, "point": 1.0, "bets": {}, "history": [], "n": 1}


def crash_point():
    r = RNG.random()
    return max(1.0, min(1000.0, math.floor(97 / (1 - r)) / 100))


def crash_mult(now):
    return math.floor(math.exp(GROW * (now - CRASH["t"])) * 100) / 100


def crash_pay(uid, mult):
    b = CRASH["bets"][uid]
    b["x"] = mult
    b["win"] = int(b["bet"] * mult) / 100
    add(uid, b["cur"], int(b["bet"] * mult))


def crash_tick(now):
    c = CRASH
    if c["state"] == "bet" and now >= c["t"]:
        c.update(state="fly", t=now, point=crash_point())
    elif c["state"] == "fly":
        m = crash_mult(now)
        for uid, b in c["bets"].items():       # автовывод
            if not b["x"] and b["auto"] and b["auto"] <= min(m, c["point"]):
                crash_pay(uid, b["auto"])
        if m >= c["point"]:
            c["history"] = [c["point"]] + c["history"][:11]
            c.update(state="end", t=now + 4)
    elif c["state"] == "end" and now >= c["t"]:
        c.update(state="bet", t=now + 7, bets={}, n=c["n"] + 1)


def crash_bet(u, p):
    if CRASH["state"] != "bet":
        raise Err("Дождитесь следующего раунда")
    if u["id"] in CRASH["bets"]:
        raise Err("Ставка уже сделана")
    bet, cur = cents(p.get("bet")), check_cur(p.get("cur"))
    auto = float(p.get("auto") or 0)
    auto = math.floor(auto * 100) / 100 if 1.01 <= auto <= 1000 else 0
    take(u["id"], cur, bet)
    CRASH["bets"][u["id"]] = {"name": u["name"], "bet": bet, "cur": cur, "auto": auto, "x": 0, "win": 0}
    return {}


def crash_cash(u, p):
    b = CRASH["bets"].get(u["id"])
    m = crash_mult(time.time()) if CRASH["state"] == "fly" else 0
    if not m or not b or b["x"] or m >= CRASH["point"]:
        raise Err("Поздно или нет ставки")
    crash_pay(u["id"], min(m, b["auto"]) if b["auto"] else m)
    return {"x": b["x"], "win": b["win"]}


def crash_state(u, p):
    now = time.time()
    c = CRASH
    mine = c["bets"].get(u["id"])
    return {"state": c["state"], "n": c["n"], "history": c["history"],
            "left": max(0, c["t"] - now), "grow": GROW,
            "elapsed": now - c["t"] if c["state"] == "fly" else 0,
            "point": c["point"] if c["state"] == "end" else None,
            "mine": mine and {**mine, "bet": mine["bet"] / 100},
            "bets": [{**b, "bet": b["bet"] / 100} for b in c["bets"].values()]}


# ---------- рулетка с людьми (банк, шанс пропорционален ставке) ----------
def new_room(n=1):
    return {"n": n, "players": {}, "start": 0, "spin": 0, "winner": None, "bot_at": 0}


ROOMS = {c: new_room() for c in CUR}
BOT_NAMES = ["Макс", "Алиса", "Денис", "Соня", "Артём", "Лиза"]


def join_room(room, uid, name, amount, bot=False):
    pl = room["players"].setdefault(uid, {"uid": uid, "name": name, "bet": 0, "bot": bot})
    pl["bet"] += amount
    if len(room["players"]) >= 2 and not room["start"]:
        room["start"] = time.time() + 15


def rou_bet(u, p):
    cur, bet = check_cur(p.get("cur")), cents(p.get("bet"))
    room = ROOMS[cur]
    if room["spin"] or (room["start"] and time.time() >= room["start"]):
        raise Err("Колесо уже крутится")
    take(u["id"], cur, bet)
    join_room(room, u["id"], u["name"], bet)
    if cfg("bots") and not room["bot_at"]:
        room["bot_at"] = time.time() + 2
    return {}


def rou_tick(now):
    for cur, room in ROOMS.items():
        if room["spin"]:
            if now - room["spin"] >= 9:
                ROOMS[cur] = new_room(room["n"] + 1)
            continue
        real = sum(p["bet"] for p in room["players"].values() if not p["bot"])
        bots = sum(1 for p in room["players"].values() if p["bot"])
        if real and room["bot_at"] and now >= room["bot_at"] and bots < 3:
            k = bots + 1
            join_room(room, -k - room["n"] % 3 * 10, "🤖 " + BOT_NAMES[(room["n"] + k) % 6],
                      max(1, int(real * RNG.uniform(.2, .9))), bot=True)
            room["bot_at"] = now + RNG.uniform(2, 4) if RNG.random() < .6 else 0
        if room["start"] and now >= room["start"]:
            pls = list(room["players"].values())
            total = sum(p["bet"] for p in pls)
            point = RNG.randrange(total)
            acc = 0
            for p in pls:
                acc += p["bet"]
                if point < acc:
                    break
            room["winner"] = {"uid": p["uid"], "name": p["name"], "pos": point / total, "win": total / 100}
            room["spin"] = now
            if not p["bot"]:
                add(p["uid"], cur, total)


def rou_state(u, p):
    room = ROOMS[check_cur(p.get("cur"))]
    return {"n": room["n"], "left": max(0, room["start"] - time.time()) if room["start"] else None,
            "winner": room["winner"],
            "players": [{**x, "bet": x["bet"] / 100} for x in room["players"].values()]}


# ---------- общее ----------
def state(u, p):
    g = gifts()
    now = time.time()
    SEEN[u["id"]] = now
    return {"drops": DROPS, "online": sum(1 for t in SEEN.values() if now - t < 300), "me": me(u), "gifts": g, "cases": cfg("cases"), "rates": rates(),
            "mines": mines_view(MINES[u["id"]]) if u["id"] in MINES else None,
            "hilo": hilo_view(HILO[u["id"]]) if u["id"] in HILO else None}


def redeem(uid, code):
    code = str(code or "").strip().upper()
    r = q1("SELECT * FROM promo WHERE code=?", code)
    if not r or r["used"] >= r["uses"]:
        raise Err("Промокод не найден или закончился")
    if q1("SELECT 1 FROM promo_used WHERE code=? AND uid=?", code, uid):
        raise Err("Вы уже активировали этот промокод")
    DB.execute("INSERT INTO promo_used VALUES(?,?)", (code, uid))
    DB.execute("UPDATE promo SET used=used+1 WHERE code=?", (code,))
    add(uid, r["cur"], r["amount"])
    return {"amount": r["amount"] / 100, "cur": r["cur"]}


def make_promo(code, amount, cur, uses):
    code = str(code).strip().upper()
    if not (3 <= len(code) <= 24 and code.replace("_", "").isalnum()):
        raise Err("Код: 3–24 буквы или цифры")
    uses = int(uses)
    if uses < 1:
        raise Err("Активаций минимум 1")
    if q1("SELECT 1 FROM promo WHERE code=?", code):
        raise Err("Такой код уже есть")
    DB.execute("INSERT INTO promo(code,amount,cur,uses) VALUES(?,?,?,?)", (code, cents(amount), check_cur(cur), uses))


# ---------- адвент-календарь ----------
def today():
    return datetime.now(timezone(timedelta(hours=3))).date()   # по Москве


def bonus(u, p):
    a = cfg("advent")
    start = date.fromisoformat(a["start"])
    passed = (today() - start).days + 1
    done = {r["day"] for r in q("SELECT day FROM advent WHERE season=? AND uid=?", a["start"], u["id"])}
    return {"days": [{"n": i, "date": (start + timedelta(i - 1)).strftime("%d.%m"), "open": i <= passed,
                      "today": i == passed, "reward": r if i in done else None}
                     for i, r in enumerate(a["rewards"], 1)]}


def advent_open(u, p):
    a, day = cfg("advent"), int(p.get("day", 0))
    passed = (today() - date.fromisoformat(a["start"])).days + 1
    if not 1 <= day <= min(passed, len(a["rewards"])):
        raise Err("Этот день ещё закрыт")
    if q1("SELECT 1 FROM advent WHERE season=? AND uid=? AND day=?", a["start"], u["id"], day):
        raise Err("Уже открыто")
    kind, val = a["rewards"][day - 1]
    if kind == "gift":
        if val not in gifts():
            raise Err("Подарок удалён, напишите админу")
        DB.execute("INSERT INTO inv(uid,gift) VALUES(?,?)", (u["id"], val))
    else:
        add(u["id"], kind, cents(val))
    DB.execute("INSERT INTO advent VALUES(?,?,?)", (a["start"], u["id"], day))
    return {"reward": [kind, val]}


# ---------- задания ----------
def tasks_list(u, p):
    done = {r["task"]: r["status"] for r in q("SELECT * FROM task_done WHERE uid=?", u["id"])}
    return {"tasks": [{**dict(t), "amount": t["amount"] / 100, "status": done.get(t["id"])}
                      for t in q("SELECT * FROM tasks ORDER BY id DESC")]}


def is_member(uid, params):
    """Проверка подписки. Идёт вне общего замка, чтобы не тормозить игры."""
    with LOCK:
        t = q1("SELECT channel FROM tasks WHERE id=?", params.get("id"))
    if not t or not t["channel"]:
        return False
    try:
        m = tg("getChatMember", chat_id=t["channel"], user_id=uid)
    except Exception:
        raise Err("Не удалось проверить подписку: бот должен быть админом канала")
    return m["status"] in ("creator", "administrator", "member") or bool(m.get("is_member"))


def task_claim(u, p):
    t = q1("SELECT * FROM tasks WHERE id=?", p.get("id"))
    if not t:
        raise Err("Задание не найдено")
    if q1("SELECT 1 FROM task_done WHERE task=? AND uid=?", t["id"], u["id"]):
        raise Err("Уже выполнено или на проверке")
    if t["channel"]:
        if not p.get("_member"):
            raise Err("Вы ещё не подписались на канал")
        add(u["id"], t["cur"], t["amount"])
        status = "done"
    else:
        status = "pending"
    note = str(p.get("note") or "")[:200]
    DB.execute("INSERT INTO task_done VALUES(?,?,?,?)", (t["id"], u["id"], status, note))
    return {"status": status, "amount": t["amount"] / 100, "cur": t["cur"]}


def admin_extra(act, p):
    if act == "task_add":
        title, link = str(p["title"]).strip()[:80], str(p.get("link") or "").strip()
        channel = str(p.get("channel") or "").strip()
        if not title:
            raise Err("Введите название")
        if channel:
            channel = "@" + channel.removeprefix("https://t.me/").lstrip("@").strip("/")
            link = link or "https://t.me/" + channel[1:]
        if link and not link.startswith("https://"):
            raise Err("Ссылка должна начинаться с https://")
        DB.execute("INSERT INTO tasks(title,descr,link,channel,amount,cur) VALUES(?,?,?,?,?,?)",
                   (title, str(p.get("descr") or "")[:300], link, channel, cents(p["amount"]), check_cur(p["cur"])))
    elif act == "task_del":
        DB.execute("DELETE FROM tasks WHERE id=?", (p["id"],))
        DB.execute("DELETE FROM task_done WHERE task=?", (p["id"],))
    elif act in ("task_ok", "task_no"):
        r = q1("SELECT t.amount, t.cur FROM task_done d JOIN tasks t ON t.id=d.task "
               "WHERE d.task=? AND d.uid=? AND d.status='pending'", p["id"], p["uid"])
        if not r:
            raise Err("Заявка уже обработана")
        if act == "task_ok":
            add(int(p["uid"]), r["cur"], r["amount"])
            DB.execute("UPDATE task_done SET status='done' WHERE task=? AND uid=?", (p["id"], p["uid"]))
        else:
            DB.execute("DELETE FROM task_done WHERE task=? AND uid=?", (p["id"], p["uid"]))
    elif act == "advent":
        start, rewards = str(p["start"]).strip(), p["rewards"]
        date.fromisoformat(start)
        if not 1 <= len(rewards) <= 31:
            raise Err("В календаре от 1 до 31 дня")
        for kind, val in rewards:
            if not (kind == "gift" and val in gifts()):
                check_cur(kind)
                cents(val)
        set_cfg("advent", {"start": start, "rewards": rewards})
    else:
        return False
    return True


# ---------- апгрейдер ----------
def upgrade(u, p):
    g = gifts()
    r = q1("SELECT * FROM inv WHERE id=? AND uid=?", p.get("item"), u["id"])
    target = p.get("target")
    if not r or r["gift"] not in g:
        raise Err("Выберите свой подарок")
    if target not in g or g[target]["price"] <= g[r["gift"]]["price"]:
        raise Err("Выберите подарок дороже")
    chance = min(0.8, 0.95 * g[r["gift"]]["price"] / g[target]["price"])
    DB.execute("DELETE FROM inv WHERE id=?", (r["id"],))
    roll = RNG.random()
    if roll < chance:
        DB.execute("INSERT INTO inv(uid,gift) VALUES(?,?)", (u["id"], target))
    return {"win": roll < chance, "roll": roll, "chance": chance, "target": target}


# ---------- свои картинки ----------
def save_image(gift_id, data_url):
    try:
        raw = base64.b64decode(str(data_url).split(",", 1)[1], validate=True)
    except Exception:
        raise Err("Не удалось прочитать файл")
    ext = ("png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8\xff")
           else "webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None)
    if not ext or len(raw) > 1_000_000:
        raise Err("Нужна картинка PNG, JPG или WEBP до 1 МБ")
    gl = cfg("gifts")
    g = next((x for x in gl if x[0] == gift_id), None)
    if not g:
        raise Err("Нет такого подарка")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(raw).hexdigest()[:24] + "." + ext
    (UPLOADS / name).write_bytes(raw)
    g[5] = "/u/" + name
    set_cfg("gifts", gl)


# ---------- админка ----------
def admin(u, p):
    if u["id"] not in ADMINS:
        raise Err("Нет доступа")
    act = p.get("act")
    if act == "promo_add":
        make_promo(p["code"], p["amount"], p["cur"], p["uses"])
    elif act == "promo_del":
        DB.execute("DELETE FROM promo WHERE code=?", (p["code"],))
        DB.execute("DELETE FROM promo_used WHERE code=?", (p["code"],))
    elif act in ("give", "ban"):
        uid = int(p["uid"])
        if not q1("SELECT 1 FROM users WHERE id=?", uid):
            raise Err("Игрок не найден (он должен хоть раз открыть приложение)")
        if act == "ban":
            DB.execute("UPDATE users SET banned=1-banned WHERE id=?", (uid,))
        else:
            cur, v = check_cur(p["cur"]), float(p["amount"])
            amount = cents(abs(v)) * (1 if v > 0 else -1)
            DB.execute(f"UPDATE users SET {cur}=max(0,{cur}+?) WHERE id=?", (amount, uid))
    elif act == "settings":
        rate, star = float(p["rate"]), float(p["star_rate"])
        if not (0 < rate < 1e7 and 0 < star < 1e5):
            raise Err("Неверный курс")
        set_cfg("gram_rate", rate)
        set_cfg("star_rate", star)
        set_cfg("auto_rate", bool(p.get("auto_rate")))
        set_cfg("bots", bool(p.get("bots")))
    elif act == "upload":
        save_image(p.get("gift"), p.get("data"))
    elif act == "content_reset":
        DB.execute("DELETE FROM kv WHERE k IN ('gifts','cases')")
    elif act == "content":
        gl, cl = p["gifts"], p["cases"]
        ids = {g[0] for g in gl}
        for g in gl:
            if len(g) != 6 or not 0 < float(g[2]) < 1e9:
                raise Err("Подарок: [id, название, цена, значок, цвет, картинка]")
        for c in cl:
            if len(c) != 4 or float(c[2]) <= 0 or not set(c[3]) <= ids or sum(c[3].values()) <= 0:
                raise Err("Проверьте кейс " + str(c[0]))
        set_cfg("gifts", gl)
        set_cfg("cases", cl)
    elif not admin_extra(act, p) and act != "get":
        raise Err("Неизвестное действие")
    return {"advent": cfg("advent"),
            "tasks": [{**dict(t), "amount": t["amount"] / 100} for t in q("SELECT * FROM tasks ORDER BY id DESC")],
            "pending": [dict(r) for r in q("SELECT d.task, d.uid, d.note, t.title, u.name FROM task_done d "
                        "JOIN tasks t ON t.id=d.task JOIN users u ON u.id=d.uid WHERE d.status='pending' LIMIT 100")],
            "promos": [{**dict(r), "amount": r["amount"] / 100} for r in q("SELECT * FROM promo")],
            "users": [{**dict(r), "rub": r["rub"] / 100, "gram": r["gram"] / 100, "star": r["star"] / 100}
                      for r in q("SELECT * FROM users ORDER BY rowid DESC LIMIT 2000")],
            "total": q1("SELECT count(*) c FROM users")["c"],
            "rate": cfg("gram_rate"), "star_rate": cfg("star_rate"), "auto_rate": cfg("auto_rate"),
            "live_rate": LIVE["gram"], "bots": cfg("bots"), "gifts": cfg("gifts"), "cases": cfg("cases")}


API = {"upgrade": upgrade, "bonus": bonus, "advent_open": advent_open, "tasks": tasks_list, "task_claim": task_claim,
       "state": state, "exchange": exchange, "open": open_case, "sell": sell,
       "mines_start": mines_start, "mines_open": mines_open, "mines_cash": mines_cash,
       "hilo_start": hilo_start, "hilo_guess": hilo_guess, "hilo_cash": hilo_cash,
       "crash": crash_state, "crash_bet": crash_bet, "crash_cash": crash_cash,
       "roulette": rou_state, "roulette_bet": rou_bet,
       "promo": lambda u, p: redeem(u["id"], p.get("code")), "admin": admin}


def call(name, uid, uname, params):
    """Один запрос = одна транзакция под общим замком."""
    if name == "task_claim":
        params = {**params, "_member": is_member(uid, params)}
    with LOCK:
        u = touch(uid, uname)
        if u["banned"]:
            raise Err("Аккаунт заблокирован")
        if name not in API:
            raise Err("Неизвестный запрос")
        DB.execute("BEGIN")
        try:
            res = API[name](u, params)
            DB.execute("COMMIT")
        except BaseException:
            DB.execute("ROLLBACK")
            raise
        return res


def game_loop():
    while True:
        with LOCK:
            now = time.time()
            crash_tick(now)
            rou_tick(now)
        time.sleep(0.1)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(ROOT / "static"), **kw)

    def log_message(self, *a):
        pass

    def do_GET(self):
        m = re.fullmatch(r"/u/([0-9a-f]{24}\.(png|jpg|webp))", self.path)
        if not m:
            return super().do_GET()
        f = UPLOADS / m.group(1)
        if not f.exists():
            return self.send_error(404)
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/" + m.group(2).replace("jpg", "jpeg"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 <= size <= (1_500_000 if self.path == "/api/admin" else 100_000):
                raise Err("Слишком большой запрос")
            params = json.loads(self.rfile.read(size) or b"{}")
            if DEV:
                uid, name = int(self.headers.get("X-Dev-Id") or min(ADMINS or {1})), "Тестер"
            else:
                uid, name = check_init_data(self.headers.get("X-Init-Data", ""))
            code, out = 200, call(self.path.removeprefix("/api/"), uid, name, params)
        except Err as e:
            code, out = 400, {"error": str(e)}
        except Exception as e:
            print("Ошибка:", repr(e))
            code, out = 400, {"error": "Неверный запрос"}
        body = json.dumps(out, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# ---------- бот ----------
def tg(method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 json.dumps(params).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)["result"]


def bot_reply(uid, name, text):
    cmd, *args = text.split() or [""]
    with LOCK:
        touch(uid, name)
        try:
            if cmd == "/start":
                return "🎁 Демо-казино на подарках. Баланс игровой, вывода и пополнения нет."
            if cmd == "/id":
                return f"Ваш ID: {uid}"
            if cmd == "/promo" and len(args) == 1:
                r = call("promo", uid, name, {"code": args[0]})
                return f"✅ Начислено {r['amount']:g} {dict(rub='₽', gram='GRAM', star='⭐')[r['cur']]}"
            if cmd == "/newpromo" and uid in ADMINS:
                if len(args) != 4:
                    return "Формат: /newpromo КОД СУММА rub|gram|star АКТИВАЦИЙ"
                make_promo(*args)
                return f"✅ Промокод {args[0].upper()} создан"
        except Err as e:
            return "❌ " + str(e)
        except ValueError:
            return "❌ Неверное число"
    return "Команды: /start, /promo КОД, /id"


def load_tg_gifts():
    """Берёт картинки подарков через официальный Bot API и кладёт их на диск."""
    try:
        UPLOADS.mkdir(parents=True, exist_ok=True)
        for gift in tg("getAvailableGifts")["gifts"]:
            st = gift["sticker"]
            gid = TG_EMOJI.get(st.get("emoji"))
            thumb = st.get("thumbnail")
            if not gid or gid in TG_IMG or not thumb:
                continue
            path = tg("getFile", file_id=thumb["file_id"])["file_path"]
            with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=30) as r:
                raw = r.read(1_000_000)
            ext = "png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8") else "webp"
            name = hashlib.sha256(raw).hexdigest()[:24] + "." + ext
            (UPLOADS / name).write_bytes(raw)
            TG_IMG[gid] = "/u/" + name
        print("Картинки подарков Telegram:", len(TG_IMG))
    except Exception as e:
        print("Подарки Telegram:", type(e).__name__)     # без токена в логах


def bot_loop():
    offset = 0
    while True:
        try:
            for up in tg("getUpdates", offset=offset, timeout=30):
                offset = up["update_id"] + 1
                m = up.get("message")
                if not m or "text" not in m or m["chat"]["type"] != "private":
                    continue
                extra = {}
                if WEBAPP_URL and m["text"].startswith("/start"):
                    extra["reply_markup"] = {"inline_keyboard": [[{"text": "🎮 Играть", "web_app": {"url": WEBAPP_URL}}]]}
                tg("sendMessage", chat_id=m["chat"]["id"],
                   text=bot_reply(m["from"]["id"], m["from"].get("first_name", "Игрок")[:32], m["text"]), **extra)
        except Exception as e:
            print("Бот:", type(e).__name__)
            time.sleep(3)


if __name__ == "__main__":
    threading.Thread(target=game_loop, daemon=True).start()
    threading.Thread(target=rate_loop, daemon=True).start()
    if TOKEN:
        threading.Thread(target=load_tg_gifts, daemon=True).start()
        threading.Thread(target=bot_loop, daemon=True).start()
    host = "127.0.0.1" if DEV else os.getenv("HOST", "0.0.0.0")
    print(f"Запущено: http://{host}:{PORT}  админы: {sorted(ADMINS) or 'не заданы'}")
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
