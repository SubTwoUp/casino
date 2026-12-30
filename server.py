#!/usr/bin/env python3
"""Демо-казино на «NFT-подарках»: мини-приложение Telegram + бот.
Только игровой баланс: ни пополнений, ни вывода. Нужен лишь Python 3.10+."""
import base64, gzip, hashlib, hmac, json, math, os, random, re, sqlite3, threading, time
import urllib.error, urllib.parse, urllib.request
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
CUR = ("rub", "gram", "usd", "star")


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
CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER, t INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS logs_uid ON logs(uid, id);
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


def to_rub(cur, amount):
    return int(round(amount * rates()[check_cur(cur)]))


def add(uid, cur, amount):
    DB.execute("UPDATE users SET rub=rub+? WHERE id=?", (to_rub(cur, amount), uid))


def take(uid, cur, amount):
    rub = to_rub(cur, amount)
    if rub <= 0:
        raise Err("Ставка слишком мала")
    r = DB.execute("UPDATE users SET rub=rub-? WHERE id=? AND rub>=?", (rub, uid, rub))
    if r.rowcount != 1:
        raise Err("Недостаточно средств")


# ---------- настройки (редактируются из админки) ----------
DEFAULTS = {
    "gram_rate": 150,       # сколько рублей стоит 1 грам
    "star_rate": 1.5,       # рублей за 1 звезду (официального API курса нет)
    "auto_rate": True,      # курс грама брать с биржи
    "bots": True,           # демо-боты в рулетке
    "advent": {"start": "2026-12-28", "rewards": [["rub", n] for n in (5, 7, 10, 10, 15, 15, 20, 20, 25, 25, 30, 35, 40, 50)]},
    "gifts": [  # id, название, цена в рублях, значок, цвет, своя картинка
        ["bear", "Свеча", 50, "🎁", "#e8707a", ""],
        ["lolly", "Леденец", 70, "🎁", "#4aa3c7", ""],
        ["heart", "Кулон-сердце", 90, "🎁", "#7a4fc0", ""],
        ["cupcake", "Пирожное", 120, "🎁", "#d9698f", ""],
        ["rose", "Букет", 150, "🎁", "#3f9a6a", ""],
        ["star", "Клевер", 200, "🎁", "#c99a2e", ""],
        ["cake", "Торт", 250, "🎁", "#5b7bd5", ""],
        ["potion", "Зелье любви", 320, "🎁", "#8e44ad", ""],
        ["globe", "Снежный шар", 380, "🎁", "#3d6fa8", ""],
        ["rocket", "Ракета", 450, "🎁", "#39337a", ""],
        ["cat", "Тыква", 550, "🎁", "#4b2d6f", ""],
        ["bear_love", "Флакон", 650, "🎁", "#c2456e", ""],
        ["cup", "Кубок", 800, "🎁", "#2f7d8c", ""],
        ["bear_snow", "Пряник", 1000, "🎁", "#b33a3a", ""],
        ["lamp", "Лампа джинна", 1200, "🎁", "#1f6f78", ""],
        ["ring", "Кольцо", 1500, "🎁", "#1d8a99", ""],
        ["ring_love", "Подарочная коробка", 1900, "🎁", "#8a3b8f", ""],
        ["orb", "Фонарь", 2300, "🎁", "#2b4a6f", ""],
        ["ring_emerald", "Кепка", 2800, "🎁", "#2e7d4f", ""],
        ["gem", "Кристалл", 3500, "🎁", "#4b3a8f", ""],
        ["mask", "Маска", 4200, "🎁", "#37474f", ""],
        ["ring_ruby", "Бабочка", 5000, "🎁", "#8f2436", ""],
        ["ring_frost", "Часы", 6000, "🎁", "#3b6ea5", ""],
        ["bear_angel", "Очки", 7500, "🎁", "#4a6a7a", ""],
        ["crown", "Корона", 9000, "🎁", "#a8481c", ""],
        ["gem_blue", "Подвеска-луна", 11000, "🎁", "#1c3d7a", ""],
        ["bear_hell", "Шлем героя", 13000, "🎁", "#7a1f12", ""],
        ["gem_green", "Изумруд", 16000, "🎁", "#155e45", ""],
        ["bear_boss", "Ракушка с жемчугом", 20000, "🎁", "#53409c", ""],
        ["dragon", "Котёл", 25000, "🎁", "#2f5130", ""],
        ["ring_shadow", "Кольцо тьмы", 35000, "🎁", "#2a1650", ""],
        ["gem_red", "Кровавый рубин", 50000, "🎁", "#6d0f1c", ""],
        ["bear_gold", "Золотая статуэтка", 80000, "🎁", "#6b4a06", ""]],
    "cases": [  # id, название, цена в рублях, {подарок: вес}
        ["farm", "Farm", 110, {"bear": 43.92, "lolly": 28.359, "cupcake": 14.073, "star": 7.244, "potion": 3.932, "cat": 1.945, "ring": 0.528}],
        ["bears", "Bears", 150, {"bear": 93.661, "bear_love": 3.794, "bear_snow": 2.214, "bear_angel": 0.178, "bear_hell": 0.09, "bear_boss": 0.052, "bear_gold": 0.009}],
        ["winter", "Winter", 230, {"lolly": 84.252, "globe": 11.065, "bear_snow": 3.465, "mask": 0.619, "ring_frost": 0.404, "gem_blue": 0.195}],
        ["rings", "Rings", 340, {"heart": 91.626, "ring": 3.132, "ring_love": 2.358, "ring_emerald": 1.481, "ring_ruby": 0.738, "ring_frost": 0.593, "ring_shadow": 0.071}],
        ["hell", "Hell", 490, {"rose": 65.037, "potion": 27.211, "lamp": 5.951, "ring_ruby": 1.153, "bear_hell": 0.384, "dragon": 0.181, "gem_red": 0.082}],
        ["heaven", "Heaven", 530, {"star": 64.922, "globe": 30.053, "orb": 3.464, "bear_angel": 0.839, "crown": 0.674, "bear_gold": 0.049}]],
}


def _extra_cases():
    """Ещё кейсы. Цена = средний выигрыш + 10%."""
    price = {g[0]: g[2] for g in DEFAULTS["gifts"]}
    sets = [("sweet", "Сладости", "lolly cupcake cake bear_snow"), ("magic", "Магия", "potion orb lamp dragon bear_love"),
            ("stones", "Самоцветы", "gem gem_blue gem_green gem_red"), ("style", "Стиль", "ring_emerald ring_ruby ring_frost bear_angel"),
            ("lucky", "Удача", "star cat cup crown"), ("party", "Праздник", "rocket cake ring_love rose heart"),
            ("vip", "VIP", "crown gem_blue bear_hell bear_boss bear_gold"), ("legend", "Легенда", "gem_green dragon ring_shadow gem_red bear_gold")]
    for cid, name, ids in sets:
        w = {k: round(1e5 / price[k] ** 1.4, 4) for k in ids.split()}
        ev = sum(price[k] * v for k, v in w.items()) / sum(w.values())
        DEFAULTS["cases"].append([cid, name, math.ceil(ev * 1.1 / 10) * 10, w])


_extra_cases()


def cfg(k):
    r = q1("SELECT v FROM kv WHERE k=?", k)
    return json.loads(r["v"] if r else json.dumps(DEFAULTS[k]))   # всегда копия


def set_cfg(k, v):
    DB.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (k, json.dumps(v, ensure_ascii=False)))


# ---------- настоящие NFT-подарки из Telegram ----------
# Минимальные цены лотов Fragment в TON на 28–29 октября 2026 (tgsupergift.com)
FLOOR = {k.replace(" ", "").lower(): v for k, v in (x.split(":") for x in (
    "Algorithm Cup:3450,Artisan Brick:85,Astral Shard:147,B-Day Candle:6,Berry Box:10,Big Year:5,Bling Binky:29,"
    "Bonded Ring:45,Bow Tie:7,Bunny Muffin:9,Candy Cane:5,Chill Flame:5,Clover Pin:6,Cookie Heart:6,Crystal Ball:14,"
    "Cupid Charm:25,Desk Calendar:7,Diamond Ring:36,Durov's Cap:470,Durov's Glasses:229,Easter Egg:5,Electric Skull:35,"
    "Eternal Candle:7,Eternal Rose:35,Evil Eye:9,Faith Amulet:7,Fine Pen:9,Flying Broom:14,Fresh Socks:6,Gem Signet:72,"
    "Genie Lamp:40,Ginger Cookie:6,Hanging Star:11,Happy Brownie:5,Heart Locket:1444,Heroic Helmet:199,Hex Pot:7,"
    "Holiday Drink:5,Homemade Cake:6,Hypno Lollipop:5,Ice Cream:5,Input Key:8,Instant Ramen:5,Intelligence Cup:3099,"
    "Ion Gem:85,Ionic Dryer:19,Jack-in-the-Box:6,Jelly Bunny:9,Jester Hat:5,Jingle Bells:11,Jolly Chimp:8,"
    "Joyful Bundle:11,Khabib's Papakha:27,Kissed Frog:59,Liberty Figure:6,Light Sword:7,Lol Pop:5,Loot Bag:141,"
    "Love Candle:12,Love Potion:16,Low Rider:62,Lunar Snake:5,Lush Bouquet:7,Mad Pumpkin:21,Magic Potion:75,"
    "Mighty Arm:150,Mini Oscar:78,Mirage Lamp:5,Money Pot:6,Mood Pack:5,Moon Pendant:7,Mousse Cake:6,"
    "Nail Bracelet:149,Neko Helmet:45,Party Sparkler:6,Perfume Bottle:86,Pet Snake:5,Plush Pepe:7000,Pool Float:5,"
    "Precious Peach:290,Pretty Posy:6,Rare Bird:30,Record Player:13,Restless Jar:6,Sakura Flower:12,Santa Hat:7,"
    "Scared Cat:299,Sharp Tongue:55,Signet Ring:40,Skull Flower:14,Sky Stilettos:20,Sleigh Bell:12,Snake Box:5,"
    "Snoop Cigar:19,Snoop Dogg:6,Snow Globe:7,Snow Mittens:10,Spiced Wine:5,Spring Basket:6,Spy Agaric:7,"
    "Star Notepad:5,Stellar Rocket:6,Surge Board:8,Swag Bag:6,Swiss Watch:65,Tama Gadget:5,Timeless Book:5,"
    "Top Hat:11,Toy Bear:36,Trapped Heart:18,UFC Strike:18,Valentine Box:13,Vice Cream:5,Victory Medal:6,"
    "Vintage Cigar:46,Voodoo Doll:43,Westside Sign:128,Whip Cupcake:5,Winter Wreath:6,Witch Hat:10,Xmas Stocking:5"
).split(","))}


def nft_list():
    r = q1("SELECT v FROM kv WHERE k='nft'")
    return json.loads(r["v"]) if r else {}


def remember(username, uid):
    """Запоминает, какой ID у @юзернейма (Bot API сам по юзернейму человека не ищет)."""
    name = str(username or "").lower()
    if not name:
        return
    with LOCK:
        names = kv("unames", {})
        if names.get(name) != uid:
            set_cfg("unames", {**names, name: uid})
        pending = kv("pending_nft", [])
        if name in pending:
            set_cfg("pending_nft", [x for x in pending if x != name])
            threading.Thread(target=add_source, args=("@" + name,), daemon=True).start()


IMPORT_LOCK = threading.Lock()


def add_source(source):
    """Загружает подарки из @юзернейма, ID или канала. Возвращает (сколько новых, пояснение)."""
    name = str(source).strip().removeprefix("https://t.me/").lstrip("@").strip("/")
    if not name:
        return 0, "Впишите @юзернейм"
    with LOCK:
        target = str(kv("unames", {}).get(name.lower()) or name)
    try:
        with IMPORT_LOCK:
            for attempt in range(3):       # повтор при сбое сети: уже скачанное не грузится заново
                try:
                    count = import_nft(target)
                    break
                except urllib.error.HTTPError:
                    raise
                except OSError:
                    if attempt == 2:
                        raise
                    time.sleep(3)
    except Exception as e:
        why = ""
        if hasattr(e, "read"):
            try:
                why = json.load(e).get("description", "")
            except Exception:
                pass
        print("NFT из", name, "ошибка:", type(e).__name__, why)
        if "chat not found" in why and not name.isdigit():
            with LOCK:
                set_cfg("pending_nft", sorted(set(kv("pending_nft", [])) | {name.lower()}))
            return 0, ("Telegram не находит человека по юзернейму. Я поставил @" + name + " в очередь: подарки добавятся, "
                       "когда он нажмёт /start у бота. Или напишите боту /nft и выберите его из контактов.")
        return 0, "Telegram не отдал подарки: " + (why or "сбой сети, попробуйте ещё раз")
    with LOCK:
        set_cfg("sources", sorted(set(kv("sources", [])) | {name}))
    print("NFT из", name, "загружено:", count)
    return count, f"Новых подарков: {count}" if count else "Новых NFT там нет (или подарки скрыты в профиле)"


# ---------- цены с маркета ----------
MARKET = {}   # коллекция -> минимальная цена лота на Fragment, TON


def collection(key):
    return re.sub(r"-[0-9a-f]{8}$", "", key)


def refresh_market():
    with LOCK:
        names = {collection(k) for k in nft_list()}
    good = 0
    for name in names:
        url = f"https://fragment.com/gifts/{re.sub('[^a-z]', '', name)}?sort=price_asc&filter=sale"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                page = r.read(2_000_000).decode("utf-8", "ignore")
            found = [float(x.replace(",", "")) for x in re.findall(r'icon-ton">\s*([\d,]+(?:\.\d+)?)\s*<', page)]
            found = [x for x in found if 0 < x < 1e7]
            if found:
                MARKET[name] = min(found)
                good += 1
        except Exception as e:
            print("Маркет:", name, type(e).__name__)
        time.sleep(1)
    print(f"Маркет: цены обновлены для {good} из {len(names)} коллекций")


def report_top():
    for c in top_case():
        pepes = sum(k.startswith("nft_plushpepe-") for k in gifts())
        print(f"Топ-кейс «{c[1]}»: цена {c[2]} ₽, призов {len(c[3])}, моделей Пепе загружено {pepes}")


def market_loop():
    with LOCK:
        report_top()
    time.sleep(40)
    while True:
        refresh_market()
        time.sleep(1800)


def anim_load(sticker):
    """Анимация стикера (TGS это сжатый gzip JSON Lottie). Пустая строка, если её нет или не скачалась."""
    if not sticker.get("is_animated"):
        return ""
    try:
        path = tg("getFile", file_id=sticker["file_id"])["file_path"]
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=30) as r:
            raw = gzip.GzipFile(fileobj=r).read(4_000_000)
        json.loads(raw)
    except Exception as e:
        print("Анимация не скачалась:", type(e).__name__)
        return ""
    name = hashlib.sha256(raw).hexdigest()[:24] + ".json"
    UPLOADS.mkdir(parents=True, exist_ok=True)
    (UPLOADS / name).write_bytes(raw)
    return "/u/" + name


def anim_save(found):
    if found:
        with LOCK:
            set_cfg("anims", {**kv("anims", {}), **found})
        print("Анимации подарков:", len(found))


def import_nft(source):
    """Берёт NFT-подарки из профиля (ID) или канала (@имя): картинка модели без фона."""
    source = str(source).strip().removeprefix("https://t.me/")
    if source.isdigit():
        method, args = "getUserGifts", {"user_id": int(source)}
    else:
        method, args = "getChatGifts", {"chat_id": "@" + source.lstrip("@")}
    found, offset = {}, ""
    have = {v[2] for v in nft_list().values()}
    anims, moving = kv("anims", {}), {}
    for _ in range(50):
        page = tg(method, offset=offset, limit=100, **args)
        for owned in page.get("gifts", []):
            if owned.get("type") != "unique":
                continue
            gift = owned["gift"]
            key = gift["base_name"].replace(" ", "").replace("\u2019", "'").lower()
            thumb = gift["model"]["sticker"].get("thumbnail")
            model = str(gift["model"].get("name") or "")
            item = key + "-" + hashlib.sha1(model.encode()).hexdigest()[:8]
            if key not in FLOOR or item in found or not thumb:
                continue
            if "nft_" + item not in anims and "nft_" + item not in moving:
                url = anim_load(gift["model"]["sticker"])
                if url:
                    moving["nft_" + item] = url
            path = tg("getFile", file_id=thumb["file_id"])["file_path"]
            with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=30) as r:
                raw = r.read(1_000_000)
            ext = "png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8") else "webp"
            name = hashlib.sha256(raw).hexdigest()[:24] + "." + ext
            UPLOADS.mkdir(parents=True, exist_ok=True)
            (UPLOADS / name).write_bytes(raw)
            if "/u/" + name not in have:
                have.add("/u/" + name)
                found[item] = [f"{gift['base_name']} · {model}".strip(" ·"), float(FLOOR[key]), "/u/" + name]
        offset = page.get("next_offset")
        if not offset:
            break
    with LOCK:
        set_cfg("nft", {**nft_list(), **found})
    anim_save(moving)
    return len(found)


GIFT_NAMES = {"💝": "Сердечко", "🧸": "Мишка", "🎁": "Подарок", "🌹": "Роза", "🎂": "Торт", "💐": "Букет",
              "🚀": "Ракета", "🍾": "Бутылка", "🏆": "Кубок", "💍": "Колечко", "💎": "Алмаз"}


def import_tg_gifts():
    """Обычные (не NFT) подарки Telegram: картинка и цена в звёздах из официального списка."""
    saved, found = kv("tggifts", {}), {}
    anims, moving = kv("anims", {}), {}
    for gift in tg("getAvailableGifts")["gifts"]:
        sticker = gift["sticker"]
        emoji, thumb = str(sticker.get("emoji") or ""), sticker.get("thumbnail")
        if gift.get("total_count") or emoji not in GIFT_NAMES or not thumb:
            continue                      # только обычные, без лимитированных
        old = saved.get(gift["id"])
        img = old[2] if old else download(thumb["file_id"])
        if "tg_" + gift["id"] not in anims:
            url = anim_load(sticker)
            if url:
                moving["tg_" + gift["id"]] = url
        found[gift["id"]] = [GIFT_NAMES[emoji], gift["star_count"], img]
    if found:
        with LOCK:
            set_cfg("tggifts", found)
    anim_save(moving)
    print("Обычные подарки Telegram:", len(found))


def tg_loop():
    while True:
        try:
            with IMPORT_LOCK:
                import_tg_gifts()
            time.sleep(6 * 3600)
        except Exception as e:
            print("Обычные подарки: ошибка", type(e).__name__)
            time.sleep(60)


def download(file_id):
    """Скачивает картинку из Telegram на диск и возвращает её адрес в приложении."""
    path = tg("getFile", file_id=file_id)["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=30) as r:
        raw = r.read(1_000_000)
    ext = "png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8") else "webp"
    name = hashlib.sha256(raw).hexdigest()[:24] + "." + ext
    UPLOADS.mkdir(parents=True, exist_ok=True)
    (UPLOADS / name).write_bytes(raw)
    return "/u/" + name


MONEY = (5, 7, 10, 15, 20, 30)       # ₽: выпадают деньгами сразу на баланс


def farm_case():
    weights = case_weights(list(MONEY), 10)
    total = sum(weights)
    return ["farm", "Фарм", 10, {f"money_{m}": round(w / total * 1e6, 3) for m, w in zip(MONEY, weights)}]


def top_case():
    """Постоянный кейс с самыми дорогими NFT: все Плюш Пепе и восемь самых дорогих остальных."""
    g = gifts()
    ids = sorted((k for k in g if k.startswith("nft_")), key=lambda k: -g[k]["price"])
    pepe = [k for k in ids if k.startswith("nft_plushpepe-")]
    others = [k for k in ids if k not in pepe]
    if len(others) < 4:
        return []
    cost = max(1, math.floor(g[others[min(7, len(others) - 1)]]["price"] * 2))
    pool = [k for k in ids if g[k]["price"] >= cost / 2]
    weights = case_weights([g[k]["price"] for k in pool], cost)
    total = sum(weights)
    name = "Плюш Пепе" if any(k in pool for k in pepe) else "Топ"
    return [["top", name, cost, {k: round(w / total * 1e6, 4) or 0.0001 for k, w in zip(pool, weights)}]]


def cheap_cases():
    """Дешёвые кейсы из обычных подарков. Цена задаётся в звёздах."""
    g, star, out = gifts(), rates()["star"], []
    for n, (title, stars) in enumerate((("Мини", 20), ("Сердечко", 35), ("Мишка", 50))):
        cost = max(1, round(stars * star))
        pool = [k for k in g if k.startswith("tg_") and cost / 2 <= g[k]["price"] <= cost * 3]
        if len(pool) >= 2:
            weights = case_weights([g[k]["price"] for k in pool], cost)
            total = sum(weights)
            out.append([f"tg{n}", title, cost, {k: round(w / total * 1e6, 3) for k, w in zip(pool, weights)}])
    return out


def cases():
    """Свои кейсы из конструктора + стандартные (их можно выключить)."""
    r = q1("SELECT v FROM kv WHERE k='mycases'")
    mine = json.loads(r["v"]) if r else []
    base = [farm_case()] + cheap_cases() + auto_cases() + top_case() if kv("auto_cases", True) or not mine else []
    own, hidden = {c[0]: c for c in mine}, set(kv("hidden_cases", []))
    ids = {c[0] for c in base}
    # изменённый стандартный кейс остаётся на своём месте
    return [own.get(c[0], c) for c in base if c[0] not in hidden] + [c for c in mine if c[0] not in ids]


def kv(k, default):
    r = q1("SELECT v FROM kv WHERE k=?", k)
    return json.loads(r["v"]) if r else default


def case_weights(prices, cost):
    """Веса выпадения: в среднем возвращается 90% цены, дороже двух цен кейса выпадает редко."""
    def weights(k):
        return [(p / cost) ** -k * (0.3 if p > 2 * cost else 1) for p in prices]
    lo, hi = -10.0, 30.0
    for _ in range(50):
        mid = (lo + hi) / 2
        w = weights(mid)
        if sum(p * x for p, x in zip(prices, w)) / sum(w) > 0.9 * cost:
            lo = mid
        else:
            hi = mid
    return weights(hi)


def auto_cases():
    """Кейсы из NFT: самый дешёвый приз это половина цены кейса, самый дорогой не больше трёх цен."""
    g = gifts()
    ids = sorted((k for k in g if k.startswith("nft_")), key=lambda k: g[k]["price"])
    if len(ids) < 4:
        return cfg("cases")
    found = []
    for low in ids:
        cost = max(1, math.floor(g[low]["price"] * 2))
        pool = [k for k in ids if cost / 2 <= g[k]["price"] <= cost * 3]
        if (len(pool) >= 3 and g[pool[-1]]["price"] >= cost * 2
                and (not found or cost >= found[-1][0] * 1.15)):
            found.append((cost, pool))
    if not found:
        return cfg("cases")
    names = ["Старт", "Новичок", "Удача", "Стиль", "Коллекция", "Премиум", "Алмаз", "Элита", "Легенда"]
    count = min(len(names), len(found))
    picked = [found[round((len(found) - 1) * i / max(1, count - 1))] for i in range(count)]
    out = []
    for n, (cost, pool) in enumerate(picked):
        weights = case_weights([g[k]["price"] for k in pool], cost)
        total = sum(weights)
        out.append([f"nft{n}", names[n], cost, {k: round(w / total * 1e6, 3) for k, w in zip(pool, weights)}])
    return out


def gifts():
    nft, ton = nft_list(), rates()["gram"]
    out = {g[0]: {"id": g[0], "name": g[1], "price": g[2], "icon": g[3], "color": g[4],
                  "img": g[5] or (f"gifts/{g[0]}.svg" if (ROOT / "static" / "gifts" / f"{g[0]}.svg").exists() else ""),
                  "hidden": len(nft) >= 4}       # старые предметы остаются только в инвентаре
           for g in cfg("gifts")}
    for key, (name, price_ton, img) in nft.items():
        out["nft_" + key] = {"id": "nft_" + key, "name": name, "price": round(MARKET.get(collection(key), price_ton) * ton), "icon": "🎁",
                             "color": "#ff8a00", "img": img, "hidden": False}
    for gid, (name, stars, img) in kv("tggifts", {}).items():
        out["tg_" + gid] = {"id": "tg_" + gid, "name": name, "price": round(stars * rates()["star"]), "icon": "🎁",
                            "color": "#ff5c8a", "img": img, "hidden": False}
    for m in MONEY:
        out[f"money_{m}"] = {"id": f"money_{m}", "name": f"{m} ₽", "price": m, "icon": "💰", "color": "#3ddc84",
                             "img": "gifts/money.svg", "hidden": True}
    for gid, url in kv("anims", {}).items():
        if gid in out:
            out[gid]["anim"] = url
    for gid, change in kv("itemfx", {}).items():
        if "img" in change and gid in out:
            out[gid].pop("anim", None)          # своя картинка из конструктора важнее анимации
        if gid in out:
            out[gid].update(change)
    return out


def in_cur(rub, cur):
    """Цена в рублях -> копейки выбранной валюты."""
    return int(round(rub * 100 / rates()[cur]))


LIVE = {"gram": None, "usd": None}


def rates():
    """Сколько рублей стоит одна единица каждой валюты."""
    gram = LIVE["gram"] if cfg("auto_rate") and LIVE["gram"] else cfg("gram_rate")
    return {"rub": 1, "gram": gram, "usd": LIVE["usd"] or 80, "star": cfg("star_rate")}


def rate_loop():
    url = "https://api.coingecko.com/api/v3/simple/price?ids=the-open-network&vs_currencies=rub,usd"
    while True:
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "subup"}), timeout=20) as r:
                t = json.load(r)["the-open-network"]
            v, usd = float(t["rub"]), float(t["usd"])
            if 0 < v < 1e7:
                LIVE["gram"], LIVE["usd"] = v, v / usd
        except Exception as e:
            print("Курс:", type(e).__name__)
        time.sleep(300)



# ---------- пользователи ----------
def touch(uid, name):
    DB.execute("INSERT OR IGNORE INTO users(id,name,rub,gram) VALUES(?,?,?,?)", (uid, name, 500, 0))          # новичкам 5 ₽
    DB.execute("UPDATE users SET name=? WHERE id=?", (name, uid))
    return q1("SELECT * FROM users WHERE id=?", uid)


def me(u):
    r = q1("SELECT * FROM users WHERE id=?", u["id"])
    inv = [{"id": x["id"], "gift": x["gift"]} for x in q("SELECT * FROM inv WHERE uid=? ORDER BY id DESC", u["id"])]
    return {"id": r["id"], "name": r["name"], **{c: r["rub"] / 100 / v for c, v in rates().items()},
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
    case = next((c for c in cases() if c[0] == p.get("case")), None)
    if not case:
        raise Err("Нет такого кейса")
    cur, n = check_cur(p.get("cur")), int(p.get("count", 1))
    if not 1 <= n <= 6:
        raise Err("Можно открыть от 1 до 6")
    g = gifts()
    pool = [(k, w) for k, w in case[3].items() if k in g and w > 0]
    if not pool:
        raise Err("Кейс пуст")
    take(u["id"], cur, in_cur(case[2], cur) * n)
    won = []
    for win in RNG.choices([k for k, _ in pool], [w for _, w in pool], k=n):
        if win.startswith("money_"):
            add(u["id"], cur, in_cur(g[win]["price"], cur))
            item = None
        else:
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


def sell_all(u, p):
    g = gifts()
    rows = [r for r in q("SELECT * FROM inv WHERE uid=?", u["id"]) if r["gift"] in g]
    if not rows:
        raise Err("Инвентарь пуст")
    total = sum(g[r["gift"]]["price"] for r in rows)
    for r in rows:
        DB.execute("DELETE FROM inv WHERE id=?", (r["id"],))
    DB.execute("UPDATE users SET rub=rub+? WHERE id=?", (int(round(total * 100)), u["id"]))
    cur = check_cur(p.get("cur"))
    return {"count": len(rows), "amount": total / rates()[cur], "cur": cur}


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
    value = int(b["bet"] * mult)
    b["win"] = value / 100
    if b.get("gift"):
        # самый дорогой подарок, до которого дорос множитель; остаток и всё, что не дотянуло, деньгами
        g = gifts()
        reached = [(v["price"], k) for k, v in g.items() if not v["hidden"] and b["bet"] < v["price"] * 100 <= value]
        if reached:
            price, b["prize"] = max(reached)
            DB.execute("INSERT INTO inv(uid,gift) VALUES(?,?)", (uid, b["prize"]))
            value -= price * 100
    add(uid, b["cur"], value)
    log(uid, f"Ракета: выплата на x{mult}" + (f", подарок «{gifts()[b['prize']]['name']}»" if b.get("prize") else "")
        + f" · баланс {balance(uid) / 100:g} ₽")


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
    auto = float(p.get("auto") or 0)
    auto = math.floor(auto * 100) / 100 if 1.01 <= auto <= 1000 else 0
    gift = None
    if p.get("item"):
        g = gifts()
        r = q1("SELECT * FROM inv WHERE id=? AND uid=?", p.get("item"), u["id"])
        if not r or r["gift"] not in g:
            raise Err("Выберите свой подарок")
        gift, bet, cur = r["gift"], int(g[r["gift"]]["price"] * 100), "rub"
        DB.execute("DELETE FROM inv WHERE id=?", (r["id"],))
    else:
        bet, cur = cents(p.get("bet")), check_cur(p.get("cur"))
        take(u["id"], cur, bet)
    CRASH["bets"][u["id"]] = {"name": u["name"], "bet": bet, "cur": cur, "auto": auto, "x": 0, "win": 0,
                              "gift": gift, "prize": None}
    return {}


def crash_cash(u, p):
    b = CRASH["bets"].get(u["id"])
    m = crash_mult(time.time()) if CRASH["state"] == "fly" else 0
    if not m or not b or b["x"] or m >= CRASH["point"]:
        raise Err("Поздно или нет ставки")
    crash_pay(u["id"], min(m, b["auto"]) if b["auto"] else m)
    return {"x": b["x"], "win": b["win"], "prize": b.get("prize")}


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
    return {"drops": DROPS, "online": sum(1 for t in SEEN.values() if now - t < 300), "me": me(u), "gifts": g, "cases": cases(), "buttons": kv("buttons", []), "ui": kv("ui", {}), "rates": rates(),
            "jump": jump_view(JUMP[u["id"]]) if u["id"] in JUMP else None,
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
    try:
        nick = {"name": "@" + bot_username(), "amount": NICK_REWARD / 100, "done": kv(f"nick:{u['id']}", "") == str(today())}
    except Exception:
        nick = None
    return {"nick": nick, "tasks": [{**dict(t), "amount": t["amount"] / 100, "status": done.get(t["id"])}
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


# ---------- ежедневная награда за юзернейм бота в имени ----------
BOT = {"username": ""}
NICK_REWARD = 1000          # копейки: 10 ₽ в день


def bot_username():
    if not BOT["username"]:
        BOT["username"] = tg("getMe")["username"]
    return BOT["username"]



def nick_ok(uid):
    """Есть ли сейчас юз бота в имени или фамилии человека. Идёт вне общего замка."""
    try:
        chat, name = tg("getChat", chat_id=uid), bot_username()
    except Exception:
        raise Err("Не удалось проверить имя: нажмите /start у бота и попробуйте снова")
    full = f"{chat.get('first_name', '')} {chat.get('last_name', '')}"
    return name.lower() in full.lower()


def nick_pay(uid):
    if kv(f"nick:{uid}", "") == str(today()):
        return False
    set_cfg(f"nick:{uid}", str(today()))
    add(uid, "rub", NICK_REWARD)
    return True


def nick_claim(u, p):
    if not p.get("_nick"):
        raise Err("Добавьте юз бота в своё имя в Telegram и проверьте снова")
    if not nick_pay(u["id"]):
        raise Err("Сегодня награда уже получена")
    return {"amount": NICK_REWARD / 100}


def nick_loop():
    """Раз в час начисляет награду всем, у кого юз бота всё ещё в имени."""
    while True:
        with LOCK:
            users = [r["id"] for r in q("SELECT id FROM users WHERE banned=0")]
        for uid in users:
            try:
                with LOCK:
                    paid = kv(f"nick:{uid}", "") == str(today())
                if not paid and nick_ok(uid):
                    with LOCK:
                        nick_pay(uid)
            except Exception:
                pass
            time.sleep(0.2)
        time.sleep(3600)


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
    """Ставка — свой подарок или сумма с баланса."""
    g = gifts()
    target = p.get("target")
    if target not in g:
        raise Err("Выберите цель")
    r, value, amount = None, 0, 0
    if p.get("item"):
        r = q1("SELECT * FROM inv WHERE id=? AND uid=?", p.get("item"), u["id"])
        if not r or r["gift"] not in g:
            raise Err("Выберите свой подарок")
        value = g[r["gift"]]["price"]
    if p.get("amount") or not r:          # деньги можно поставить отдельно или добавить к подарку
        cur, amount = check_cur(p.get("cur")), cents(p.get("amount"))
        value += amount / 100 * rates()[cur]
    if g[target]["price"] <= value:
        raise Err("Цель должна быть дороже ставки")
    chance = min(0.8, 0.95 * value / g[target]["price"])
    if amount:
        take(u["id"], cur, amount)
    if r:
        DB.execute("DELETE FROM inv WHERE id=?", (r["id"],))
    roll = RNG.random()
    if roll < chance:
        DB.execute("INSERT INTO inv(uid,gift) VALUES(?,?)", (u["id"], target))
    return {"win": roll < chance, "roll": roll, "chance": chance, "target": target}


# ---------- прыжки по островам ----------
JUMP = {}
JUMP_LEVELS, JUMP_MAX = {"easy": 0.9, "mid": 0.8, "hard": 0.65}, 15   # шанс долететь и число островов


def jump_mult(k, level):
    return round(0.97 / JUMP_LEVELS[level] ** k, 2) if k else 1.0


def jump_view(g, **extra):
    return {"step": g["step"], "bet": g["bet"] / 100, "cur": g["cur"], "mult": jump_mult(g["step"], g["level"]), "level": g["level"],
            "mults": [jump_mult(k, g["level"]) for k in range(1, JUMP_MAX + 1)], **extra}


def jump_start(u, p):
    if u["id"] in JUMP:
        raise Err("Игра уже идёт")
    bet, cur = cents(p.get("bet")), check_cur(p.get("cur"))
    level = p.get("level", "mid")
    if level not in JUMP_LEVELS:
        raise Err("Неизвестная сложность")
    take(u["id"], cur, bet)
    JUMP[u["id"]] = {"bet": bet, "cur": cur, "step": 0, "level": level}
    return jump_view(JUMP[u["id"]])


def jump_finish(uid):
    g = JUMP.pop(uid)
    win = int(g["bet"] * jump_mult(g["step"], g["level"]))
    add(uid, g["cur"], win)
    return jump_view(g, over=True, win=win / 100)


def jump_go(u, p):
    g = JUMP.get(u["id"])
    if not g:
        raise Err("Начните игру")
    if RNG.random() >= JUMP_LEVELS[g["level"]]:
        JUMP.pop(u["id"])
        return jump_view(g, over=True, fell=True, win=0)
    g["step"] += 1
    return jump_finish(u["id"]) if g["step"] == JUMP_MAX else jump_view(g)


def jump_cash(u, p):
    if u["id"] not in JUMP or not JUMP[u["id"]]["step"]:
        raise Err("Сделайте хотя бы один прыжок")
    return jump_finish(u["id"])


# ---------- свои картинки ----------
def store_image(data_url):
    try:
        raw = base64.b64decode(str(data_url).split(",", 1)[1], validate=True)
    except Exception:
        raise Err("Не удалось прочитать файл")
    ext = ("png" if raw.startswith(b"\x89PNG") else "jpg" if raw.startswith(b"\xff\xd8\xff")
           else "webp" if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP" else None)
    if not ext or len(raw) > 1_000_000:
        raise Err("Нужна картинка PNG, JPG или WEBP до 1 МБ")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(raw).hexdigest()[:24] + "." + ext
    (UPLOADS / name).write_bytes(raw)
    return "/u/" + name


def save_image(gift_id, data_url):
    gl = cfg("gifts")
    g = next((x for x in gl if x[0] == gift_id), None)
    if not g:
        raise Err("Нет такого подарка")
    g[5] = store_image(data_url)
    set_cfg("gifts", gl)


# ---------- конструктор ----------
TABS = ("games", "cases", "tasks", "bonus", "profile", "upgrade", "jump", "crash", "mines")


def save_ui(p):
    """Оформление и бот: сохраняются только известные поля."""
    ui, new = kv("ui", {}), p.get("ui") or {}
    text = lambda v, n: str(v or "").strip()[:n]
    for k, n in (("brand", 16), ("banner", 200), ("start_text", 1000), ("play_text", 40)):
        if k in new:
            ui[k] = text(new[k], n)
    for k in ("c1", "c2", "bg"):
        if k in new and re.fullmatch(r"#[0-9a-fA-F]{6}", str(new[k])):
            ui[k] = new[k]
    for group, ids in (("tabs", ("games", "cases", "tasks", "bonus")), ("games", ("upgrade", "jump", "crash", "mines"))):
        for key, val in (new.get(group) or {}).items():
            if key in ids:
                item = ui.setdefault(group, {}).setdefault(key, {})
                item["name"], item["on"] = text(val.get("name"), 16), bool(val.get("on"))
                if val.get("image"):
                    item["img"] = store_image(val["image"])
    if new.get("banner_image"):
        ui["banner_img"] = store_image(new["banner_image"])
    if new.get("banner_clear"):
        ui.pop("banner_img", None)
    if "commands" in new:
        commands = {}
        for name, reply in list((new["commands"] or {}).items())[:30]:
            name = "/" + str(name).strip().lstrip("/").lower()
            if re.fullmatch(r"/[a-zа-яё0-9_]{1,30}", name) and text(reply, 1000):
                commands[name] = text(reply, 1000)
        ui["commands"] = commands
    set_cfg("ui", ui)


def constructor(act, p):
    if act == "case_save":
        mine, g = kv("mycases", []), gifts()
        name, price = str(p.get("name") or "").strip()[:30], float(p.get("price") or 0)
        pool = {k: float(w) for k, w in (p.get("pool") or {}).items() if k in g and 0 < float(w) < 1e9}
        if not name or not 0 < price < 1e9:
            raise Err("Укажите название и цену")
        if not pool:
            raise Err("Добавьте в кейс хотя бы один предмет")
        cid = p.get("id") if any(c[0] == p.get("id") for c in cases() + mine) else f"my{int(time.time() * 1000)}"
        old = next((c for c in mine if c[0] == cid), None)
        img = store_image(p["image"]) if p.get("image") else (old[4] if old and len(old) > 4 else "")
        case = [cid, name, price, pool, img]
        set_cfg("mycases", [case if c[0] == cid else c for c in mine] if old else mine + [case])
    elif act == "ui_save":
        save_ui(p)
    elif act == "ui_reset":
        DB.execute("DELETE FROM kv WHERE k='ui'")
    elif act == "case_del":
        set_cfg("mycases", [c for c in kv("mycases", []) if c[0] != p.get("id")])
        set_cfg("hidden_cases", sorted(set(kv("hidden_cases", [])) | {str(p.get("id"))}))
    elif act == "item_save":
        gid = p.get("id")
        if gid not in gifts():
            raise Err("Нет такого подарка")
        fx = kv("itemfx", {})
        item = fx.setdefault(gid, {})
        if str(p.get("name") or "").strip():
            item["name"] = str(p["name"]).strip()[:40]
        if p.get("price") not in (None, ""):
            price = float(p["price"])
            if not 1 <= price < 1e9:
                raise Err("Неверная цена")
            item["price"] = price
        if p.get("image"):
            item["img"] = store_image(p["image"])
        set_cfg("itemfx", fx)
    elif act == "auto_cases":
        set_cfg("auto_cases", bool(p.get("on")))
    elif act == "btn_save":
        label, kind = str(p.get("label") or "").strip()[:30], p.get("type")
        value, place = str(p.get("value") or "").strip()[:200], p.get("place")
        if not label or place not in ("games", "cases", "tasks", "bonus", "profile"):
            raise Err("Укажите название и место кнопки")
        ok = {"link": value.startswith("https://"), "tab": value in TABS,
              "case": any(c[0] == value for c in cases()), "promo": bool(value), "text": bool(value)}.get(kind)
        if not ok:
            raise Err("Проверьте значение кнопки (ссылка начинается с https://)")
        buttons = kv("buttons", [])
        if len(buttons) >= 20:
            raise Err("Не больше 20 кнопок")
        set_cfg("buttons", buttons + [{"id": int(time.time() * 1000), "label": label, "type": kind,
                                       "value": value, "place": place}])
    elif act == "btn_del":
        set_cfg("buttons", [b for b in kv("buttons", []) if b["id"] != p.get("id")])
    else:
        return False
    return True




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
    elif act == "logs":
        if not str(p.get("uid") or "").strip().isdigit():
            raise Err("Сначала выберите игрока или впишите его ID")
        return {"logs": [dict(r) for r in q("SELECT t, text FROM logs WHERE uid=? ORDER BY id DESC LIMIT 200", int(p["uid"]))]}
    elif act in ("give", "ban"):
        if not str(p.get("uid") or "").strip().isdigit():
            raise Err("Сначала выберите игрока в списке или впишите его ID")
        if act == "give" and not str(p.get("amount") or "").strip():
            raise Err("Впишите сумму")
        uid = int(p["uid"])
        if not q1("SELECT 1 FROM users WHERE id=?", uid):
            raise Err("Игрок не найден (он должен хоть раз открыть приложение)")
        if act == "ban":
            DB.execute("UPDATE users SET banned=1-banned WHERE id=?", (uid,))
            log(uid, "Админ: бан или разбан")
        else:
            cur, v = check_cur(p["cur"]), float(p["amount"])
            amount = cents(abs(v)) * (1 if v > 0 else -1)
            DB.execute("UPDATE users SET rub=max(0,rub+?) WHERE id=?", (to_rub(cur, amount), uid))
            log(uid, f"Админ изменил баланс: {v:+g} {cur} · баланс {balance(uid) / 100:g} ₽")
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
    elif not constructor(act, p) and not admin_extra(act, p) and act != "get":
        raise Err("Неизвестное действие")
    return {"advent": cfg("advent"), "mycases": kv("mycases", []), "allcases": cases(),
            "auto_cases": kv("auto_cases", True), "buttons": kv("buttons", []), "ui": kv("ui", {}),
            "tasks": [{**dict(t), "amount": t["amount"] / 100} for t in q("SELECT * FROM tasks ORDER BY id DESC")],
            "pending": [dict(r) for r in q("SELECT d.task, d.uid, d.note, t.title, u.name FROM task_done d "
                        "JOIN tasks t ON t.id=d.task JOIN users u ON u.id=d.uid WHERE d.status='pending' LIMIT 100")],
            "promos": [{**dict(r), "amount": r["amount"] / 100} for r in q("SELECT * FROM promo")],
            "users": [{**dict(r), "rub": r["rub"] / 100, "gram": r["gram"] / 100, "star": r["star"] / 100}
                      for r in q("SELECT * FROM users ORDER BY rowid DESC LIMIT 2000")],
            "total": q1("SELECT count(*) c FROM users")["c"],
            "rate": cfg("gram_rate"), "star_rate": cfg("star_rate"), "auto_rate": cfg("auto_rate"),
            "live_rate": LIVE["gram"], "bots": cfg("bots"), "gifts": cfg("gifts"), "cases": cfg("cases")}


API = {"nick_claim": nick_claim, "upgrade": upgrade, "bonus": bonus, "advent_open": advent_open, "tasks": tasks_list, "task_claim": task_claim,
       "state": state, "jump_start": jump_start, "jump_go": jump_go, "jump_cash": jump_cash, "open": open_case, "sell": sell, "sell_all": sell_all,
       "mines_start": mines_start, "mines_open": mines_open, "mines_cash": mines_cash,
       "hilo_start": hilo_start, "hilo_guess": hilo_guess, "hilo_cash": hilo_cash,
       "crash": crash_state, "crash_bet": crash_bet, "crash_cash": crash_cash,
       "roulette": rou_state, "roulette_bet": rou_bet,
       "promo": lambda u, p: redeem(u["id"], p.get("code")), "admin": admin}


# ---------- логи действий игроков ----------
def log(uid, text):
    DB.execute("INSERT INTO logs(uid,t,text) VALUES(?,?,?)", (uid, int(time.time()), text[:300]))


def balance(uid):
    r = q1("SELECT rub FROM users WHERE id=?", uid)
    return r["rub"] if r else 0


def describe(name, p, res):
    """Что сделал игрок, человеческими словами. None: действие не записывается."""
    def gift(key):
        return gifts().get(key, {}).get("name", key)
    if name == "open":
        case = next((c[1] for c in cases() if c[0] == p.get("case")), p.get("case"))
        return f"Кейс «{case}» ×{len(res['won'])}: " + ", ".join(gift(w["gift"]) for w in res["won"])
    if name == "upgrade":
        money = f"{p.get('amount')} {p.get('cur')}" if p.get("amount") else ""
        stake = " + ".join(x for x in ("подарок" if p.get("item") else "", money) if x)
        return f"Апгрейд ({stake}) на «{gift(res['target'])}»: {'успех' if res['win'] else 'проигрыш'}"
    if name == "crash_bet":
        return "Ракета: ставка подарком" if p.get("item") else f"Ракета: ставка {p.get('bet')} {p.get('cur')}"
    if name == "crash_cash":
        return f"Ракета: забрал на x{res['x']}"
    if name == "jump_start":
        return f"Прыжки: ставка {p.get('bet')} {p.get('cur')}"
    if name == "jump_go":
        return "Прыжки: упал" if res.get("fell") else f"Прыжки: остров {res['step']}, x{res['mult']}"
    if name == "jump_cash":
        return f"Прыжки: забрал на x{res['mult']}"
    if name == "mines_start":
        return f"Мины: ставка {p.get('bet')} {p.get('cur')}, мин {p.get('mines')}"
    if name == "mines_open":
        return "Мины: взрыв" if res.get("boom") is not None else "Мины: открыл клетку"
    return {"mines_cash": "Мины: забрал выигрыш", "sell": "Продал подарок", "sell_all": "Продал все подарки",
            "promo": f"Промокод {str(p.get('code'))[:30]}", "advent_open": "Бонус дня",
            "task_claim": "Выполнил задание", "nick_claim": "Награда за юз в имени"}.get(name)


def call(name, uid, uname, params):
    """Один запрос = одна транзакция под общим замком."""
    if name == "admin" and params.get("act") == "nft_import":
        if uid not in ADMINS:
            raise Err("Нет доступа")
        count, note = add_source(params.get("source"))     # сеть — вне замка
        if not count:
            raise Err(note)
        threading.Thread(target=refresh_market, daemon=True).start()
        params = {"act": "get"}
    if name == "nick_claim":
        params = {"_nick": nick_ok(uid)}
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
            before = balance(uid)
            res = API[name](u, params)
            text = describe(name, params, res)
            if text:
                delta = balance(uid) - before
                log(uid, text + (f" · {delta / 100:+g} ₽" if delta else "") + f" · баланс {balance(uid) / 100:g} ₽")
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

    def end_headers(self):
        if self.path.split("?")[0] in ("/", "/index.html"):
            self.send_header("Cache-Control", "no-store")      # иначе телефон показывает старую версию
        super().end_headers()

    def do_GET(self):
        m = re.fullmatch(r"/u/([0-9a-f]{24}\.(png|jpg|webp|json))", self.path)
        if not m:
            return super().do_GET()
        f = UPLOADS / m.group(1)
        if not f.exists():
            return self.send_error(404)
        body = f.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "application/json" if m.group(2) == "json" else "image/" + m.group(2).replace("jpg", "jpeg"))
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
                init = self.headers.get("X-Init-Data", "")
                uid, name = check_init_data(init)
                remember(json.loads(dict(urllib.parse.parse_qsl(init))["user"]).get("username"), uid)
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
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError:
            if attempt == 2 or method == "sendMessage":
                raise
            time.sleep(2)


START_TEXT = ("🎁 Добро пожаловать в SubUP!\n\n"
              "Открывай кейсы, улучшай подарки и лови иксы в ракете, минах и прыжках.\n\n"
              "💰 Баланс игровой: пополнения и вывода нет.\n"
              "👇 Жми «Играть»!")


def bot_reply(uid, name, text):
    cmd, *args = text.split() or [""]
    with LOCK:
        touch(uid, name)
        try:
            ui = kv("ui", {})
            if cmd.lower() in ui.get("commands", {}):
                return ui["commands"][cmd.lower()]
            if cmd == "/start":
                return ui.get("start_text") or START_TEXT
            if cmd == "/id":
                return f"Ваш ID: {uid}"
            if cmd == "/promo" and len(args) == 1:
                r = call("promo", uid, name, {"code": args[0]})
                return f"✅ Начислено {r['amount']:g} {dict(rub='₽', gram='GRAM', usd='$', star='⭐')[r['cur']]}"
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


def load_sources():
    env = os.getenv("NFT_SOURCES", "").replace(" ", "").split(",")
    with LOCK:
        saved = kv("sources", [])
    for source in dict.fromkeys(x.lstrip("@") for x in [*env, *saved] if x):
        add_source(source)


def sources_loop():
    while True:
        load_sources()
        time.sleep(6 * 3600)


def app_url():
    version = hashlib.sha256((ROOT / "static" / "index.html").read_bytes()).hexdigest()[:8]
    return f"{WEBAPP_URL.rstrip('/')}/?v={version}"


def set_menu_button():
    """Кнопка «Играть» рядом с полем ввода."""
    try:
        tg("setChatMenuButton", menu_button={"type": "web_app", "text": "Играть", "web_app": {"url": app_url()}})
        print("Кнопка меню установлена")
    except Exception as e:
        print("Кнопка меню:", type(e).__name__)


def import_and_reply(chat_id, source):
    """Загрузка идёт долго, поэтому в отдельном потоке: бот продолжает отвечать на команды."""
    try:
        tg("sendMessage", chat_id=chat_id, reply_markup=PICK_KEYBOARD,
           text="⏳ Загружаю подарки, это может занять пару минут…")
    except Exception as e:
        print("Бот:", type(e).__name__)
    note = add_source(source)[1]
    try:
        tg("sendMessage", chat_id=chat_id, text=note, reply_markup=PICK_KEYBOARD)
    except Exception as e:
        print("Бот:", type(e).__name__)


PICK_KEYBOARD = {"resize_keyboard": True, "is_persistent": True, "keyboard": [[{
    "text": "👤 Выбрать человека",
    "request_users": {"request_id": 1, "max_quantity": 1, "request_username": True}}]]}


def set_commands():
    """Подсказка команд в чате: /nft видят только админы."""
    start = {"command": "start", "description": "Открыть казино"}
    nft = {"command": "nft", "description": "Добавить NFT-подарки человека"}
    try:
        tg("setMyCommands", commands=[start])
    except Exception as e:
        print("Команды:", type(e).__name__)
    for admin_id in ADMINS:
        try:
            tg("setMyCommands", commands=[start, nft], scope={"type": "chat", "chat_id": admin_id})
        except Exception as e:      # админ ещё не писал боту
            print("Команды админа:", type(e).__name__)


def bot_loop():
    set_commands()
    offset = 0
    while True:
        try:
            for up in tg("getUpdates", offset=offset, timeout=30):
                offset = up["update_id"] + 1
                m = up.get("message")
                if not m or m["chat"]["type"] != "private":
                    continue
                sender = m["from"]["id"]
                remember(m["from"].get("username"), sender)
                if "users_shared" in m and sender in ADMINS:
                    for person in m["users_shared"]["users"]:
                        remember(person.get("username"), person["user_id"])
                        threading.Thread(target=import_and_reply, args=(sender, str(person["user_id"])),
                                         daemon=True).start()
                    continue
                if "text" not in m:
                    continue
                if m["text"].split()[0].split("@")[0] == "/nft" and sender in ADMINS:
                    args = m["text"].split()[1:]
                    if args:
                        threading.Thread(target=import_and_reply, args=(sender, args[0]), daemon=True).start()
                    else:
                        tg("sendMessage", chat_id=sender, reply_markup=PICK_KEYBOARD,
                           text="Нажмите кнопку «👤 Выбрать человека» внизу, под полем ввода.\n"
                                "Или напишите: /nft @юзернейм")
                    continue
                extra = {}
                if WEBAPP_URL and m["text"].startswith("/start"):
                    extra["reply_markup"] = {"inline_keyboard": [[{"text": kv("ui", {}).get("play_text") or "🎮 Играть", "web_app": {"url": app_url()}}]]}
                tg("sendMessage", chat_id=m["chat"]["id"],
                   text=bot_reply(m["from"]["id"], m["from"].get("first_name", "Игрок")[:32], m["text"]), **extra)
                if m["text"].startswith("/start") and sender in ADMINS:
                    tg("sendMessage", chat_id=sender, reply_markup=PICK_KEYBOARD,
                       text="Админ: чтобы добавить NFT-подарки человека, нажмите «👤 Выбрать человека» внизу.")
        except Exception as e:
            print("Бот:", type(e).__name__)
            time.sleep(3)


if __name__ == "__main__":
    threading.Thread(target=game_loop, daemon=True).start()
    threading.Thread(target=rate_loop, daemon=True).start()
    if TOKEN:
        if WEBAPP_URL:
            threading.Thread(target=set_menu_button, daemon=True).start()
        threading.Thread(target=sources_loop, daemon=True).start()
        threading.Thread(target=market_loop, daemon=True).start()
        threading.Thread(target=tg_loop, daemon=True).start()
        threading.Thread(target=nick_loop, daemon=True).start()
        threading.Thread(target=bot_loop, daemon=True).start()
    host = "127.0.0.1" if DEV else os.getenv("HOST", "0.0.0.0")
    print(f"Запущено: http://{host}:{PORT}  админы: {sorted(ADMINS) or 'не заданы'}")
    ThreadingHTTPServer((host, PORT), Handler).serve_forever()
