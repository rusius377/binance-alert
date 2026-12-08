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
    # 받을 분류 (빼고 싶은 것은 지우세요)
    "enabled_categories": ["delisting", "monitoring", "split", "contract", "dividend", "listing"],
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
    """알림 대상이면 라벨을, 아니면 None."""
    title = article["title"].lower()
    if any(k.lower() in title for k in cfg["exclude_keywords"]):
        return None
    enabled = set(cfg["enabled_categories"])
    for key, label, patterns in RULES:
        if key in enabled and any(re.search(p, title) for p in patterns):
            return label
    if any(k.lower() in title for k in cfg["extra_keywords"]):
        return "⭐ 관심 키워드"
    if article["catalog_id"] in cfg["always_send_catalog_ids"]:
        return "🚨 상장폐지" if article["catalog_id"] == CAT_DELISTING else "🆕 신규상장"
    return None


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


def format_message(article, label):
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
    articles = fetch_articles(cfg["catalog_ids"])
    changed = False
    for a in articles:
        if a["id"] in seen:
            continue
        label = classify(a, cfg)
        if label:
            log(f"알림: {label} | {a['title']}")
            if not tg_send(cfg, format_message(a, label)):
                continue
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
    args = p.parse_args()
    cfg = load_config()

    if args.once:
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
        ok = tg_send(cfg, "✅ <b>바이낸스 공지 알림 봇</b> 연결 테스트 성공")
        log("전송 성공" if ok else "전송 실패")
    elif args.dry_run:
        for a in fetch_articles(cfg["catalog_ids"]):
            label = classify(a, cfg)
            mark = label if label else "  (제외)"
            print(f"{mark:<16} [{a['catalog_id']}] {a['title']}")
    elif args.send_recent:
        check_ready(cfg)
        matched = [(a, classify(a, cfg)) for a in fetch_articles(cfg["catalog_ids"])]
        matched = [(a, l) for a, l in matched if l][-args.send_recent:]
        for a, l in matched:
            tg_send(cfg, format_message(a, l))
            log(f"전송: {a['title']}")
    else:
        run(cfg)


if __name__ == "__main__":
    main()
