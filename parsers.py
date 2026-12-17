"""공고 목록 페이지에서 공고 항목을 뽑아내는 파서들.

- parse_auto     : 사이트 구조를 몰라도 '링크 + 날짜'가 반복되는 목록을 자동으로 찾아냄
- parse_selector : CSS 선택자를 직접 지정한 경우 (자동 인식이 부정확할 때)
- parse_rss      : RSS/Atom 피드
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

# 2026.12.02 / 2026-12-02 / 2026/12/02 / 2026년 12월 2일 / 26.12.02
DATE_RE = re.compile(
    r"(?<!\d)((?:20)?\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})\s*일?(?!\d)"
)
_TIME = r"(?:\s*\([월화수목금토일]\))?(?:\s*\d{1,2}:\d{2})?"
PERIOD_RE = re.compile(DATE_RE.pattern + _TIME + r"\s*[~～∼\-–]\s*" + DATE_RE.pattern)

# 제목 앞뒤에 붙는 군더더기
NOISE_RE = re.compile(r"\s*(새글|new|NEW|N|첨부파일 있음|첨부파일 없음|첨부파일|파일첨부|HOT|hot)\s*$")
LEAD_NOISE_RE = re.compile(r"^(제목|접수마감|접수중|새글|모집중|접수중|진행중|신청중|신청예정|마감임박|마감|종료|공지|정보|NEW|new|N)\s+")

# 목록이 아닌 메뉴/네비게이션 링크에 자주 나오는 단어
NAV_WORDS = {"이전", "다음", "처음", "마지막", "목록", "로그인", "회원가입", "사이트맵",
             "개인정보처리방침", "이용약관", "더보기", "검색", "prev", "next"}

MIN_TITLE_LEN = 6
MIN_ROWS = 2


def _to_date(y: str, m: str, d: str) -> date | None:
    try:
        yy = int(y)
        if yy < 100:
            yy += 2000
        dt = date(yy, int(m), int(d))
        if 2000 <= dt.year <= 2100:
            return dt
    except ValueError:
        pass
    return None


def extract_dates(text: str) -> tuple[date | None, date | None]:
    """행 텍스트에서 (게시일, 마감일)을 추정.

    '2026.12.01 ~ 2026.12.31' 같은 기간이 있으면 끝 날짜를 마감일로 보고,
    기간에 속하지 않은 단독 날짜가 있으면 게시일로 본다.
    """
    text = " ".join(text.split())
    deadline = None
    period_start = None
    rest = text
    m = PERIOD_RE.search(text)
    if m:
        period_start = _to_date(*m.group(1, 2, 3))
        deadline = _to_date(*m.group(4, 5, 6))
        rest = text[: m.start()] + " " + text[m.end():]
    singles = [d for d in (_to_date(*g) for g in DATE_RE.findall(rest)) if d]
    posted = singles[-1] if singles else period_start
    if deadline is None and len(singles) >= 2:
        # 기간 기호 없이 날짜가 두 개 이상이면 가장 늦은 날짜를 마감일 후보로
        ordered = sorted(set(singles))
        posted = ordered[0]
        deadline = ordered[-1] if len(ordered) > 1 else None
    return posted, deadline


META_CUT_RE = re.compile(r"\s*(담당부서|공고번호|신청기간|접수기간|등록일|작성일|조회수|작성자|첨부파일|노출내용)\b.*$")
LEAD_MONTH_RE = re.compile(r"^\d{1,2}월\s+")
BRACKET_NUM_RE = re.compile(r"(?<=\S)\s+\[\d{4}-\d+호\].*$")


def clean_title(text: str) -> str:
    t = " ".join(text.split())
    t = META_CUT_RE.sub("", t)
    t = PERIOD_RE.sub(" ", t)
    t = DATE_RE.sub(" ", t)
    t = re.sub(r"\s*\d{1,2}:\d{2}", " ", t)
    t = " ".join(t.split())
    prev = None
    while prev != t:
        prev = t
        t = LEAD_MONTH_RE.sub("", LEAD_NOISE_RE.sub("", NOISE_RE.sub("", t))).strip(" ~-·|")
    t = BRACKET_NUM_RE.sub("", t).strip()
    t = re.sub(r"\s*D-(\d+|day|DAY)\s*$", "", t).strip()
    # "제목 ... 제목" 처럼 같은 문장이 반복되면 앞부분만
    head = t[:15]
    if len(head) >= 10 and t.find(head, 1) > 0:
        t = t[: t.find(head, 1)].strip()
    return t


def resolve_link(a: Tag | None, page_url: str, link_template: str | None = None,
                 row: Tag | None = None) -> str | None:
    """href를 절대 URL로. javascript: 링크면 link_template로 상세 URL을 만들어 봄."""
    href = (a.get("href") or "").strip() if a is not None else ""
    if href and not href.lower().startswith(("javascript", "#")):
        return urljoin(page_url, href)
    if link_template:
        raw = href + " " + ((a.get("onclick") or "") + " " + (a.get("data-onclick") or "") if a is not None else "")
        if row is not None and not re.search(r"\(\s*['\"]", raw):
            raw += " " + (row.get("onclick") or "")
        args = re.findall(r"['\"]([^'\"]+)['\"]", raw) or re.findall(r"\d{3,}", raw)
        if args:
            try:
                return urljoin(page_url, link_template.format(*args))
            except (IndexError, KeyError):
                pass
    return None


def _best_link(row: Tag) -> Tag | None:
    best, best_len = None, 0
    for a in row.find_all("a"):
        text = clean_title(a.get_text(" ") or a.get("title", ""))
        if len(text) > best_len and text not in NAV_WORDS:
            best, best_len = a, len(text)
    return best if best_len >= MIN_TITLE_LEN else None


def _make_item(title, link, posted, deadline, page_url):
    if link:
        link = re.sub(r";jsessionid=[^?#]*", "", link, flags=re.I)  # 접속할 때마다 바뀌는 값 제거
    return {
        "title": title,
        "url": link or page_url,
        "has_own_url": bool(link),
        "posted_date": posted.isoformat() if posted else None,
        "deadline": deadline.isoformat() if deadline else None,
    }


def parse_auto(html: str, page_url: str, link_template: str | None = None,
               parser: str = "lxml") -> list[dict]:
    """공고 목록을 자동으로 찾는다.

    표의 <tr>, 목록의 <li>, 카드형 <div> 중 '제목 링크'를 가진 행들을 부모별로 묶고,
    행 수와 날짜 포함 비율이 가장 높은 묶음을 공고 목록으로 판단한다.
    """
    soup = BeautifulSoup(html, parser)
    for t in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        t.decompose()

    groups: dict[int, list[Tag]] = defaultdict(list)
    parents: dict[int, Tag] = {}
    for row in soup.find_all(["tr", "li", "div", "dl", "article"]):
        if row.name in ("div", "dl", "article"):
            # 카드형 목록: 형제들과 같은 class를 가진 블록만 후보로
            if not row.get("class") or row.find(["tr", "li"]):
                continue
        if _best_link(row) is None:
            continue
        parent = row.parent
        groups[id(parent)].append(row)
        parents[id(parent)] = parent

    best_rows, best_score = [], 0.0
    for pid, rows in groups.items():
        if len(rows) < MIN_ROWS:
            continue
        with_date = sum(1 for r in rows if DATE_RE.search(r.get_text(" ")))
        avg_len = sum(len(clean_title(_best_link(r).get_text(" "))) for r in rows) / len(rows)
        # 날짜가 있는 행이 많고, 제목이 길수록(메뉴가 아닐수록) 높은 점수
        score = len(rows) * (1 + 2 * with_date / len(rows)) * min(avg_len / 15, 2)
        if score > best_score:
            best_rows, best_score = rows, score

    items, seen = [], set()
    for row in best_rows:
        a = _best_link(row)
        title = clean_title(a.get("title") or a.get_text(" "))
        if len(clean_title(a.get_text(" "))) > len(title):
            title = clean_title(a.get_text(" "))
        if title in seen:
            continue
        seen.add(title)
        posted, deadline = extract_dates(row.get_text(" "))
        items.append(_make_item(title, resolve_link(a, page_url, link_template, row),
                                posted, deadline, page_url))
    return items


def parse_selector(html: str, page_url: str, sel: dict, link_template: str | None = None,
                   parser: str = "lxml") -> list[dict]:
    """sites.yaml에서 selectors를 지정한 경우.

    selectors:
      item:  "table.board tbody tr"   # 공고 한 건을 감싸는 요소 (필수)
      title: "td.subject a"           # 제목 (생략 시 item 안의 가장 긴 링크)
      date:  "td.date"                # 날짜가 들어 있는 요소 (생략 시 행 전체에서 찾음)
    """
    soup = BeautifulSoup(html, parser)
    items = []
    for row in soup.select(sel["item"]):
        t_el = row.select_one(sel["title"]) if sel.get("title") else _best_link(row)
        if t_el is None:
            continue
        a = t_el if t_el.name == "a" else (t_el.find("a") or t_el.find_parent("a"))
        if a is None and row.name == "a":
            a = row
        if a is None:
            a = t_el  # <span onclick=...> 처럼 링크 태그 없이 클릭되는 제목
        title = clean_title(t_el.get_text(" ") or (a.get("title", "") if a else ""))
        if not title:
            continue
        d_el = row.select_one(sel["date"]) if sel.get("date") else row
        posted, deadline = extract_dates((d_el or row).get_text(" "))
        items.append(_make_item(title, resolve_link(a, page_url, link_template, row),
                                posted, deadline, page_url))
    return items


def parse_json(body: str, page_url: str, spec: dict) -> list[dict]:
    """사이트가 화면 뒤에서 쓰는 JSON 데이터를 직접 읽을 때.

    json:
      items: content            # 목록이 들어 있는 키 (점으로 구분: data.list)
      title: title
      posted: startDate         # 선택
      deadline: endDate         # 선택
      link: "https://.../{announcementId}"   # 선택, {키} 자리에 값이 들어감
    """
    import json as _json
    data = _json.loads(body)
    for k in str(spec.get("items", "")).split("."):
        if k:
            data = data[k]
    items = []
    for row in data:
        title = clean_title(str(row.get(spec.get("title", "title"), "")))
        if not title:
            continue
        posted, _ = extract_dates(str(row.get(spec.get("posted", ""), "")))
        deadline, _ = extract_dates(str(row.get(spec.get("deadline", ""), "")))
        link = None
        if spec.get("link"):
            try:
                link = urljoin(page_url, spec["link"].format(**row))
            except (KeyError, IndexError):
                link = None
        items.append(_make_item(title, link, posted, deadline, page_url))
    return items


def parse_rss(xml: str, page_url: str) -> list[dict]:
    soup = BeautifulSoup(xml, "xml")
    items = []
    for it in soup.find_all(["item", "entry"]):
        title_el = it.find("title")
        if not title_el:
            continue
        link_el = it.find("link")
        link = None
        if link_el is not None:
            link = link_el.get("href") or link_el.get_text(strip=True)
        date_el = it.find(["pubDate", "published", "updated", "dc:date", "date"])
        posted = None
        if date_el is not None:
            posted, _ = extract_dates(date_el.get_text())
            if posted is None:
                from email.utils import parsedate_to_datetime
                try:
                    posted = parsedate_to_datetime(date_el.get_text(strip=True)).date()
                except (TypeError, ValueError):
                    pass
        desc = it.find(["description", "summary"])
        _, deadline = extract_dates(desc.get_text(" ")) if desc else (None, None)
        items.append(_make_item(clean_title(title_el.get_text()),
                                urljoin(page_url, link) if link else None,
                                posted, deadline, page_url))
    return items
