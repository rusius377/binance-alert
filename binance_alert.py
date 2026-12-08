"""
바이낸스 공지 → 텔레그램 알림 봇

가격에 영향을 줄 수 있는 공지(상장폐지, 신규상장, 주식분할/역분할, 배당,
컨트랙트 조정, 토큰 스왑, 모니터링 태그 등)를 골라 텔레그램으로 보냅니다.
표준 라이브러리만 사용하므로 별도 설치가 필요 없습니다 (Python 3.8+).

사용법:
  python binance_alert.py --get-chat-id   # 봇에게 메시지를 보낸 뒤 chat_id 확인
  python binance_alert.py --test          # 텔레그램 테스트 메시지 전송
  python binance_alert.py --dry-run       # 지금 공지 중 걸러지는 것만 출력 (전송 안 함)
  python binance_alert.py --send-recent 3 # 최근 매칭 공지 3개를 실제로 전송해 보기
  python binance_alert.py                 # 상시 감시 (기본 60초 간격)
"""

import argparse
import functools
import math
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "seen_ids.json"
REMINDERS_PATH = BASE_DIR / "reminders.json"

LIST_URL = (
    "https://www.binance.com/bapi/composite/v1/public/cms/article/list/query"
    "?type=1&pageNo=1&pageSize={size}"
)
DETAIL_URL = "https://www.binance.com/en/support/announcement/detail/{code}"
KST = timezone(timedelta(hours=9))

# 바이낸스 공지 카테고리 ID
CAT_NEW_LISTING = 48   # New Cryptocurrency Listing
CAT_LATEST_NEWS = 49   # Latest Binance News
CAT_MAINTENANCE = 157  # Maintenance Updates (토큰 스왑/리브랜딩 등)
CAT_DELISTING = 161    # Delisting

# 분류 규칙: (키, 라벨, 정규식 목록). 위에서부터 먼저 맞는 것으로 분류됩니다.
RULES = [
    ("delisting", "🚨 상장폐지", [
        r"\bdelist", r"\bremov(e|al)\b.*\b(pair|token|asset|contract)",
        r"will remove", r"cease (trading|support)", r"discontinu",
    ]),
    ("monitoring", "⚠️ 모니터링 태그", [
        r"monitoring tag", r"\bvote to delist",
    ]),
    ("split", "✂️ 주식분할/역분할", [
        r"reverse (stock |share )?split", r"stock split", r"share split",
        r"\bsplit\b", r"redenominat", r"share consolidation",
    ]),
    ("contract", "📐 컨트랙트/토큰 조정", [
        r"contract size", r"token swap", r"contract swap", r"token merge", r"rebrand",
        r"\bmigration\b", r"\bmerger\b", r"spin[- ]?off", r"ticker change",
        r"symbol change", r"name change",
    ]),
    ("dividend", "💵 배당", [
        r"dividend",
    ]),
    ("listing", "🆕 신규상장", [
        r"will list\b", r"will add\b", r"\blisting\b", r"new stocks",
        r"will launch .*perpetual", r"launchpool", r"hodler airdrops",
        r"seed tag", r"binance alpha",
    ]),
]

DEFAULT_CONFIG = {
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "poll_interval_sec": 60,
    # 감시할 카테고리
    "catalog_ids": [CAT_NEW_LISTING, CAT_LATEST_NEWS, CAT_DELISTING, CAT_MAINTENANCE],
    # 키워드가 안 맞아도 무조건 보낼 카테고리 (신규상장/상장폐지 게시판)
    "always_send_catalog_ids": [CAT_NEW_LISTING, CAT_DELISTING],
    # 받을 분류 (빼고 싶은 것은 지우세요). 배당("dividend")은 가격 영향이 없어 기본 제외
    "enabled_categories": ["delisting", "monitoring", "split", "contract", "listing"],
    # 이 분류는 공지 본문에서 거래정지/재개 일정을 뽑아 메시지에 추가
    "schedule_categories": ["split", "contract"],
    # 거래 재개 몇 분 전에 리마인더를 보낼지 (0 이면 끔). GitHub Actions는 5~15분 늦을 수 있음
    "resume_reminder_minutes": 30,
    # 재개 후 몇 분 시점에 변동성 리포트를 보낼지 (빈 목록이면 끔)
    "post_resume_report_minutes": [15, 60],
    # 리마인더·환산가·재개 후 리포트를 받을 시장: "futures"(선물), "spot"(현물)
    "alert_markets": ["futures"],
    # 제목에 이 단어가 있으면 무조건 알림 (예: 관심 종목 티커)
    "extra_keywords": [],
    # 제목에 이 단어가 있으면 무시
    "exclude_keywords": [],
}


def log(msg):
    print(f"[{datetime.now(KST):%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_config():
    # GitHub Actions 등 서버에서는 config.json 없이 환경변수(Secrets)로 실행
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_PATH.exists():
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
        cfg["telegram_bot_token"] = os.environ["TELEGRAM_BOT_TOKEN"].strip()
        cfg["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", cfg["telegram_chat_id"]).strip()
        return cfg
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"설정 파일을 만들었습니다: {CONFIG_PATH}\n  telegram_bot_token / telegram_chat_id 를 채운 뒤 다시 실행하세요.")
    cfg = dict(DEFAULT_CONFIG)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    except json.JSONDecodeError as e:
        log(f"config.json 형식 오류 ({e.lineno}번째 줄, {e.colno}번째 글자): {e.msg}\n"
            '  값은 반드시 따옴표 안에 넣으세요. 예) "telegram_bot_token": "123456:ABC..."')
        sys.exit(1)
    return cfg


def http_json(url, data=None, timeout=20):
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- Binance

def fetch_articles(catalog_ids, page_size=20):
    """모든 카테고리의 최신 공지를 한 번에 가져와 (오래된 것 → 최신) 순으로 반환."""
    d = http_json(LIST_URL.format(size=page_size))
    if d.get("code") != "000000":
        raise RuntimeError(f"Binance API 오류: {d.get('code')} {d.get('message')}")
    out = {}
    for cat in d["data"]["catalogs"]:
        if cat["catalogId"] not in catalog_ids:
            continue
        for a in cat.get("articles") or []:
            out.setdefault(a["id"], {
                "id": a["id"],
                "code": a["code"],
                "title": a["title"].strip(),
                "release": a.get("releaseDate") or 0,
                "catalog_id": cat["catalogId"],
                "catalog_name": cat["catalogName"],
            })
    return sorted(out.values(), key=lambda x: (x["release"], x["id"]))


def classify(article, cfg):
    """알림 대상이면 (분류키, 라벨), 아니면 None."""
    title = article["title"].lower()
    if any(k.lower() in title for k in cfg["exclude_keywords"]):
        return None
    if any(k.lower() in title for k in cfg["extra_keywords"]):
        return ("extra", "⭐ 관심 키워드")
    enabled = set(cfg["enabled_categories"])
    for key, label, patterns in RULES:
        if any(re.search(p, title) for p in patterns):
            # 꺼둔 분류(예: 배당)에 해당하면 게시판과 상관없이 보내지 않음
            return (key, label) if key in enabled else None
    if article["catalog_id"] in cfg["always_send_catalog_ids"]:
        if article["catalog_id"] == CAT_DELISTING:
            return ("delisting", "🚨 상장폐지")
        return ("listing", "🆕 신규상장")
    return None


# ---------------------------------------------------------------- 공지 본문 일정 추출

DETAIL_API = "https://www.binance.com/bapi/composite/v1/public/cms/article/detail/query?articleCode={code}"
UTC_TIME = r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})"

# (정규식, 표시) — 위에서부터 먼저 맞는 것
SCHEDULE_EVENTS = [
    (r"resum", "▶️ 재개"),
    (r"suspen|halt|commenc", "⛔ 정지"),
    (r"liquidat", "💥 마진 담보 청산"),
    (r"snapshot", "📸 보유량 스냅샷"),
    (r"cancel[- ]only", "⏸ 주문취소만 가능"),
    (r"complete", "⏳ 조정 완료"),
]


def _node_text(node):
    if isinstance(node, list):
        return "".join(_node_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    if node.get("node") == "text":
        return node.get("text", "")
    inner = _node_text(node.get("child") or node.get("children") or [])
    if node.get("tag") in ("p", "li", "br", "h1", "h2", "h3", "h4"):
        inner += "\n"
    return inner


def _walk(node, tag, out):
    if isinstance(node, list):
        for n in node:
            _walk(n, tag, out)
    elif isinstance(node, dict):
        if node.get("tag") == tag:
            out.append(node)
            return
        _walk(node.get("child") or node.get("children") or [], tag, out)


def _clean(s):
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _event_label(text):
    t = text.lower()
    for pat, label in SCHEDULE_EVENTS:
        if re.search(pat, t):
            return label
    return None


def _to_kst(utc_str):
    t = datetime.strptime(utc_str, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return t.astimezone(KST).strftime("%m-%d %H:%M")


@functools.lru_cache(maxsize=64)
def fetch_detail(code):
    return http_json(DETAIL_API.format(code=code))["data"]


def detail_text(code):
    d = fetch_detail(code)
    try:
        return _clean(_node_text(json.loads(d["body"])))
    except Exception:
        return _clean(re.sub(r"<[^>]+>", " ", d.get("body") or ""))


def extract_schedule(code, limit=10):
    """공지 본문의 'Key Timeline' 표나 문장에서 정지/재개 일정을 뽑아 반환.

    각 항목: {"utc": "YYYY-MM-DD HH:MM", "label": "▶️ 재개", "product": "...",
              "market": "spot"|"futures"|"other", "after": bool, "line": 표시용 문자열}
    """
    d = fetch_detail(code)
    try:
        tree = json.loads(d["body"])
    except Exception:
        return []
    items = []

    # 1) 표: 시간(UTC) | 상품 | 이벤트   또는 선물 표: 기간 | 설명 | TRADING_HALT 등 상태
    rows = []
    _walk(tree, "tr", rows)
    for tr in rows:
        cells = []
        _walk(tr.get("child") or [], "td", cells)
        texts = [_clean(_node_text(c)) for c in cells]
        if len(texts) < 3:
            continue
        m = re.search(UTC_TIME, texts[0])
        futures_row = "TRADING" in texts[2]
        label = _event_label(texts[1] + " " + texts[2] if futures_row else texts[2])
        if not m or not label:
            continue
        after = texts[0].lower().startswith("after")
        if futures_row:
            product, market = "선물", "futures"
        else:
            product = texts[1]
            market = "spot" if re.search(r"\bspot\b", product, re.I) else "other"
        items.append({"utc": m.group(1), "label": label, "product": product,
                      "market": market, "after": after})

    # 2) 표가 없으면 문장에서: "... will resume at 2026-12-08 02:30 (UTC)."
    if not items:
        text = _clean(_node_text(tree).replace("\n", ". "))
        futures = "futures" in (d.get("title") or "").lower()
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            if sentence.lower().startswith(("example", "note", "if the users")):
                continue
            for m in re.finditer(UTC_TIME + r" \(UTC\)", sentence):
                label = _event_label(sentence)
                if label:
                    items.append({"utc": m.group(1), "label": label, "product": "선물" if futures else "",
                                  "market": "futures" if futures else "other", "after": False})
                    break

    seen, out = set(), []
    for it in sorted(items, key=lambda x: x["utc"]):
        it["line"] = (f"{_to_kst(it['utc'])}{' 이후' if it['after'] else ''}  {it['label']}"
                      + (f" · {it['product']}" if it["product"] else ""))
        if it["line"] not in seen:
            seen.add(it["line"])
            out.append(it)
    return out[:limit]


# ---------------------------------------------------------------- 분할 환산 가격

_WORDNUM = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
    "fifteen sixteen seventeen eighteen nineteen twenty".split())}
_WORDNUM.update({"thirty": 30, "forty": 40, "fifty": 50, "hundred": 100})
_NUM = r"(\d+|" + "|".join(_WORDNUM) + r")"


def _num(s):
    return float(s) if s[0].isdigit() else float(_WORDNUM[s.lower()])


def parse_price_factor(title, body_text=""):
    """분할 후 가격 = 분할 전 가격 × factor. 모르면 None.
    1-for-8 역분할 → 8, 8-for-1 분할 → 1/8, 선물 'Adjustment Scale Factor 0.125' → 1/0.125."""
    m = re.search(r"Scale Factor\s*([0-9]*\.?[0-9]+)", body_text)
    if m and float(m.group(1)) > 0:
        return 1 / float(m.group(1))
    for text in (title, body_text):
        m = re.search(r"\b" + _NUM + r"[- ]for[- ]" + _NUM + r"\b", text, re.I)
        if m:
            a, b = _num(m.group(1)), _num(m.group(2))
            if a > 0 and b > 0 and a != b:
                return b / a
    return None


def fmt_factor(f):
    return f"×{f:.4g}" if f >= 1 else f"÷{1 / f:.4g}"


def fmt_price(p):
    return f"{p:,.6g}" if p < 1000 else f"{p:,.2f}"


PRICE_URLS = {
    # GitHub(미국) 서버에서도 되도록 www.binance.com 경유 주소를 먼저 시도
    "spot": ["https://www.binance.com/api/v3/ticker/price?symbol={s}",
             "https://data-api.binance.vision/api/v3/ticker/price?symbol={s}",
             "https://api.binance.com/api/v3/ticker/price?symbol={s}"],
    "futures": ["https://www.binance.com/fapi/v1/ticker/price?symbol={s}",
                "https://fapi.binance.com/fapi/v1/ticker/price?symbol={s}"],
}


def get_price(market, symbol):
    for url in PRICE_URLS[market]:
        try:
            return float(http_json(url.format(s=symbol), timeout=10)["price"])
        except Exception:
            continue
    return None


def market_symbols(ticker):
    """티커 → [(시장, 심볼)] 후보. 'SNXX' → 현물 SNXXBUSDT(bStocks)/SNXXUSDT, 선물 SNXXUSDT."""
    base = ticker[:-4] if ticker.endswith("USDT") else ticker
    return [("spot", base + "BUSDT"), ("spot", base + "USDT"), ("futures", base + "USDT")]


def current_prices(ticker):
    """{시장: (심볼, 가격)} — 시장마다 처음 조회되는 심볼 하나."""
    out = {}
    for market, sym in market_symbols(ticker):
        if market in out:
            continue
        p = get_price(market, sym)
        if p:
            out[market] = (sym, p)
    return out


def _already_adjusted(fut, spot, factor):
    # 선물이 먼저 재개됐으면 선물/현물 비율이 factor 에 가깝다
    r = math.log(fut / spot)
    return abs(r - math.log(factor)) < abs(r)


def conversion_lines(article, schedule, factor, markets=("futures",)):
    """공지 알림용: 아직 분할 반영 전인 시장의 현재가 → 환산가."""
    tickers = extract_tickers(article["title"])
    if not factor or not tickers:
        return []
    now = now_utc()
    if schedule and all(_parse_utc(it["utc"]) <= now for it in schedule):
        return []  # 일정이 모두 지난 '완료' 공지 → 이미 분할 반영된 가격
    prices = current_prices(tickers[0])
    lines = []
    for market, name in (("spot", "현물"), ("futures", "선물")):
        if market not in prices or market not in markets:
            continue
        sym, p = prices[market]
        resumed = [it for it in schedule if it["market"] == market and "재개" in it["label"]
                   and _parse_utc(it["utc"]) <= now]
        if resumed:
            continue
        if market == "futures" and "spot" in prices and _already_adjusted(p, prices["spot"][1], factor):
            continue
        lines.append(f"{name} {sym}  {fmt_price(p)} → {fmt_price(p * factor)}")
    return lines


def extract_tickers(title):
    # "Monad (MON)", "(SNXX)", "GLMR, PORTO" 같은 표기에서 티커 추출
    found = re.findall(r"\(([A-Z0-9]{2,12})\)", title)
    found += re.findall(r"\b([A-Z0-9]{2,12}USDT)\b", title)
    seen, out = set(), []
    for t in found:
        if t not in seen:
            seen.add(t)
            out.append(t)
    return out


def get_schedule(article, result, cfg):
    if result[0] not in cfg.get("schedule_categories", []):
        return []
    try:
        return extract_schedule(article["code"])
    except Exception as e:
        log(f"본문 일정 추출 실패 ({article['code']}): {e}")
        return []


def get_factor(article, result, cfg):
    if result[0] not in cfg.get("schedule_categories", []):
        return None
    try:
        return parse_price_factor(article["title"], detail_text(article["code"]))
    except Exception as e:
        log(f"분할 비율 추출 실패 ({article['code']}): {e}")
        return None


def format_message(article, result, cfg, schedule=None, factor=None):
    if schedule is None:
        schedule = get_schedule(article, result, cfg)
    text = _format_message(article, result[1])
    extra = ""
    if schedule:
        block = "\n".join(html.escape(it["line"]) for it in schedule)
        extra += f"\n<b>일정 (KST)</b>\n<pre>{block}</pre>"
    if factor:
        try:
            conv = conversion_lines(article, schedule, factor, tuple(cfg.get("alert_markets") or ["futures"]))
        except Exception as e:
            log(f"환산 가격 조회 실패: {e}")
            conv = []
        if conv:
            block = "\n".join(html.escape(c) for c in conv)
            extra += (f"\n<b>분할 환산 가격 ({fmt_factor(factor)})</b>  현재가 → 분할 후 같은 가치\n"
                      f"<pre>{block}</pre>")
    if extra:
        text = text.replace("\n분류:", extra + "\n분류:", 1)
    return text


# ---------------------------------------------------------------- 재개 전 리마인더

def now_utc():
    return datetime.now(timezone.utc)


def _parse_utc(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)


def load_reminders():
    if REMINDERS_PATH.exists():
        return json.loads(REMINDERS_PATH.read_text(encoding="utf-8"))
    return {}


def save_reminders(rem):
    REMINDERS_PATH.write_text(json.dumps(rem, indent=1, ensure_ascii=False), encoding="utf-8")


def add_reminders(article, schedule, cfg, factor=None):
    """일정 중 거래 재개를 리마인더/재개 후 리포트 대상으로 등록.
    alert_markets(기본: 선물)만 등록. 같은 종목·시장은 최신 공지로 덮어씀(연기/조기완료 반영)."""
    markets = set(cfg.get("alert_markets") or ["futures"])
    resumes = [it for it in schedule if "재개" in it["label"] and not it["after"]]
    trading = [it for it in resumes if it["market"] in markets]
    tickers = extract_tickers(article["title"])
    name = tickers[0] if tickers else article["title"][:40]
    keep_until = timedelta(minutes=max(cfg.get("post_resume_report_minutes") or [0]) + REPORT_GRACE_MIN)
    rem = load_reminders()
    changed = False
    for it in trading:
        if _parse_utc(it["utc"]) + keep_until <= now_utc():
            continue
        key = f"{name}:{it['market']}"
        old = rem.get(key, {})
        rem[key] = {"name": name, "utc": it["utc"], "product": it["product"], "market": it["market"],
                    "title": article["title"], "code": article["code"],
                    "factor": factor or old.get("factor"),  # 완료/연기 공지엔 비율이 없으므로 이전 값 유지
                    "sent": old.get("sent", False) if old.get("utc") == it["utc"] else False,
                    "reports_sent": old.get("reports_sent", [])}
        log(f"리마인더 등록: {key} → {_to_kst(it['utc'])} KST")
        changed = True
    if changed:
        save_reminders(rem)


def reminder_price_lines(r):
    """리마인더용: 정지 직전 가격과 분할 환산 가격, 먼저 재개된 다른 시장 가격(참고)."""
    factor = r.get("factor")
    if not factor or r["market"] not in ("spot", "futures"):
        return []
    try:
        prices = current_prices(r["name"])
    except Exception:
        return []
    if r["market"] not in prices:
        return []
    sym, p = prices[r["market"]]
    other = "futures" if r["market"] == "spot" else "spot"
    if r["market"] == "futures" and "spot" in prices and _already_adjusted(p, prices["spot"][1], factor):
        return []  # 이미 분할 반영된 가격이면 환산하지 않음
    lines = ["",
             f"<b>분할 환산 ({fmt_factor(factor)})</b>",
             f"정지 직전 {html.escape(sym)}: {fmt_price(p)} → 환산 <b>{fmt_price(p * factor)}</b>"]
    if other in prices:
        osym, op = prices[other]
        adjusted = op if (other == "futures" and _already_adjusted(op, p, factor)) else None
        if adjusted:
            gap = (adjusted / (p * factor) - 1) * 100
            lines.append(f"참고: 먼저 재개된 선물 {html.escape(osym)} {fmt_price(adjusted)} (환산가 대비 {gap:+.1f}%)")
    lines.append("")
    return lines


REPORT_GRACE_MIN = 90  # 리포트 시각이 이만큼 지나도록 못 보냈으면 포기

KLINE_URLS = {
    "spot": ["https://www.binance.com/api/v3/klines", "https://data-api.binance.vision/api/v3/klines",
             "https://api.binance.com/api/v3/klines"],
    "futures": ["https://www.binance.com/fapi/v1/klines", "https://fapi.binance.com/fapi/v1/klines"],
}


def get_klines(market, symbol, interval, start_ms, end_ms, limit=1500):
    q = f"?symbol={symbol}&interval={interval}&startTime={start_ms}&endTime={end_ms}&limit={limit}"
    for url in KLINE_URLS[market]:
        try:
            return http_json(url + q, timeout=15)
        except Exception:
            continue
    return []


def _symbol_for(r):
    for market, sym in market_symbols(r["name"]):
        if market == r["market"] and get_price(market, sym):
            return sym
    return None


def resume_report(r, minutes):
    """재개 후 N분 변동성 리포트 문자열. 아직 거래가 없으면 None."""
    sym = _symbol_for(r)
    if not sym:
        return None
    t = _parse_utc(r["utc"])
    now = now_utc()
    ms = lambda d: int(d.timestamp() * 1000)
    # 정지 전후 1분봉: 재개 예정 16시간 전 ~ 지금
    ks = []
    cur = t - timedelta(hours=16)
    while cur < now and len(ks) < 6000:
        part = get_klines(r["market"], sym, "1m", ms(cur), ms(now))
        if not part:
            break
        ks += part
        cur = datetime.fromtimestamp(part[-1][0] / 1000 + 60, timezone.utc)
        if len(part) < 1500:
            break
    traded = [k for k in ks if float(k[5]) > 0]
    # 재개 = 재개 예정 30분 전 이후, 직전 거래와 10분 이상 비어 있는 첫 거래
    idx = None
    for i in range(1, len(traded)):
        if traded[i][0] >= ms(t - timedelta(minutes=30)) and traded[i][0] - traded[i - 1][0] >= 10 * 60000:
            idx = i
            break
    if idx is None:
        return None
    first = traded[idx]
    r0 = first[0]
    win = [k for k in traded[idx:] if k[0] < r0 + minutes * 60000]
    if r0 + minutes * 60000 > ms(now) + 60000:
        return None  # 아직 N분이 안 지남
    p0 = float(traded[idx - 1][4])
    p1 = float(first[1])
    last = float(win[-1][4])
    hi = max(win, key=lambda k: float(k[2]))
    lo = min(win, key=lambda k: float(k[3]))
    hi_p, lo_p = float(hi[2]), float(lo[3])
    rng = (hi_p - lo_p) / p1 * 100
    # 평소 1시간 고저폭: 정지 직전 7일 1시간봉 중앙값
    hk = get_klines(r["market"], sym, "1h", int(traded[idx - 1][0]) - 7 * 86400000, int(traded[idx - 1][0]))
    hr = sorted((float(k[2]) - float(k[3])) / float(k[1]) * 100 for k in hk if float(k[5]) > 0 and float(k[1]) > 0)
    typ = hr[len(hr) // 2] if hr else None
    kst = lambda ms_: datetime.fromtimestamp(ms_ / 1000, KST).strftime("%H:%M")
    factor = r.get("factor")
    guessed = False
    if not factor and abs(math.log(p1 / p0)) > math.log(1.5):
        # 비율을 모르면 가격 점프에서 가장 가까운 분할 비율(2~50배)로 추정
        cands = [n for n in range(2, 51)] + [1 / n for n in range(2, 51)]
        factor = min(cands, key=lambda f: abs(math.log(p1 / p0) - math.log(f)))
        guessed = True
    market = "선물" if r["market"] == "futures" else "현물"
    lines = [f"<b>📊 {html.escape(r['name'])} {market} 재개 {minutes}분 후 변동성</b>", ""]
    if factor and abs(math.log(p1 / p0) - math.log(factor)) < abs(math.log(p1 / p0)):
        adj = p0 * factor
        lines.append(f"정지 직전 {fmt_price(p0)} → 환산 {fmt_price(adj)} ({fmt_factor(factor)}{', 추정' if guessed else ''})")
        lines.append(f"재개 첫 거래 {kst(r0)} KST · {fmt_price(p1)} (환산가 대비 {(p1 / adj - 1) * 100:+.1f}%)")
    else:
        lines.append(f"정지 직전 {fmt_price(p0)}")
        lines.append(f"재개 첫 거래 {kst(r0)} KST · {fmt_price(p1)} ({(p1 / p0 - 1) * 100:+.1f}%)")
    lines += [
        f"{minutes}분 후 {fmt_price(last)} (첫 거래 대비 {(last / p1 - 1) * 100:+.1f}%)",
        f"고가 {fmt_price(hi_p)} ({(hi_p / p1 - 1) * 100:+.1f}%, {kst(hi[0])})",
        f"저가 {fmt_price(lo_p)} ({(lo_p / p1 - 1) * 100:+.1f}%, {kst(lo[0])})",
    ]
    if typ:
        lines.append(f"고저폭 <b>{rng:.1f}%</b> — 평소 1시간 고저폭 {typ:.1f}%의 <b>{rng / typ:.1f}배</b>")
    else:
        lines.append(f"고저폭 <b>{rng:.1f}%</b>")
    lines += ["", f'<a href="{DETAIL_URL.format(code=r["code"])}">공지 바로가기</a>']
    return "\n".join(lines)


def process_reminders(cfg):
    """재개 N분 전 리마인더와 재개 후 변동성 리포트를 보냄. 지난 일정은 정리."""
    rem = load_reminders()
    if not rem:
        return
    lead = timedelta(minutes=int(cfg.get("resume_reminder_minutes") or 0))
    reports = sorted(int(m) for m in (cfg.get("post_resume_report_minutes") or []))
    markets = set(cfg.get("alert_markets") or ["futures"])
    now = now_utc()
    changed = False
    for key, r in list(rem.items()):
        t = _parse_utc(r["utc"])
        if r.get("market") not in markets or now > t + timedelta(minutes=(reports[-1] if reports else 10) + REPORT_GRACE_MIN):
            del rem[key]          # 지난 일정·받지 않는 시장은 정리
            changed = True
            continue
        # 1) 재개 전 리마인더
        if lead and not r["sent"] and t - lead <= now <= t + timedelta(minutes=10):
            mins = max(0, int((t - now).total_seconds() // 60))
            head = f"⏰ {mins}분 후 거래 재개" if mins > 0 else "⏰ 지금 거래 재개"
            market = "선물" if r["market"] == "futures" else ("현물" if r["market"] == "spot" else "")
            text = "\n".join([
                f"<b>{head}</b>",
                "",
                f"종목: <code>{html.escape(r['name'])}</code> {market}",
                f"재개: {_to_kst(r['utc'])} KST" + (f" ({html.escape(r['product'])})" if r["product"] and r["market"] != "futures" else ""),
            ] + reminder_price_lines(r) + [
                "재개 직후 1시간은 변동성이 평소보다 크게 나왔습니다. 손절·레버리지 주의.",
                "",
                html.escape(r["title"]),
                f'<a href="{DETAIL_URL.format(code=r["code"])}">공지 바로가기</a>',
            ])
            if tg_send(cfg, text):
                log(f"리마인더 전송: {key}")
                r["sent"] = True
                changed = True
        # 2) 재개 후 변동성 리포트 (늦게 확인했으면 가장 최근 것 하나만)
        sent = r.setdefault("reports_sent", [])
        due = [m for m in reports if m not in sent and now >= t + timedelta(minutes=m)
               and now <= t + timedelta(minutes=m + REPORT_GRACE_MIN)]
        if due:
            m = due[-1]
            try:
                text = resume_report(r, m)
            except Exception as e:
                log(f"재개 후 리포트 오류 ({key}): {e}")
                text = None
            if text and tg_send(cfg, text):
                log(f"재개 후 {m}분 리포트 전송: {key}")
                sent.extend(x for x in reports if x <= m and x not in sent)
                changed = True
    if changed:
        save_reminders(rem)


def _format_message(article, label):
    when = ""
    if article["release"]:
        when = datetime.fromtimestamp(article["release"] / 1000, KST).strftime("%Y-%m-%d %H:%M KST")
    tickers = extract_tickers(article["title"])
    lines = [
        f"<b>{html.escape(label)}</b>",
        "",
        html.escape(article["title"]),
        "",
    ]
    if tickers:
        lines.append("종목: " + ", ".join(f"<code>{html.escape(t)}</code>" for t in tickers))
    lines.append(f"분류: {html.escape(article['catalog_name'])}")
    if when:
        lines.append(f"시간: {when}")
    lines.append(f'<a href="{DETAIL_URL.format(code=article["code"])}">공지 바로가기</a>')
    return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

def tg_send(cfg, text):
    url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/sendMessage"
    payload = {
        "chat_id": cfg["telegram_chat_id"],
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    for attempt in range(5):
        try:
            http_json(url, payload)
            return True
        except urllib.error.HTTPError as e:
            info = {}
            try:
                info = json.loads(e.read().decode("utf-8"))
            except Exception:
                pass
            wait = (info.get("parameters") or {}).get("retry_after")
            if e.code == 429 and wait:
                time.sleep(wait + 1)
                continue
            log(f"텔레그램 전송 실패 ({e.code}): {info.get('description', e)}")
            return False
        except Exception as e:
            log(f"텔레그램 전송 오류: {e}")
            time.sleep(3 * (attempt + 1))
    return False


def tg_get_chat_id(cfg):
    url = f"https://api.telegram.org/bot{cfg['telegram_bot_token']}/getUpdates"
    d = http_json(url)
    chats = {}
    for u in d.get("result", []):
        msg = u.get("message") or u.get("channel_post") or u.get("my_chat_member") or {}
        chat = msg.get("chat")
        if chat:
            chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name")
    if not chats:
        print("받은 메시지가 없습니다. 텔레그램에서 봇에게 아무 메시지나 보낸 뒤 다시 실행하세요.")
    for cid, name in chats.items():
        print(f"chat_id = {cid}   ({name})")


# ---------------------------------------------------------------- state

def load_seen():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return None


def save_seen(seen_ids):
    STATE_PATH.write_text(json.dumps(sorted(seen_ids)[-3000:]), encoding="utf-8")


# ---------------------------------------------------------------- main

def check_ready(cfg):
    if not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]:
        log(f"config.json 에 telegram_bot_token 과 telegram_chat_id 를 입력하세요: {CONFIG_PATH}")
        sys.exit(1)


def load_or_seed_seen(cfg):
    seen = load_seen()
    if seen is None:
        # 첫 실행: 지금 있는 공지는 '이미 본 것'으로 처리하고 이후 새 공지만 알림
        articles = fetch_articles(cfg["catalog_ids"])
        seen = [a["id"] for a in articles]
        save_seen(seen)
        log(f"첫 실행: 기존 공지 {len(seen)}개를 기준점으로 저장했습니다. 이제부터 새 공지를 감시합니다.")
    return set(seen)


def check_once(cfg, seen):
    """새 공지를 한 번 확인하고 알림을 보냄. 전송 실패한 공지는 다음 확인 때 재시도."""
    try:
        process_reminders(cfg)
    except Exception as e:
        log(f"리마인더 처리 오류: {e}")
    articles = fetch_articles(cfg["catalog_ids"])
    changed = False
    for a in articles:
        if a["id"] in seen:
            continue
        result = classify(a, cfg)
        if result:
            log(f"알림: {result[1]} | {a['title']}")
            schedule = get_schedule(a, result, cfg)
            factor = get_factor(a, result, cfg)
            if not tg_send(cfg, format_message(a, result, cfg, schedule, factor)):
                continue
            add_reminders(a, schedule, cfg, factor)
        else:
            log(f"건너뜀: {a['title']}")
        seen.add(a["id"])
        changed = True
    if changed:
        save_seen(seen)
    else:
        log(f"새 공지 없음 (확인한 공지 {len(articles)}개)")


def run(cfg):
    check_ready(cfg)
    seen = load_or_seed_seen(cfg)
    interval = max(15, int(cfg["poll_interval_sec"]))
    log(f"감시 시작 (간격 {interval}초, 카테고리 {cfg['catalog_ids']})")
    errors = 0
    while True:
        try:
            check_once(cfg, seen)
            errors = 0
            time.sleep(interval)
        except KeyboardInterrupt:
            log("종료합니다.")
            return
        except Exception as e:
            errors += 1
            wait = min(600, interval * (2 ** min(errors, 4)))
            log(f"오류: {e} → {wait}초 후 재시도")
            time.sleep(wait)


def main():
    p = argparse.ArgumentParser(description="바이낸스 공지 → 텔레그램 알림")
    p.add_argument("--get-chat-id", action="store_true", help="봇이 받은 메시지에서 chat_id 출력")
    p.add_argument("--test", action="store_true", help="텔레그램 테스트 메시지 전송")
    p.add_argument("--dry-run", action="store_true", help="현재 공지의 분류 결과만 출력")
    p.add_argument("--send-recent", type=int, metavar="N", help="최근 매칭 공지 N개를 전송")
    p.add_argument("--once", action="store_true", help="한 번만 확인하고 종료 (GitHub Actions 용)")
    p.add_argument("--remind-from", metavar="CODE", help="이미 지난 공지(코드)의 재개 일정을 리마인더로 등록")
    args = p.parse_args()
    cfg = load_config()

    if args.remind_from:
        d = http_json(DETAIL_API.format(code=args.remind_from))["data"]
        art = {"code": args.remind_from, "title": d["title"]}
        factor = parse_price_factor(d["title"], detail_text(args.remind_from))
        add_reminders(art, extract_schedule(args.remind_from), cfg, factor)
    elif args.once:
        check_ready(cfg)
        seen = load_seen()
        if seen is None:
            load_or_seed_seen(cfg)
        else:
            check_once(cfg, set(seen))
    elif args.get_chat_id:
        if not cfg["telegram_bot_token"]:
            log("config.json 에 telegram_bot_token 을 먼저 입력하세요.")
            sys.exit(1)
        tg_get_chat_id(cfg)
    elif args.test:
        check_ready(cfg)
        spot, fut = get_price("spot", "BTCUSDT"), get_price("futures", "BTCUSDT")
        status = f"가격 조회: 현물 {'OK' if spot else '실패'} / 선물 {'OK' if fut else '실패'}"
        log(status)
        ok = tg_send(cfg, f"✅ <b>바이낸스 공지 알림 봇</b> 연결 테스트 성공\n{status}")
        log("전송 성공" if ok else "전송 실패")
    elif args.dry_run:
        for a in fetch_articles(cfg["catalog_ids"]):
            result = classify(a, cfg)
            mark = result[1] if result else "  (제외)"
            print(f"{mark:<16} [{a['catalog_id']}] {a['title']}")
    elif args.send_recent:
        check_ready(cfg)
        matched = [(a, classify(a, cfg)) for a in fetch_articles(cfg["catalog_ids"])]
        matched = [(a, l) for a, l in matched if l][-args.send_recent:]
        for a, l in matched:
            tg_send(cfg, format_message(a, l, cfg))
            log(f"전송: {a['title']}")
    else:
        run(cfg)


if __name__ == "__main__":
    main()
