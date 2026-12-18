import html
import os
import re
import time
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# ==================== [경로 및 환경변수 설정] ====================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "kmu_data.txt")
ENV_FILE = os.path.join(BASE_DIR, ".env")


def load_local_env():
    """로컬 cron 실행 시 같은 디렉터리의 .env 파일이 있으면 환경변수로 로드"""
    if not os.path.exists(ENV_FILE):
        return
    with open(ENV_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


load_local_env()

RAW_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
TELEGRAM_BOT_TOKEN = RAW_TOKEN[3:] if RAW_TOKEN.startswith("bot") else RAW_TOKEN

# 신규 대학 게시판을 처음 추가할 때 기존 1페이지 게시글을 알림 없이 초기 등록할지 여부
SEED_NEW_BOARD_SILENTLY = True

# 제외할 제목 키워드가 있다면 추가 (예: ["채용", "근로"])
EXCLUDE_KEYWORDS = []

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
}

# ==================== [게시판 URL 상수] ====================
# 1. 국민대학교
KMU_BASE_URL = "https://www.kookmin.ac.kr"
KMU_URL = (
    "https://www.kookmin.ac.kr/user/kmuNews/notice/7/index.do?currentPageNo=1"
)

# 2. 홍익대학교
HONGIK_BASE_URL = "https://www.hongik.ac.kr"
HONGIK_URL = (
    "https://www.hongik.ac.kr/kr/education/notice-undergrad.do"
    "?mode=list&srCategoryId=24&srStartDt=&srEndDt=&srSearchKey=article_title&srSearchVal="
)

# 3. 동국대학교 장학공지
DONGGUK_BASE_URL = "https://www.dongguk.edu"
DONGGUK_URL = "https://www.dongguk.edu/article/JANGHAKNOTICE/list"


# ==================== [HTTP 세션 및 상태 저장소] ====================
def create_session():
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=1.0,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET", "POST"],
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.update(HEADERS)
    return session


def load_processed_ids():
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r", encoding="utf-8") as f:
            return set(line.strip() for line in f if line.strip())
    return set()


def save_processed_ids(processed_ids):
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        for pid in sorted(processed_ids):
            f.write(f"{pid}\n")


def is_excluded(title):
    return any(kw in title for kw in EXCLUDE_KEYWORDS)


# ==================== [텔레그램 알림 전송] ====================
def send_telegram_message(session, board_name, title, link, date_str=""):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print(f"[CONSOLE ONLY] [{board_name}] {title} ({date_str}) | {link}")
        return True

    safe_board = html.escape(board_name)
    safe_title = html.escape(title)
    date_line = f"\n<i>📅 {html.escape(date_str)}</i>" if date_str else ""

    message_text = f"<b>📢 [{safe_board}]</b>\n{safe_title}{date_line}"

    telegram_url = (
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": message_text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [[{"text": "🔗 게시글 바로가기", "url": link}]]
        },
    }

    for attempt in range(2):
        try:
            res = session.post(telegram_url, json=payload, timeout=10)
            res_data = res.json()

            if res.status_code == 200 and res_data.get("ok"):
                print(f"[SUCCESS] 발송 완료: [{board_name}] {title}")
                return True

            if res.status_code == 429:
                retry_after = res_data.get("parameters", {}).get("retry_after", 3)
                print(f"[WARN] 텔레그램 속도 제한(429) - {retry_after}초 후 재시도")
                time.sleep(retry_after)
                continue

            description = res_data.get("description", res.text)
            print(
                f"[ERROR] 텔레그램 응답 오류 (코드 {res.status_code}): {description}"
            )
            return False
        except Exception as e:
            print(f"[ERROR] 텔레그램 네트워크 실패: {e}")
            time.sleep(1)

    return False


# ==================== [크롤러 1: 국민대학교] ====================
def fetch_kmu_notices(session):
    posts = []
    try:
        res = session.get(
            KMU_URL, headers={"Referer": f"{KMU_BASE_URL}/"}, timeout=15
        )
        res.raise_for_status()
    except Exception as e:
        print(f"[ERROR] 국민대 요청 실패: {e}")
        return posts

    soup = BeautifulSoup(res.text, "html.parser")
    a_tags = soup.find_all("a", href=lambda h: h and "view.do" in h)
    seen_links = set()

    for a in a_tags:
        raw_href = a.get("href", "").strip()
        if not raw_href:
            continue

        full_url = urljoin(KMU_BASE_URL, raw_href)
        if full_url in seen_links:
            continue
        seen_links.add(full_url)

        title_el = a.select_one("p.title, .title, strong")
        title = title_el.get_text(" ", strip=True) if title_el else ""
        if not title or is_excluded(title):
            continue

        date_el = a.select_one(".date, span.date, time")
        date_str = date_el.get_text(strip=True) if date_el else ""

        posts.append(
            {
                "id": full_url,
                "title": title,
                "link": full_url,
                "board_name": "A장학공지",
                "date": date_str,
            }
        )

    return posts


# ==================== [크롤러 2: 홍익대학교] ====================
def fetch_hongik_notices(session):
    posts = []
    try:
        res = session.get(
            HONGIK_URL, headers={"Referer": f"{HONGIK_BASE_URL}/"}, timeout=15
        )
        res.raise_for_status()
    except Exception as e:
        print(f"[ERROR] 홍익대 요청 실패: {e}")
        return posts

    soup = BeautifulSoup(res.text, "html.parser")
    rows = soup.select("tbody tr")
    seen_links = set()

    for row in rows:
        a_tag = row.select_one("div.b-title-box a")
        if not a_tag:
            continue

        raw_href = a_tag.get("href", "").strip()
        if not raw_href:
            continue

        full_url = urljoin(HONGIK_BASE_URL, raw_href)
        if full_url in seen_links:
            continue
        seen_links.add(full_url)

        title = a_tag.get("title", "").replace(" 자세히 보기", "").strip()
        if not title:
            title = a_tag.get_text(" ", strip=True)
        if not title or is_excluded(title):
            continue

        date_el = row.select_one("span.b-date, td.b-date")
        date_str = date_el.get_text(strip=True) if date_el else ""

        posts.append(
            {
                "id": full_url,
                "title": title,
                "link": full_url,
                "board_name": "B장학공지",
                "date": date_str,
            }
        )

    return posts


# ==================== [크롤러 3: 동국대학교 장학공지] ====================
def fetch_dongguk_notices(session):
    posts = []
    try:
        res = session.get(
            DONGGUK_URL,
            headers={"Referer": f"{DONGGUK_BASE_URL}/"},
            timeout=15,
        )
        res.raise_for_status()
    except Exception as e:
        print(f"[ERROR] 동국대 요청 실패: {e}")
        return posts

    soup = BeautifulSoup(res.text, "html.parser")
    items = soup.select("div.board_list > ul > li")
    seen_links = set()

    for li in items:
        a_tag = li.select_one("a[onclick]")
        if not a_tag:
            continue

        onclick_val = a_tag.get("onclick", "")
        match = re.search(r"goDetail\(['\"]?(\d+)['\"]?\)", onclick_val)
        if not match:
            continue

        article_id = match.group(1)
        full_url = (
            f"{DONGGUK_BASE_URL}/article/JANGHAKNOTICE/detail/{article_id}"
        )

        if full_url in seen_links:
            continue
        seen_links.add(full_url)

        # 상단 고정 공지 여부 확인
        is_pinned = bool(li.select_one("div.mark span.fix"))

        # 제목 파싱 (모바일용 '공지' 라벨 span.mobile 제거)
        title_el = li.select_one("p.tit")
        if not title_el:
            continue

        for mobile_badge in title_el.select("span.mobile"):
            mobile_badge.decompose()

        raw_title = title_el.get_text(" ", strip=True)
        if not raw_title or is_excluded(raw_title):
            continue

        title = f"[공지] {raw_title}" if is_pinned else raw_title

        # 작성일 파싱 (div.info의 첫 번째 span)
        info_spans = li.select("div.info span")
        date_str = (
            info_spans[0].get_text(strip=True).rstrip(".")
            if info_spans
            else ""
        )

        posts.append(
            {
                "id": full_url,
                "title": title,
                "link": full_url,
                "board_name": "C장학공지",
                "date": date_str,
            }
        )

    return posts


# ==================== [메인 실행 로직] ====================
def main():
    session = create_session()
    processed_ids = load_processed_ids()
    is_global_first_run = len(processed_ids) == 0

    board_configs = [
        ("A장학공지", "kookmin.ac.kr", fetch_kmu_notices),
        ("B장학공지", "hongik.ac.kr", fetch_hongik_notices),
        ("C장학공지", "dongguk.edu", fetch_dongguk_notices),
    ]

    total_parsed = 0
    total_sent = 0
    data_changed = False

    for board_name, domain_key, fetcher in board_configs:
        parsed_posts = fetcher(session)
        total_parsed += len(parsed_posts)

        # 해당 대학 도메인의 기존 저장 이력이 있는지 확인 (신규 대학 추가 시 알림 폭탄 방지)
        has_board_history = any(domain_key in pid for pid in processed_ids)
        is_board_first_run = is_global_first_run or (
            SEED_NEW_BOARD_SILENTLY and not has_board_history
        )

        new_posts = [p for p in parsed_posts if p["id"] not in processed_ids]
        new_posts.reverse()  # 과거순 -> 최신순 정렬

        if is_board_first_run and new_posts:
            for p in new_posts:
                processed_ids.add(p["id"])
            data_changed = True
            print(
                f"[초기화] [{board_name}] 기존 게시글 {len(new_posts)}건을 알림 없이 기준 데이터로 등록했습니다."
            )
            continue

        for p in new_posts:
            print(f"[신규 발견] [{p['board_name']}] {p['title']}")
            sent_ok = send_telegram_message(
                session=session,
                board_name=p["board_name"],
                title=p["title"],
                link=p["link"],
                date_str=p.get("date", ""),
            )
            if sent_ok:
                processed_ids.add(p["id"])
                data_changed = True
                total_sent += 1
                time.sleep(0.4)  # 텔레그램 API 과부하 방지

    print(
