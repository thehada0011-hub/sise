"""예비 통로: 도매시장 통합홈페이지(at.agromarket.kr) 실시간 경매현황에서 즐겨찾기 품목을 받는다.

공공데이터포털이 고장 나 하루치를 하나도 못 받은 날에만 collector.py가 부른다.
웹 화면이라 한 쪽에 50건씩만 나오므로 전국 전체가 아니라 즐겨찾기 품목(품목 단위, 전국)만 받는다.
포털이 복구되면 다음 수집 때 시장별로 통째로 다시 받아 이 자료를 덮어쓴다.

사용법(직접 실행):
  py agromarket.py --date 2026-12-02
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

import collector as c

BASE = "https://at.agromarket.kr"
LIST_URL = f"{BASE}/domeinfo/sanRealtime.do"
SMALL_URL = f"{BASE}/domeinfo/danqRealtime/small.json"
PAGE_ROWS = 50          # 사이트가 한 쪽에 보여주는 건수 (더 크게 요청해도 50건)
MAX_PAGES = 400         # 한 품목 하루치 상한 (안전장치)
FAVORITES_PATH = c.BASE_DIR / "favorites.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (sise price collector)"}

log = logging.getLogger("collector")

# 표 열 순서: 거래일자 | 경락일시 | 도매시장 | 법인 | 매매구분 | 부류 | 품목 | 품종 | 출하지 | 단량 | 수량 | 단량당 경락가(원)
COLS = ("trd_date", "scsbd_dt", "market", "corp", "trd_se", "large", "mid", "small", "origin", "unit", "qty", "price")


class FirstTable(HTMLParser):
    """페이지의 첫 번째 표(경매 목록) tbody 행만 모은다."""

    def __init__(self):
        super().__init__()
        self.depth = 0          # 첫 표 안의 table 중첩 깊이
        self.done = False
        self.in_body = False
        self.row: list[str] | None = None
        self.cell: list[str] | None = None
        self.rows: list[list[str]] = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "table":
            self.depth += 1
        elif self.depth == 1 and tag == "tbody":
            self.in_body = True
        elif self.in_body and tag == "tr":
            self.row = []
        elif self.row is not None and tag in ("td", "th"):
            self.cell = []

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == "table":
            self.depth -= 1
            if self.depth == 0:
                self.done = True
        elif tag == "tbody":
            self.in_body = False
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if len(self.row) == len(COLS):
                self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def get(url: str, params: dict) -> str:
    full = f"{url}?{urllib.parse.urlencode(params)}"
    last = None
    for attempt in range(1, c.RETRIES + 1):
        try:
            req = urllib.request.Request(full, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=c.REQUEST_TIMEOUT) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as e:  # 네트워크 오류는 잠깐 쉬고 다시
            last = e
            log.warning("통합홈페이지 요청 실패(%d/%d): %s", attempt, c.RETRIES, e)
            time.sleep(2 * attempt)
    raise c.ApiError(f"통합홈페이지 오류: {last}")


def fetch_lots(trd_date: str, large_cd: str, mid_cd: str) -> list[dict]:
    """한 품목의 하루치 낙찰 건을 모든 쪽에서 모은다."""
    lots: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        html = get(LIST_URL, {"pageNo": page, "saledate": trd_date, "whsalCd": "", "cmpCd": "", "mmCd": "",
                              "largeCd": large_cd, "midCd": mid_cd, "smallCd": "", "sanCd": "",
                              "pageSize": PAGE_ROWS})
        parser = FirstTable()
        parser.feed(html)
        # 자료가 없을 때는 안내 문구 한 줄만 있다
        rows = [dict(zip(COLS, r)) for r in parser.rows if r[0] == trd_date]
        lots.extend(rows)
        if len(rows) < PAGE_ROWS:
            break
        time.sleep(0.2)  # 사이트에 부담을 주지 않게 천천히
    return lots


def lookups(conn: sqlite3.Connection) -> dict:
    """화면에는 이름만 나오므로 기존 DB에서 이름 -> 코드를 찾아 둔다."""
    q = lambda sql: conn.execute(sql).fetchall()
    return {
        "market": {n: cd for cd, n in q("SELECT DISTINCT whsl_mrkt_cd, whsl_mrkt_nm FROM trades")}
                  | {n: cd for cd, n in c.load_markets().items()},
        "corp": {(m, n): cd for m, n, cd in q("SELECT DISTINCT whsl_mrkt_cd, corp_nm, corp_cd FROM trades")},
        "unit": {n: cd for cd, n in q("SELECT DISTINCT unit_cd, unit_nm FROM trades WHERE unit_cd IS NOT NULL")},
        "pkg": {n: cd for cd, n in q("SELECT DISTINCT pkg_cd, pkg_nm FROM trades WHERE pkg_cd IS NOT NULL")},
    }


UNIT_RE = re.compile(r"^([\d.]+)\s*([A-Za-z가-힣]+)\s*(.*)$")


def to_api_rows(lots: list[dict], codes: dict, large_cd: str, mid_cd: str, small_codes: dict) -> list[dict]:
    """낙찰 건을 실시간 API와 같은 모양으로 바꾼다 (aggregate_live에 그대로 넣을 수 있게)."""
    out = []
    for lot in lots:
        m = UNIT_RE.match(lot["unit"])
        market_cd = codes["market"].get(lot["market"])
        if not m or not market_cd:
            continue
        unit_qty, unit_nm, pkg_nm = m.group(1), m.group(2), m.group(3).strip() or None
        out.append({
            "whsl_mrkt_cd": market_cd, "whsl_mrkt_nm": lot["market"],
            "corp_cd": codes["corp"].get((market_cd, lot["corp"])), "corp_nm": lot["corp"],
            "gds_lclsf_cd": large_cd, "gds_lclsf_nm": lot["large"],
            "gds_mclsf_cd": mid_cd, "gds_mclsf_nm": lot["mid"],
            "gds_sclsf_cd": small_codes.get(lot["small"]), "gds_sclsf_nm": lot["small"],
            "trd_se": lot["trd_se"],
            "unit_qty": unit_qty, "unit_cd": codes["unit"].get(unit_nm), "unit_nm": unit_nm,
            "pkg_cd": codes["pkg"].get(pkg_nm), "pkg_nm": pkg_nm,
            "qty": lot["qty"].replace(",", ""), "scsbd_prc": lot["price"].replace(",", ""),
        })
    return out


def favorite_items(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """즐겨찾기 품목의 (부류코드, 품목코드, 품목명). 품종이 아니라 품목 통째로 받는다."""
    favs = json.loads(FAVORITES_PATH.read_text(encoding="utf-8")) if FAVORITES_PATH.exists() else []
    out = []
    for name in dict.fromkeys(f["item"] for f in favs):
        r = conn.execute(
            "SELECT gds_lclsf_cd, gds_mclsf_cd FROM trades WHERE gds_mclsf_nm = ? AND gds_lclsf_cd IS NOT NULL "
            "ORDER BY trd_clcln_ymd DESC LIMIT 1", (name,)).fetchone()
        if r:
            out.append((r[0], r[1], name))
        else:
            log.warning("즐겨찾기 품목 코드를 찾지 못함: %s", name)
    return out


FALLBACK_DIR = c.BASE_DIR / "fallback"


def load_fallback(trd_date: str) -> dict:
    """PC가 받아 저장소에 올려 둔 품목별 자료. 통합홈페이지가 해외(클라우드) 접속을 막아서 쓴다."""
    path = FALLBACK_DIR / f"{trd_date}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_fallback(trd_date: str, saved: dict) -> None:
    if not saved:
        return
    FALLBACK_DIR.mkdir(exist_ok=True)
    data = {**load_fallback(trd_date), **saved}
    (FALLBACK_DIR / f"{trd_date}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def collect_web(conn: sqlite3.Connection, trd_date: str) -> int:
    """즐겨찾기 품목을 통합홈페이지에서 받아 그 날짜·품목 자료를 바꿔 넣는다. 받은 낙찰 건수를 돌려준다.

    통합홈페이지에 접속하지 못하면(클라우드) PC가 올려 둔 fallback/날짜.json 을 대신 쓴다.
    """
    codes = lookups(conn)
    stored = load_fallback(trd_date)
    saved: dict = {}
    lots_total = 0
    for large_cd, mid_cd, name in favorite_items(conn):
        try:
            small = json.loads(get(SMALL_URL, {"saledate": trd_date, "whsalCd": "", "cmpCd": "",
                                               "largeCd": large_cd, "midCd": mid_cd}) or "[]")
            small_codes = {s["smallName"]: s["smallCd"] for s in small or []}
            lots = fetch_lots(trd_date, large_cd, mid_cd)
            rows = c.aggregate_live(to_api_rows(lots, codes, large_cd, mid_cd, small_codes), trd_date)
            if rows:
                saved[name] = {"lots": len(lots), "rows": rows}
            source = "통합홈페이지"
        except (c.ApiError, ValueError) as e:
            if name not in stored:
                log.error("%s %s 통합홈페이지 수집 실패: %s", trd_date, name, e)
                continue
            lots, rows = [None] * stored[name]["lots"], stored[name]["rows"]
            source = "PC가 올린 파일"
        if not rows:
            continue
        with conn:
            conn.execute("DELETE FROM trades WHERE trd_clcln_ymd = ? AND gds_lclsf_cd = ? AND gds_mclsf_cd = ?",
                         (trd_date, large_cd, mid_cd))
        c.insert_rows(conn, rows, src="live")
        lots_total += len(lots)
        log.info("%s %s: %s %d건 (낙찰 %d건)", trd_date, name, source, len(rows), len(lots))
    save_fallback(trd_date, saved)
    if lots_total:
        # 평일 경매일로 인정받게 수집 기록에 낙찰 건수를 남긴다 (포털 복구 후 다시 받으면 실제 건수로 바뀐다)
        with conn:
            old = conn.execute("SELECT rows FROM collect_log WHERE trd_date = ?", (trd_date,)).fetchone()
            conn.execute(
                "INSERT OR REPLACE INTO collect_log VALUES (?, ?, ?, ?)",
                (trd_date, max(lots_total, old[0] if old else 0), 0, c.datetime.now().isoformat(timespec="seconds")),
            )
    return lots_total


def push_fallback(message: str = "통합홈페이지 예비 자료 갱신", paths: tuple = ("fallback",)) -> None:
    """PC에서: 새로 받은 fallback 파일(과 PC가 만든 앱 화면 site_pc)을 GitHub에 올린다.
    올라가면 클라우드가 부모님 앱을 다시 배포한다."""
    import os
    import subprocess
    paths = [p for p in paths if (c.BASE_DIR / p).exists()]
    if os.environ.get("GITHUB_ACTIONS") or not paths:
        return
    git = lambda *a: subprocess.run(["git", *a], cwd=c.BASE_DIR, capture_output=True, text=True, encoding="utf-8")
    git("add", "-A", "--", *paths)
    if not git("diff", "--cached", "--quiet", "--", *paths).returncode:
        return  # 바뀐 게 없음
    git("commit", "-m", message, "--", *paths)
    git("pull", "--rebase", "-q")
    r = git("push", "-q")
    if r.returncode:
        log.error("예비 자료 올리기 실패: %s", r.stderr.strip()[:300])
    else:
        log.info("예비 자료를 GitHub에 올렸습니다 (부모님 앱 갱신 시작)")


SITE_BRANCH = "site-pc"


def push_site(site_dir, message: str = "PC 화면 갱신") -> None:
    """PC에서: export_static로 만든 앱 화면(시세 자료 포함)을 GitHub의 배포 전용 브랜치(site-pc)에 덮어써 올린다.
    main 브랜치와 작업 폴더는 건드리지 않고, 매번 이력 없는 커밋 하나로 강제 push해 저장소가 계속 커지지 않게 한다.
    site-pc에 push되면 daily.yml이 그 화면을 바로 GitHub Pages로 배포한다."""
    import os
    import subprocess
    from pathlib import Path
    site_dir = Path(site_dir)
    if os.environ.get("GITHUB_ACTIONS") or not (site_dir / "data" / "simple.json").exists():
        return
    index = c.BASE_DIR / ".git" / "site-pc.index"
    index.unlink(missing_ok=True)
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}

    def git(*a):
        return subprocess.run(["git", *a], cwd=c.BASE_DIR, capture_output=True, text=True, encoding="utf-8", env=env)

    r = git("--work-tree", str(site_dir), "add", "-A", "-f", ".")
    if r.returncode == 0:
        r = git("write-tree")
    if r.returncode == 0:
        r = git("commit-tree", r.stdout.strip(), "-m", message)
    if r.returncode == 0:
        r = git("push", "-f", "-q", "origin", f"{r.stdout.strip()}:refs/heads/{SITE_BRANCH}")
    index.unlink(missing_ok=True)
    if r.returncode:
        log.error("앱 화면 올리기 실패: %s", r.stderr.strip()[:300])
        return
    log.info("앱 화면을 GitHub(%s)에 올렸습니다", SITE_BRANCH)
    # site-pc push만으로는 배포가 시작되지 않으므로 main의 배포를 직접 시작시킨다
    r = subprocess.run(["gh", "workflow", "run", "daily.yml", "--ref", "main", "-f", "pc_only=true"],
                       cwd=c.BASE_DIR, capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        log.error("배포 시작 실패 (gh workflow run): %s", (r.stderr or r.stdout).strip()[:300])
    else:
        log.info("GitHub 배포를 시작했습니다 (PC 화면)")


def main() -> None:
    p = argparse.ArgumentParser(description="통합홈페이지에서 즐겨찾기 품목 실시간 경매가 받기")
    p.add_argument("--date", required=True, help="YYYY-MM-DD")
    args = p.parse_args()
    c.setup_logging()
    conn = c.open_db()
    n = collect_web(conn, args.date)
    log.info("== %s 통합홈페이지 낙찰 %d건", args.date, n)
    conn.close()


if __name__ == "__main__":
    main()
