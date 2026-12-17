"""정부지원과제 공고 모음 — 수집/저장/빌드 CLI

사용법:
  python hub.py run              # 모든 사이트 수집 → 대시보드 생성 (매일 실행)
  python hub.py test <URL>       # 새 사이트를 넣기 전에 공고가 잘 잡히는지 미리보기
  python hub.py build            # 수집 없이 대시보드만 다시 생성
  python hub.py check            # 등록된 모든 사이트가 잘 수집되는지 점검표 출력
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
import urllib3
import yaml

import parsers

ROOT = Path(__file__).resolve().parent
DB_PATH = ROOT / "data" / "notices.db"
CONFIG_PATH = ROOT / "sites.yaml"
KST = timezone(timedelta(hours=9))

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}
DEBUG_DIR = ROOT / "data" / "debug"


def now_kst() -> datetime:
    return datetime.now(KST)


# ---------------------------------------------------------------- 설정
def load_config(path: Path = CONFIG_PATH) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    cfg.setdefault("sites", [])
    cfg.setdefault("interest_keywords", [])
    cfg.setdefault("exclude_keywords", [])
    for s in cfg["sites"]:
        if "name" not in s or "url" not in s:
            raise ValueError(f"sites.yaml: name과 url은 필수입니다 → {s}")
        s.setdefault("type", "auto")
        s.setdefault("category", "")
    return cfg


# ---------------------------------------------------------------- 수집
def fetch(url: str, site: dict, session: requests.Session | None = None) -> str:
    verify = site.get("verify_ssl", True)
    if not verify:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    sess = session or requests.Session()
    headers = {**HEADERS, **site.get("headers", {})}
    if site.get("type") == "json":
        headers["Accept"] = "application/json, text/plain, */*"
    last_err = None
    for attempt in range(3):
        try:
            r = sess.request(
                site.get("method", "GET").upper(), url, headers=headers,
                data=site.get("form"), timeout=25, verify=verify,
            )
            r.raise_for_status()
            if site.get("encoding"):
                r.encoding = site["encoding"]
            elif not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding  # EUC-KR 사이트 대응
            return r.text
        except requests.RequestException as e:
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise last_err


def parse_site(site: dict, body: str, url: str) -> list[dict]:
    kind = site["type"]
    tpl = site.get("link_template")
    if kind == "rss":
        return parsers.parse_rss(body, url)
    if kind == "json":
        return parsers.parse_json(body, url, site.get("json", {}))
    # 1차: 지정한 방법, 2차: 다른 HTML 읽기 방식, 3차: 자동 인식 — 하나라도 되면 사용
    for reader in ("lxml", "html.parser"):
        if site.get("selectors"):
            items = parsers.parse_selector(body, url, site["selectors"], tpl, parser=reader)
        else:
            items = parsers.parse_auto(body, url, tpl, parser=reader)
        if items:
            return items
    if site.get("selectors"):
        return parsers.parse_auto(body, url, tpl, parser="html.parser")
    return []


def _write_debug(site: dict, url: str, body: str, note: str) -> None:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() else "_" for c in site["name"])[:40]
    (DEBUG_DIR / f"{safe}.html").write_text(body, encoding="utf-8")
    import platform, bs4, lxml.etree
    info = [
        f"시각: {now_kst():%Y-%m-%d %H:%M:%S}", f"주소: {url}", f"받은 글자 수: {len(body)}",
        f"메모: {note}", f"선택자: {site.get('selectors')}",
        f"tbody 수: {body.count('<tbody')}, tr 수: {body.count('<tr')}",
        f"python {platform.python_version()} / bs4 {bs4.__version__} / lxml {lxml.etree.LXML_VERSION} libxml2 {lxml.etree.LIBXML_VERSION}",
        "앞부분: " + " ".join(body[:300].split()),
    ]
    (DEBUG_DIR / f"{safe}.txt").write_text("\n".join(info), encoding="utf-8")


RAW_COUNT: dict[str, int] = {}  # 키워드로 거르기 전, 게시판에서 읽은 글 수


def collect_site(site: dict, debug: bool = False) -> list[dict]:
    urls = site["url"] if isinstance(site["url"], list) else [site["url"]]
    items, seen = [], set()
    sess = requests.Session()
    if site.get("warmup", True) and site.get("type") != "rss":
        from urllib.parse import urlsplit
        root = "{0.scheme}://{0.netloc}/".format(urlsplit(urls[0]))
        try:
            sess.get(root, headers=HEADERS, timeout=15, verify=site.get("verify_ssl", True))
        except requests.RequestException:
            pass
        site = {**site, "headers": {"Referer": root, "Sec-Fetch-Site": "same-origin", **site.get("headers", {})}}
    for u in urls:
        body = fetch(u, site, sess)
        got = parse_site(site, body, u)
        if not got:
            time.sleep(3)  # 가끔 다른 화면을 주는 사이트가 있어 한 번 더 받아봄
            body = fetch(u, site, sess)
            got = parse_site(site, body, u)
            if not got and debug:
                _write_debug(site, u, body, "두 번 받아도 0건")
        for it in got:
            if it["title"] not in seen:
                seen.add(it["title"])
                items.append(it)
    RAW_COUNT[site["name"]] = len(items)
    inc = site.get("include_keywords") or []
    exc = site.get("exclude_keywords") or []
    if inc:
        items = [i for i in items if any(k in i["title"] for k in inc)]
    if exc:
        items = [i for i in items if not any(k in i["title"] for k in exc)]
    return items


# ---------------------------------------------------------------- 저장
SCHEMA = """
CREATE TABLE IF NOT EXISTS notices (
  id TEXT PRIMARY KEY,
  site TEXT NOT NULL,
  title TEXT NOT NULL,
  url TEXT,
  posted_date TEXT,
  deadline TEXT,
  first_seen TEXT NOT NULL,      -- 처음 발견한 날짜(KST, YYYY-MM-DD)
  last_seen TEXT NOT NULL,
  baseline INTEGER DEFAULT 0     -- 사이트를 처음 등록했을 때 이미 있던 공고
);
CREATE TABLE IF NOT EXISTS site_status (
  site TEXT PRIMARY KEY,
  url TEXT,
  last_run TEXT,
  last_success TEXT,
  last_count INTEGER,
  new_count INTEGER,
  error TEXT
);
CREATE TABLE IF NOT EXISTS runs (run_at TEXT PRIMARY KEY, run_date TEXT);
"""


def db_connect(path: Path = DB_PATH) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    # 예전 버전에서 주소만 달라 두 번 저장된 공고 정리 (처음 저장된 것만 남김)
    con.execute("DELETE FROM notices WHERE rowid NOT IN "
                "(SELECT MIN(rowid) FROM notices GROUP BY site, title)")
    # 중소벤처기업부: 예전 버전이 등록일을 마감일로 잘못 저장한 것 정리 (이 게시판엔 마감일 칸이 없음)
    con.execute("UPDATE notices SET deadline=NULL WHERE site='중소벤처기업부' AND deadline=posted_date")
    con.commit()
    return con


def notice_id(site_name: str, item: dict) -> str:
    # 상세 URL이 있으면 URL로, 없으면(자바스크립트 링크) 제목으로 같은 공고를 판별
    key = item["url"] if item["has_own_url"] else item["title"]
    return hashlib.sha1(f"{site_name}|{key}".encode()).hexdigest()[:16]


def save_items(con, site_name: str, items: list[dict], today: str) -> int:
    known = con.execute("SELECT COUNT(*) FROM notices WHERE site=?", (site_name,)).fetchone()[0]
    ran_before = con.execute("SELECT last_success FROM site_status WHERE site=?", (site_name,)).fetchone()
    # 처음 수집하는 사이트일 때만 기존 공고를 '이미 있던 것'으로 기록
    baseline = 1 if known == 0 and not (ran_before and ran_before[0]) else 0
    new = 0
    for it in items:
        nid = notice_id(site_name, it)
        cur = con.execute(
            "UPDATE notices SET last_seen=?, deadline=CASE WHEN ? IS NOT NULL THEN ? "
            "WHEN deadline = posted_date THEN NULL ELSE deadline END WHERE id=?",
            (today, it["deadline"], it["deadline"], nid))
        if cur.rowcount == 0:
            # 주소만 바뀐 같은 공고(접속 정보가 붙는 사이트 등)는 제목으로 알아봄
            cur = con.execute("UPDATE notices SET last_seen=?, url=? WHERE site=? AND title=?",
                              (today, it["url"], site_name, it["title"]))
        if cur.rowcount == 0:
            con.execute(
                "INSERT INTO notices VALUES (?,?,?,?,?,?,?,?,?)",
                (nid, site_name, it["title"], it["url"], it["posted_date"],
                 it["deadline"], today, today, baseline),
            )
            new += 1
    return 0 if baseline else new


def run(cfg: dict, con) -> None:
    now = now_kst()
    today = now.date().isoformat()
    stamp = now.isoformat(timespec="seconds")
    global_exc = cfg["exclude_keywords"]
    for site in cfg["sites"]:
        if site.get("enabled") is False:
            continue
        name = site["name"]
        try:
            items = collect_site(site)
            if global_exc:
                items = [i for i in items if not any(k in i["title"] for k in global_exc)]
            if not items and RAW_COUNT.get(name, 0) == 0:
                raise RuntimeError("공고를 하나도 찾지 못했습니다 (사이트 구조 확인 필요: python hub.py test URL)")
            new = save_items(con, name, items, today)
            con.execute("INSERT OR REPLACE INTO site_status VALUES (?,?,?,?,?,?,NULL)",
                        (name, str(site["url"]), stamp, stamp, len(items), new))
            print(f"  ✓ {name}: {len(items)}건 확인, 신규 {new}건")
        except Exception as e:  # 한 사이트가 실패해도 나머지는 계속
            prev = con.execute("SELECT last_success FROM site_status WHERE site=?", (name,)).fetchone()
            con.execute("INSERT OR REPLACE INTO site_status VALUES (?,?,?,?,?,?,?)",
                        (name, str(site["url"]), stamp, prev[0] if prev else None, 0, 0,
                         f"{type(e).__name__}: {e}"[:300]))
            print(f"  ✗ {name}: {e}", file=sys.stderr)
        con.commit()
    con.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (stamp, today))
    con.commit()


# ---------------------------------------------------------------- 대시보드 데이터
def export_data(cfg: dict, con, keep_days: int = 120) -> dict:
    cutoff = (now_kst().date() - timedelta(days=keep_days)).isoformat()
    rows = con.execute(
        "SELECT site,title,url,posted_date,deadline,first_seen,baseline FROM notices "
        "WHERE first_seen >= ? OR deadline >= date('now') ORDER BY first_seen DESC, posted_date DESC",
        (cutoff,),
    ).fetchall()
    last = con.execute("SELECT run_at, run_date FROM runs ORDER BY run_at DESC LIMIT 1").fetchone()
    status = con.execute("SELECT * FROM site_status").fetchall()
    active = {s["name"] for s in cfg["sites"] if s.get("enabled") is not False}
    cat = {s["name"]: s["category"] for s in cfg["sites"]}
    used = list(dict.fromkeys(s["category"] for s in cfg["sites"] if s["category"]))
    order = [c for c in cfg.get("category_order") or [] if c in used]
    categories = order + [c for c in used if c not in order]
    return {
        "generated_at": last["run_at"] if last else now_kst().isoformat(timespec="seconds"),
        "run_date": last["run_date"] if last else now_kst().date().isoformat(),
        "interest_keywords": cfg["interest_keywords"],
        "categories": categories,
        "sites": [{**dict(r), "category": cat.get(r["site"], "")} for r in status if r["site"] in active],
        "notices": [{**dict(r), "category": cat.get(r["site"], "")} for r in rows if r["site"] in active],
    }


def build(cfg: dict, con, out_dir: Path = ROOT / "docs") -> Path:
    data = export_data(cfg, con)
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tpl = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = tpl.replace("/*__DATA__*/null", payload).replace("__TITLE__", cfg.get("title", "정부지원과제 공고 모음"))
    out = out_dir / "index.html"
    out.write_text(html, encoding="utf-8")
    return out


# ---------------------------------------------------------------- 인터넷 연결 확인
def wait_for_network(cfg: dict, max_minutes: int = 15, interval: int = 20) -> bool:
    """수집할 사이트 주소를 찾을 수 있을 때까지 기다림.

    컴퓨터가 막 켜졌을 때는 와이파이가 붙기 전에 예약 작업이 먼저 시작될 수 있음.
    """
    import socket
    from urllib.parse import urlsplit
    hosts = []
    for s in cfg["sites"]:
        if s.get("enabled") is False:
            continue
        u = s["url"][0] if isinstance(s["url"], list) else s["url"]
        h = urlsplit(u).hostname
        if h and h not in hosts:
            hosts.append(h)
        if len(hosts) >= 3:
            break
    deadline = time.time() + max_minutes * 60
    waited = False
    while True:
        for h in hosts:
            try:
                socket.getaddrinfo(h, 443)
                if waited:
                    print("  인터넷 연결 확인 — 수집을 시작합니다")
                return True
            except OSError:
                pass
        if time.time() >= deadline:
            return False
        if not waited:
            print(f"  인터넷에 아직 연결되지 않았어요. 최대 {max_minutes}분 기다립니다...", flush=True)
            waited = True
        time.sleep(interval)


# ---------------------------------------------------------------- CLI
def cmd_test(url: str, cfg: dict) -> None:
    site = next((s for s in cfg["sites"] if s["url"] == url), {"name": "test", "url": url, "type": "auto"})
    items = collect_site(site)
    print(f"\n{len(items)}건 발견 — {url}\n")
    for i in items[:30]:
        dl = f"  마감 {i['deadline']}" if i["deadline"] else ""
        link = "" if i["has_own_url"] else "  (상세링크 없음)"
        print(f"  [{i['posted_date'] or '날짜?'}] {i['title'][:70]}{dl}{link}")
    if items and not any(i["has_own_url"] for i in items):
        print("\n※ 상세 링크가 javascript 방식이라 목록 페이지로 연결됩니다. "
              "README의 'link_template' 항목을 참고하세요.")


def cmd_check(cfg: dict) -> None:
    """모든 사이트를 한 번씩 수집해 보고 결과표를 출력 (DB에는 저장하지 않음)."""
    lines = []
    for site in cfg["sites"]:
        if site.get("enabled") is False:
            lines.append(f"  -  {site['name']}: 비활성(enabled: false)")
            continue
        try:
            items = collect_site(site, debug=True)
            items = [i for i in items if not any(k in i["title"] for k in cfg["exclude_keywords"])]
            if not items and RAW_COUNT.get(site["name"], 0) > 0:
                lines.append(f"  ✓  {site['name']}: 0건 (게시판 글 {RAW_COUNT[site['name']]}건을 읽었지만 지금은 조건에 맞는 공고가 없음)")
                print(lines[-1], flush=True)
                continue
            if not items:
                lines.append(f"  ✗  {site['name']}: 0건 — 목록 주소/selectors 확인 필요")
                print(lines[-1], flush=True)
                continue
            dated = sum(1 for i in items if i["posted_date"])
            linked = sum(1 for i in items if i["has_own_url"])
            first = items[0]["title"][:45]
            warn = "" if dated and linked else "  ⚠️ " + ("날짜 없음 " if not dated else "") + ("상세링크 없음" if not linked else "")
            lines.append(f"  ✓  {site['name']}: {len(items)}건 (예: {first}){warn}")
        except Exception as e:
            lines.append(f"  ✗  {site['name']}: {type(e).__name__}: {str(e)[:80]}")
        print(lines[-1], flush=True)
    report = ROOT / "data" / "check_report.txt"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(f"점검 시각 {now_kst():%Y-%m-%d %H:%M}\n" + "\n".join(lines), encoding="utf-8")
    print(f"\n결과 저장: {report}")
    if DEBUG_DIR.exists():
        print(f"0건인 사이트의 원본 화면은 {DEBUG_DIR} 폴더에 저장했어요.")


def main() -> None:
    ap = argparse.ArgumentParser(description="정부지원과제 공고 모음")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("build")
    sub.add_parser("check")
    t = sub.add_parser("test")
    t.add_argument("url")
    args = ap.parse_args()

    cfg = load_config()
    if args.cmd == "test":
        return cmd_test(args.url, cfg)
    if args.cmd == "check":
        return cmd_check(cfg)
    con = db_connect()
    if args.cmd == "run":
        print(f"[{now_kst():%Y-%m-%d %H:%M}] 수집 시작 — {len(cfg['sites'])}개 사이트")
        if not wait_for_network(cfg):
            print("  ✗ 15분 동안 인터넷에 연결되지 않아 이번 수집은 건너뜁니다. (이전 화면은 그대로 둠)")
            sys.exit(2)
        run(cfg, con)
    out = build(cfg, con)
    print(f"대시보드 생성: {out}")


if __name__ == "__main__":
    main()
