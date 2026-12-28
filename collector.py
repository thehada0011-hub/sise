"""전국 공영도매시장(공판장 포함) 정산 경락가격 수집기.

데이터 출처: 공공데이터포털 - 한국농수산식품유통공사_전국 공영도매시장 정산정보
  https://www.data.go.kr/data/15141809/openapi.do

사용법:
  py collector.py                 # 최근 3일치 수집(기본값, 늦게 올라온 정산분까지 다시 받음)
  py collector.py --days 7        # 최근 7일치
  py collector.py --date 2026-09-29
  py collector.py --from 2026-09-01 --to 2026-09-29   # 기간 백필
  py collector.py --refresh-markets                   # 도매시장 코드 목록 다시 찾기
"""

from __future__ import annotations

import argparse
import http.client
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
EXCEL_DIR = BASE_DIR / "엑셀"
LOG_DIR = BASE_DIR / "logs"
DB_PATH = DATA_DIR / "prices.db"
MARKETS_PATH = DATA_DIR / "markets.json"
ENV_PATH = BASE_DIR / ".env"

SETTLEMENT_URL = "https://apis.data.go.kr/B552845/katSale/trades"
REALTIME_URL = "https://apis.data.go.kr/B552845/katRealTime2/trades2"

PAGE_SIZE = 1000
REQUEST_TIMEOUT = 30
RETRIES = 3
# 한꺼번에 받을 수. 서버가 멀리(해외) 있으면 한 건씩 받을 때 하루치에 십여 분이 걸려서 나눠 받는다.
PARALLEL_MARKETS = 6
PARALLEL_PAGES = 4
_api_slots = threading.BoundedSemaphore(8)  # 포털에 동시에 거는 요청 수 상한

# API 응답 필드 -> 엑셀/대시보드에 쓰는 한글 이름 (응답 순서 그대로)
FIELDS = {
    "trd_clcln_ymd": "정산일자",
    "whsl_mrkt_cd": "도매시장코드",
    "whsl_mrkt_nm": "도매시장",
    "corp_cd": "법인코드",
    "corp_nm": "법인(공판장)",
    "gds_lclsf_cd": "대분류코드",
    "gds_lclsf_nm": "대분류",
    "gds_mclsf_cd": "품목코드",
    "gds_mclsf_nm": "품목",
    "gds_sclsf_cd": "품종코드",
    "gds_sclsf_nm": "품종",
    "trd_se": "매매구분",
    "unit_qty": "단위물량",
    "unit_cd": "단위코드",
    "unit_nm": "단위",
    "pkg_cd": "포장코드",
    "pkg_nm": "포장",
    "sz_cd": "크기코드",
    "sz_nm": "크기",
    "grd_cd": "등급코드",
    "grd_nm": "등급",
    "plor_cd": "산지코드",
    "plor_nm": "산지",
    "unit_tot_qty": "총물량",
    "totprc": "총금액",
    "lwprc": "최저가",
    "hgprc": "최고가",
    "avgprc": "평균가",
}
NUMERIC_FIELDS = {"unit_qty", "unit_tot_qty", "totprc", "lwprc", "hgprc", "avgprc"}

log = logging.getLogger("collector")


class ApiError(Exception):
    pass


# ---------------------------------------------------------------- 설정

def load_api_key() -> str:
    # GitHub Actions에서는 저장소 비밀 설정(Secrets)이 환경변수로 들어온다
    key = os.environ.get("API_KEY", "").strip()
    if not key and ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("API_KEY="):
                key = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not key or key == "여기에_인증키_붙여넣기":
        sys.exit(
            "API 키가 없습니다. .env 파일의 API_KEY= 뒤에 공공데이터포털 인증키를 붙여넣으세요.\n"
            f"  파일 위치: {ENV_PATH}"
        )
    # 포털의 'Encoding' 키를 붙여넣어도 동작하도록 한 번 풀어준다 (이중 인코딩 방지)
    if "%" in key:
        key = urllib.parse.unquote(key)
    return key


def setup_logging() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    file_handler = logging.FileHandler(LOG_DIR / "collect.log", encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    log.setLevel(logging.INFO)
    log.addHandler(file_handler)
    log.addHandler(console)


# ---------------------------------------------------------------- API 호출

def call_api(url: str, key: str, params: dict) -> dict:
    """한 페이지를 요청해 body(dict)를 돌려준다. 일시 오류는 재시도."""
    query = urllib.parse.urlencode({"serviceKey": key, "returnType": "json", **params})
    full_url = f"{url}?{query}"
    last_err: Exception | None = None
    for attempt in range(1, RETRIES + 1):
        try:
            # timeout은 한 번 읽을 때마다 걸려서, 서버가 조금씩 흘려 보내면 수십 분을 기다리게 된다
            # (12/18 아침 한 요청이 28분 멈춤). 요청 하나 전체에도 상한을 둔다.
            chunks = []
            with _api_slots, urllib.request.urlopen(full_url, timeout=REQUEST_TIMEOUT) as resp:
                deadline = time.monotonic() + REQUEST_TIMEOUT * 3
                while chunk := resp.read(65536):
                    chunks.append(chunk)
                    if time.monotonic() > deadline:
                        raise TimeoutError("응답이 너무 느림")
                if resp.length:  # 약속한 길이만큼 못 받고 끊김
                    raise http.client.IncompleteRead(b"", resp.length)
            raw = b"".join(chunks).decode("utf-8")
            break
        except urllib.error.HTTPError as e:
            # 4xx(잘못된 요청·인증 오류)는 다시 보내도 같으므로 바로 알린다
            if e.code < 500:
                detail = e.read().decode("utf-8", "replace")[:300]
                raise ApiError(f"HTTP {e.code}: {detail}")
            last_err = e
            log.warning("요청 실패(%d/%d): %s", attempt, RETRIES, e)
            time.sleep(2 * attempt)
        except (OSError, http.client.HTTPException) as e:
            # URLError·시간 초과뿐 아니라, 받는 도중 연결이 끊긴 것(IncompleteRead·ConnectionReset)도 다시 시도한다
            last_err = e
            log.warning("요청 실패(%d/%d): %s", attempt, RETRIES, e)
            time.sleep(2 * attempt)
    else:
        raise ApiError(f"네트워크 오류: {last_err}")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # 인증키 오류 등은 XML로 떨어지는 경우가 있다
        raise ApiError(f"JSON이 아닌 응답: {raw[:300]}")

    # 공공데이터포털 게이트웨이 오류(서버 장애·인증 오류·호출 한도 초과)는 이 모양으로 온다.
    # 빈 결과로 받아들이면 멀쩡한 데이터를 0건으로 덮어쓰므로 반드시 오류로 처리한다.
    gateway = data.get("OpenAPI_ServiceResponse")
    if gateway is not None:
        msg = gateway.get("cmmMsgHeader") or {}
        raise ApiError(f"공공데이터포털 오류 {msg.get('returnReasonCode')}: {msg.get('returnAuthMsg') or msg.get('errMsg')}")

    response = data.get("response", data)
    header = response.get("header", {})
    code = str(header.get("resultCode", ""))
    if code not in ("00", "0", "000", "INFO-000", ""):
        raise ApiError(f"API 오류 {code}: {header.get('resultMsg')}")
    return response.get("body", {}) or {}


def body_items(body: dict) -> list[dict]:
    items = body.get("items") or {}
    if isinstance(items, list):
        return items
    item = items.get("item") if isinstance(items, dict) else None
    if item is None:
        return []
    return item if isinstance(item, list) else [item]


def fetch_all(url: str, key: str, cond: dict, selectable: str | None = None) -> list[dict]:
    """조건에 맞는 모든 페이지를 받아온다."""
    def get_page(page: int) -> tuple[list[dict], int]:
        params = {"pageNo": page, "numOfRows": PAGE_SIZE, **cond}
        if selectable:
            params["selectable"] = selectable
        body = call_api(url, key, params)
        return body_items(body), int(body.get("totalCount") or 0)

    items, total = get_page(1)
    rows = list(items)
    if not items or len(rows) >= total:
        return rows
    last = -(-total // PAGE_SIZE)
    with ThreadPoolExecutor(PARALLEL_PAGES) as pool:
        for items, total in pool.map(get_page, range(2, last + 1)):
            rows.extend(items)
    # 받는 사이에 경매가 더 올라와 늘었으면 이어서 받는다
    while items and len(rows) < total:
        last += 1
        items, total = get_page(last)
        rows.extend(items)
    return rows


# ---------------------------------------------------------------- 도매시장 목록

def load_markets() -> dict[str, str]:
    if MARKETS_PATH.exists():
        return json.loads(MARKETS_PATH.read_text(encoding="utf-8"))
    return {}


def save_markets(markets: dict[str, str]) -> None:
    DATA_DIR.mkdir(exist_ok=True)
    MARKETS_PATH.write_text(
        json.dumps(dict(sorted(markets.items())), ensure_ascii=False, indent=2), encoding="utf-8"
    )


def discover_markets(key: str, trading_days: int = 2, max_back: int = 7) -> dict[str, str]:
    """실시간 경매 API(시장코드 선택값)에서 거래가 있었던 도매시장 코드를 모은다.

    하루 경매가 수만 건이라(한 번에 1,000건씩) 거래가 있던 최근 며칠만 훑는다.
    """
    found = load_markets()
    scanned = 0
    for offset in range(1, max_back + 1):
        if scanned >= trading_days:
            break
        d = (date.today() - timedelta(days=offset)).isoformat()
        try:
            rows = fetch_all(
                REALTIME_URL,
                key,
                {"cond[trd_clcln_ymd::EQ]": d, "cond[scsbd_dt::LIKE]": d},
                selectable="whsl_mrkt_cd,whsl_mrkt_nm",
            )
        except ApiError as e:
            log.warning("%s 시장 목록 조회 실패: %s", d, e)
            continue
        if rows:
            scanned += 1
        before = len(found)
        for r in rows:
            if r.get("whsl_mrkt_cd"):
                found[str(r["whsl_mrkt_cd"])] = r.get("whsl_mrkt_nm") or ""
        log.info("%s 기준 도매시장 %d곳 확인 (새로 %d곳)", d, len(found), len(found) - before)
    if found:
        save_markets(found)
    return found


# ---------------------------------------------------------------- 저장

def open_db() -> sqlite3.Connection:
    DATA_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cols = ", ".join(
        f"{f} {'REAL' if f in NUMERIC_FIELDS else 'TEXT'}" for f in FIELDS
    )
    conn.execute(f"CREATE TABLE IF NOT EXISTS trades ({cols})")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_date ON trades(trd_clcln_ymd, whsl_mrkt_cd)")
    conn.execute("CREATE INDEX IF NOT EXISTS ix_item ON trades(gds_mclsf_nm, gds_sclsf_nm)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS collect_log ("
        "trd_date TEXT PRIMARY KEY, rows INTEGER, markets INTEGER, collected_at TEXT)"
    )
    # 낙찰 한 건씩 (실시간 경매 자료 그대로): 누가 어디서 몇 상자를 냈고 얼마에 팔렸는지. 최근 LOTS_KEEP_DAYS일만 둔다.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lots (trd_clcln_ymd TEXT, whsl_mrkt_cd TEXT, whsl_mrkt_nm TEXT, corp_nm TEXT,"
        " gds_mclsf_nm TEXT, gds_sclsf_nm TEXT, unit_qty REAL, unit_nm TEXT, plor_nm TEXT, spm_no TEXT,"
        " scsbd_dt TEXT, qty REAL, prc REAL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS ix_lots ON lots(whsl_mrkt_cd, trd_clcln_ymd)")
    # src: NULL = 정산 자료, 'live' = 정산 전 실시간 경매 낙찰가를 모은 임시 자료
    cols_now = [r[1] for r in conn.execute("PRAGMA table_info(trades)")]
    if "src" not in cols_now:
        conn.execute("ALTER TABLE trades ADD COLUMN src TEXT")
    # bad: 1 = 같은 날 같은 품목 가격과 너무 동떨어진 거래 (입력 실수로 보고 평균·최저가 계산에서 뺀다)
    if "bad" not in cols_now:
        conn.execute("ALTER TABLE trades ADD COLUMN bad INTEGER")
        for (d,) in conn.execute("SELECT DISTINCT trd_clcln_ymd FROM trades").fetchall():
            flag_outliers(conn, d)
    # 이미 저장된 자료의 품종 이름도 합친다 (VARIETY_ALIAS 참고)
    with conn:
        for (item, old), new in VARIETY_ALIAS.items():
            conn.execute("UPDATE trades SET gds_sclsf_nm = ? WHERE gds_mclsf_nm = ? AND gds_sclsf_nm = ?",
                         (new, item, old))
    return conn


# 같은 날 같은 품목·품종·단위의 중간 가격보다 이 배수 이상 비싸거나 싸면 이상한 거래로 본다
# (예: 다른 시장은 kg당 2,000원대인데 한 시장만 23원 → 단위·금액 입력 실수)
OUTLIER_FACTOR = 5


def flag_outliers(conn: sqlite3.Connection, trd_date: str) -> int:
    """그날 거래 중 동떨어진 가격을 bad=1로 표시한다. 거래가 3건 이상인 품목만 본다."""
    rows = conn.execute(
        """SELECT rowid, gds_mclsf_nm, gds_sclsf_nm, unit_qty, unit_nm, avgprc, totprc FROM trades
           WHERE trd_clcln_ymd = ? AND totprc > 0 AND avgprc > 0""", (trd_date,)).fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault(r[1:5], []).append(r)
    bad = []
    for lst in groups.values():
        if len(lst) < 3:
            continue
        # 거래 상자 수(총금액/평균가)로 가중한 중간 가격
        lst.sort(key=lambda r: r[5])
        half = sum(r[6] / r[5] for r in lst) / 2
        acc, median = 0.0, lst[-1][5]
        for r in lst:
            acc += r[6] / r[5]
            if acc >= half:
                median = r[5]
                break
        bad += [(r[0],) for r in lst if r[5] > median * OUTLIER_FACTOR or r[5] < median / OUTLIER_FACTOR]
    with conn:
        conn.execute("UPDATE trades SET bad = NULL WHERE trd_clcln_ymd = ? AND bad IS NOT NULL", (trd_date,))
        conn.executemany("UPDATE trades SET bad = 1 WHERE rowid = ?", bad)
    return len(bad)


def to_number(v):
    if v in (None, ""):
        return None
    try:
        return float(str(v).replace(",", ""))
    except ValueError:
        return None


def normalize(row: dict) -> tuple:
    return tuple(
        to_number(row.get(f)) if f in NUMERIC_FIELDS else (row.get(f) or None)
        for f in FIELDS
    )


# 법인마다 같은 품종을 다른 이름으로 올리는 경우를 하나로 합친다 (품목, 올라온 품종명) → 쓸 품종명
VARIETY_ALIAS = {
    ("피망(단고추)", "피망(일반)"): "청피망",  # 광주중앙청과·두레청과는 청피망을 '피망(일반)'으로 올린다
}


def fix_names(row: dict) -> dict:
    alias = VARIETY_ALIAS.get((row.get("gds_mclsf_nm"), row.get("gds_sclsf_nm")))
    return {**row, "gds_sclsf_nm": alias} if alias else row


def insert_rows(conn: sqlite3.Connection, rows: list[dict], src: str | None = None) -> None:
    placeholders = ", ".join("?" for _ in FIELDS)
    conn.executemany(
        f"INSERT INTO trades ({', '.join(FIELDS)}, src) VALUES ({placeholders}, ?)",
        [(*normalize(fix_names(r)), src) for r in rows],
    )


def replace_rows(conn: sqlite3.Connection, trd_date: str, rows: list[dict], market: str | None,
                 src: str | None = None) -> None:
    """같은 날짜(와 시장)의 기존 데이터를 지우고 새로 넣는다. 여러 번 돌려도 중복되지 않는다."""
    with conn:
        if market:
            conn.execute(
                "DELETE FROM trades WHERE trd_clcln_ymd=? AND whsl_mrkt_cd=?", (trd_date, market)
            )
        else:
            conn.execute("DELETE FROM trades WHERE trd_clcln_ymd=?", (trd_date,))
        insert_rows(conn, rows, src)


# ---------------------------------------------------------------- 실시간 경매 (가격의 기본 출처)
# 다른 경매 앱들처럼 실시간 경매 낙찰가를 기본으로 쓴다. 정산보다 하루~사흘 빠르고 늦는 법인이 없다.
# 대신 등급 정보가 없고, 실시간 자료는 약 한 달만 보관돼 그보다 오래된 날짜는 정산 자료로 남는다.

LIVE_KEY = ("whsl_mrkt_cd", "whsl_mrkt_nm", "corp_cd", "corp_nm", "gds_lclsf_cd", "gds_lclsf_nm",
            "gds_mclsf_cd", "gds_mclsf_nm", "gds_sclsf_cd", "gds_sclsf_nm", "trd_se",
            "unit_qty", "unit_cd", "unit_nm", "pkg_cd", "pkg_nm")


def fetch_live(key: str, trd_date: str, market: str) -> list[dict]:
    # 낙찰 시각 조건은 필수값이다. 그날 날짜로 걸면 전날 밤에 시작한 경매(가락 등)가 빠져서 넓게 건다.
    return fetch_all(
        REALTIME_URL, key,
        {"cond[trd_clcln_ymd::EQ]": trd_date, "cond[scsbd_dt::LIKE]": "20", "cond[whsl_mrkt_cd::EQ]": market},
    )


LOTS_KEEP_DAYS = 14


def save_lots(conn: sqlite3.Connection, trd_date: str, market: str, items: list[dict]) -> None:
    """실시간 낙찰을 한 건씩 저장한다 (앱에서 법인별 '낙찰 내역': 산지·출하번호·상자 수·낙찰가)."""
    recs = []
    for it in items:
        price, qty = to_number(it.get("scsbd_prc")), to_number(it.get("qty"))
        if not price or not qty or price <= 0 or qty <= 0:
            continue
        recs.append((trd_date, market, it.get("whsl_mrkt_nm"), it.get("corp_nm"), it.get("gds_mclsf_nm"),
                     it.get("gds_sclsf_nm"), to_number(it.get("unit_qty")), it.get("unit_nm"),
                     " ".join(str(it.get("plor_nm") or "").split()), it.get("spm_no"),
                     it.get("scsbd_dt"), qty, price))
    if not recs:  # 빈 응답이면 이미 저장된 것을 지우지 않는다
        return
    cutoff = (date.today() - timedelta(days=LOTS_KEEP_DAYS)).isoformat()
    with conn:
        conn.execute("DELETE FROM lots WHERE trd_clcln_ymd=? AND whsl_mrkt_cd=?", (trd_date, market))
        conn.executemany(f"INSERT INTO lots VALUES ({','.join('?' * 13)})", recs)
        conn.execute("DELETE FROM lots WHERE trd_clcln_ymd < ?", (cutoff,))


def aggregate_live(items: list[dict], trd_date: str) -> list[dict]:
    """낙찰 한 건씩인 실시간 자료를 정산 자료와 같은 모양(법인·품목·단위별 합계)으로 묶는다. 등급 정보는 없다."""
    groups: dict[tuple, dict] = {}
    for it in items:
        price, qty = to_number(it.get("scsbd_prc")), to_number(it.get("qty"))
        if not price or not qty or price <= 0 or qty <= 0:
            continue
        g = groups.setdefault(tuple(it.get(k) for k in LIVE_KEY), {"qty": 0.0, "amt": 0.0, "lo": price, "hi": price})
        g["qty"] += qty
        g["amt"] += price * qty
        g["lo"], g["hi"] = min(g["lo"], price), max(g["hi"], price)
    out = []
    for k, g in groups.items():
        row = dict(zip(LIVE_KEY, k))
        unit_qty = to_number(row["unit_qty"]) or 0
        row.update(trd_clcln_ymd=trd_date, unit_tot_qty=g["qty"] * unit_qty, totprc=g["amt"],
                   lwprc=g["lo"], hgprc=g["hi"], avgprc=g["amt"] / g["qty"])
        out.append(row)
    return out


# ---------------------------------------------------------------- 수집

# 한 번 실행의 수집 시간 상한. 포털이 느린 날 예약 작업(2시간 제한)에 걸려 강제로 꺼지면
# 마지막의 화면 만들기·올리기까지 못 가서 앱이 며칠씩 옛것으로 남는다 (12/19~21 실제로 그랬다).
# 시간이 다 되면 남은 시장은 건너뛰고 그때까지 받은 자료로 화면을 만들어 올린다.
RUN_BUDGET_SEC = 70 * 60
_RUN_STARTED = time.monotonic()


def out_of_time() -> bool:
    return time.monotonic() - _RUN_STARTED > RUN_BUDGET_SEC


def fetch_market(key: str, trd_date: str, code: str) -> tuple[list[dict], list[dict], str | None] | None:
    """한 시장의 하루치를 받는다 (낙찰 내역, 저장할 행, 출처). 시간 상한을 넘었으면 None."""
    if out_of_time():
        return None
    live_items = fetch_live(key, trd_date, code)
    rows, src = aggregate_live(live_items, trd_date), "live"
    # 실시간 자료에는 등급(특·상·중·하)이 없다. 지난 날짜는 정산 자료(등급 있음)가 다 올라왔으면 그걸 쓴다.
    # 정산은 다음 날부터 조금씩 올라오므로, 금액 합계가 실시간의 95% 이상일 때만 바꾼다.
    if not rows or trd_date < date.today().isoformat():
        settled = fetch_all(
            SETTLEMENT_URL, key,
            {"cond[trd_clcln_ymd::EQ]": trd_date, "cond[whsl_mrkt_cd::EQ]": code},
        )
        live_amt = sum(to_number(r.get("totprc")) or 0 for r in rows)
        set_amt = sum(to_number(r.get("totprc")) or 0 for r in settled)
        if settled and set_amt >= live_amt * 0.95:
            rows, src = settled, None
    return live_items, rows, src


def collect_date(conn: sqlite3.Connection, key: str, trd_date: str, markets: dict[str, str]) -> int:
    """하루치를 시장별로 받아 저장하고 저장한 행 수를 돌려준다. 받기는 여러 시장을 동시에, 저장은 한 곳씩 한다.

    실시간 경매 낙찰가를 먼저 쓰고, 실시간 자료가 없는 시장·날짜(보관 기간이 지난 옛 날짜 등)만 정산 자료로 채운다.
    """
    total = 0
    ok_markets = 0
    pool = ThreadPoolExecutor(PARALLEL_MARKETS)
    jobs = [(code, name, pool.submit(fetch_market, key, trd_date, code)) for code, name in markets.items()]
    pool.shutdown(wait=False)
    while jobs:
        code, name, job = jobs.pop(0)  # 저장이 끝난 시장의 자료는 바로 메모리에서 비운다
        try:
            got = job.result()
        except ApiError as e:
            log.error("%s %s(%s) 실패: %s", trd_date, name, code, e)
            continue
        if got is None:
            log.warning("%s %s 수집 시간 상한(%d분)을 넘어 다음 실행으로 미룹니다", trd_date, name, RUN_BUDGET_SEC // 60)
            continue
        live_items, rows, src = got
        if not rows:
            # 받은 게 없으면 이미 저장된 자료를 지우지 않는다 (일시 장애로 빈 응답이 와도 안전하게)
            continue
        replace_rows(conn, trd_date, rows, market=code, src=src)
        # 낙찰 내역은 카드 숫자(trades)가 바뀐 뒤에만 저장한다: 중간에 실패하면 둘 다 옛것으로 남아 서로 어긋나지 않게
        save_lots(conn, trd_date, code, live_items)
        ok_markets += 1
        total += len(rows)
        if rows:
            log.info("%s %s: %s %d건", trd_date, name or code, "실시간" if src else "정산", len(rows))
    # 기록은 실제로 DB에 있는 건수로 남긴다 (이번에 못 받은 시장의 기존 자료도 포함)
    with conn:
        stored = conn.execute("SELECT COUNT(*) FROM trades WHERE trd_clcln_ymd=?", (trd_date,)).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO collect_log VALUES (?, ?, ?, ?)",
            (trd_date, stored, ok_markets, datetime.now().isoformat(timespec="seconds")),
        )
    return total


# ---------------------------------------------------------------- 엑셀

def export_excel(conn: sqlite3.Connection, trd_date: str) -> Path | None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    rows = conn.execute(
        f"SELECT {', '.join(FIELDS)} FROM trades WHERE trd_clcln_ymd=? "
        "ORDER BY whsl_mrkt_nm, corp_nm, gds_lclsf_nm, gds_mclsf_nm, gds_sclsf_nm, grd_nm",
        (trd_date,),
    ).fetchall()
    if not rows:
        return None

    summary = conn.execute(
        """
        SELECT gds_lclsf_nm, gds_mclsf_nm, gds_sclsf_nm,
               COALESCE(printf('%g', unit_qty), '') || COALESCE(unit_nm, '') AS unit,
               COUNT(DISTINCT whsl_mrkt_cd), SUM(totprc),
               MIN(CASE WHEN lwprc > 0 THEN lwprc END), MAX(hgprc),
               SUM(totprc) / NULLIF(SUM(totprc / avgprc), 0)
        FROM trades
        -- 금액·평균가 0 이하는 정정·취소분이라 요약에서 뺀다 (전체 경락가 시트에는 그대로 둔다)
        WHERE trd_clcln_ymd=? AND totprc > 0 AND avgprc > 0 AND bad IS NULL
        GROUP BY 1, 2, 3, 4
        ORDER BY SUM(totprc) DESC
        """,
        (trd_date,),
    ).fetchall()

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2F6B3A")
    wb = Workbook()

    ws = wb.active
    ws.title = "품목별 요약"
    ws.append(["대분류", "품목", "품종", "단위", "거래시장 수", "총거래금액(원)",
               "최저가(원)", "최고가(원)", "가중평균가(원)"])
    for r in summary:
        ws.append([r[0], r[1], r[2], r[3], r[4],
                   round(r[5] or 0), r[6], r[7], round(r[8]) if r[8] else None])

    detail = wb.create_sheet("전체 경락가")
    detail.append(list(FIELDS.values()))
    for r in rows:
        detail.append(list(r))

    for sheet in (ws, detail):
        for cell in sheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(horizontal="center")
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for i, col in enumerate(sheet.iter_cols(min_row=1, max_row=min(sheet.max_row, 200)), 1):
            width = max(len(str(c.value or "")) for c in col)
            sheet.column_dimensions[get_column_letter(i)].width = min(max(width * 1.6, 8), 30)
    for col in "FGHI":
        for cell in ws[col][1:]:
            cell.number_format = "#,##0"
    for cell_row in detail.iter_rows(min_row=2, min_col=24, max_col=28):
        for cell in cell_row:
            cell.number_format = "#,##0"

    EXCEL_DIR.mkdir(exist_ok=True)
    path = EXCEL_DIR / f"경락가_{trd_date}.xlsx"
    try:
        wb.save(path)
    except PermissionError:
        log.error("엑셀 파일이 열려 있어 저장하지 못했습니다: %s (파일을 닫고 다시 실행하세요)", path)
        return None
    return path


# ---------------------------------------------------------------- 실행

def date_range(args) -> list[str]:
    if args.date:
        return [args.date]
    if args.start:
        start = date.fromisoformat(args.start)
        end = date.fromisoformat(args.end) if args.end else date.today()
        return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
    return [(date.today() - timedelta(days=i)).isoformat() for i in range(args.days - 1, -1, -1)]


def main() -> None:
    p = argparse.ArgumentParser(description="전국 공영도매시장 정산 경락가격 수집")
    p.add_argument("--date", help="하루만 수집 (YYYY-MM-DD)")
    p.add_argument("--from", dest="start", help="기간 시작일 (YYYY-MM-DD)")
    p.add_argument("--to", dest="end", help="기간 종료일 (YYYY-MM-DD, 기본: 오늘)")
    p.add_argument("--days", type=int, default=3, help="오늘 포함 최근 N일 (기본 3)")
    p.add_argument("--refresh-markets", action="store_true", help="도매시장 목록 다시 찾기")
    p.add_argument("--no-excel", action="store_true", help="엑셀 저장 생략")
    p.add_argument("--keep-days", type=int, help="이 일수보다 오래된 데이터 삭제 (클라우드 DB 크기 유지용)")
    args = p.parse_args()

    setup_logging()
    key = load_api_key()

    markets = load_markets()
    if args.refresh_markets or not markets:
        log.info("도매시장 목록을 찾는 중...")
        markets = discover_markets(key)
    if not markets:
        sys.exit("도매시장 목록을 찾지 못했습니다. logs/collect.log 를 확인하세요.")
    log.info("대상 도매시장 %d곳", len(markets))

    conn = open_db()
    for d in date_range(args):
        if out_of_time():
            log.warning("수집 시간 상한을 넘어 %s부터는 건너뜁니다", d)
            break
        n = collect_date(conn, key, d, markets)
        log.info("== %s 저장 %d건", d, n)
        ok = conn.execute("SELECT markets FROM collect_log WHERE trd_date = ?", (d,)).fetchone()
        if (not ok or not ok[0]) and not out_of_time():
            # 포털이 고장 나 한 시장도 못 받은 날: 통합홈페이지에서 즐겨찾기 품목만이라도 받는다
            import agromarket
            log.warning("%s 공공데이터포털 응답 없음 -> 도매시장 통합홈페이지에서 즐겨찾기 품목 수집", d)
            n = agromarket.collect_web(conn, d)
        flag_outliers(conn, d)
        if n and not args.no_excel:
            path = export_excel(conn, d)
            if path:
                log.info("엑셀 저장: %s", path.relative_to(BASE_DIR))
    if args.keep_days:
        prune(conn, args.keep_days)
    conn.close()
    if not os.environ.get("GITHUB_ACTIONS"):
        # PC 수집이 끝나면 부모님 앱도 바로 다시 만든다.
        # GitHub 예약 실행은 몇 시간씩 늦거나 빠지는 일이 잦아서, fallback 폴더에 표시 파일을 올려 갱신을 시작시킨다.
        # 클라우드 수집이 막혀도 앱이 갱신되도록 PC 자료로 앱 화면(site_pc)까지 만들어 같이 올린다.
        import agromarket
        import export_static
        import news
        built = False
        try:
            news.refresh()
        except Exception as e:  # 소식을 못 받아도 시세는 올린다 (지난번 소식이 그대로 나온다)
            log.warning("농사 소식 받기 실패: %s", e)
        try:
            export_static.build(BASE_DIR / "site_pc")
            built = True
        except Exception as e:  # 화면 만들기가 실패해도 수집 결과는 그대로 둔다
            log.error("PC 앱 화면 만들기 실패: %s", e)
        # 예비 자료(fallback)는 main에, 화면(시세 자료 포함)은 배포 전용 브랜치 site-pc에 올린다.
        # site_pc를 main에 올리면 .gitignore의 data/ 때문에 시세 자료가 빠져 배포가 안 됐다.
        # 화면이 먼저 올라간 뒤에만 표시 파일을 바꾼다: main에 이 파일이 올라가는 순간 배포가 시작된다 (daily.yml).
        if built and agromarket.push_site(BASE_DIR / "site_pc", f"PC 화면 {datetime.now():%Y-%m-%d %H:%M}"):
            (agromarket.FALLBACK_DIR / "last_trigger.txt").write_text(
                f"PC 수집 완료 {datetime.now():%Y-%m-%d %H:%M}\n", encoding="utf-8")
        agromarket.push_fallback("PC 수집 완료 -> 예비 자료 갱신", paths=("fallback",))


def prune(conn: sqlite3.Connection, keep_days: int) -> None:
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    with conn:
        n = conn.execute("DELETE FROM trades WHERE trd_clcln_ymd < ?", (cutoff,)).rowcount
        conn.execute("DELETE FROM collect_log WHERE trd_date < ?", (cutoff,))
    if n:
        conn.execute("VACUUM")
        log.info("%s 이전 데이터 %d건 삭제", cutoff, n)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # 예약 실행은 화면이 없어 오류가 사라진다. 왜 멈췄는지 logs/collect.log에 남긴다.
        log.exception("수집이 오류로 멈췄습니다")
        raise
