"""지난 2년 시세를 정산 자료에서 조금씩 받아 품목·지역별 주 평균으로 쌓는다 (앱의 '작년·재작년 이맘때 가격'용).

  python3 history.py --max-requests 1400

하루치를 받는 데 요청이 50번쯤 들고 하루 한도가 10,000번이라, 정기 수집(server/collect.sh)이 끝날 때마다 조금씩 받는다.
작년·재작년 이맘때부터 받고, 나머지는 최근 날짜부터 거꾸로 채운다. 다 차면 새 날짜와 못 받은 날짜만 받는다.
낙찰 원본은 남기지 않는다: 주마다 거래 금액과 상자 수만 더해 두면 평균(금액 ÷ 상자 수)을 정확히 낼 수 있다.
"""

from __future__ import annotations

import argparse
import sqlite3
import time
from datetime import date, timedelta

import collector as c

DB_PATH = c.DATA_DIR / "history.db"
KEEP_DAYS = 745          # 2년 + 재작년 이맘때(앞뒤 11일)를 보는 여유
SETTLE_DAYS = 5          # 정산은 며칠에 걸쳐 올라오므로 이만큼 지난 날짜부터 받는다
PAUSE_SEC = 0.35         # 초당 요청 제한에 걸리지 않게 한 번에 하나씩, 쉬어 가며 받는다
EMPTY_TRIES = 2          # 0건인 날은 휴장일로 보기 전에 한 번 더 물어본다
ANCHORS = {"y1": 364, "y2": 728, "after": 336}  # 며칠 전을 볼지 (요일이 맞게 7의 배수)
NEAR_DAYS = 8            # 그날에서 목요일까지가 이 안인 주를 이맘때로 본다


def open_db() -> sqlite3.Connection:
    c.DATA_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS week (
            region TEXT, item TEXT, variety TEXT, unit TEXT, week TEXT, amt REAL, qty REAL,
            PRIMARY KEY (region, item, variety, unit, week)) WITHOUT ROWID;
        CREATE TABLE IF NOT EXISTS done (trd_date TEXT PRIMARY KEY, rows INTEGER, tries INTEGER);
    """)
    return conn


def week_of(iso: str) -> str:
    d = date.fromisoformat(iso)
    return (d - timedelta(days=d.weekday())).isoformat()


def pending_dates(conn: sqlite3.Connection, today: date) -> list[str]:
    """아직 못 받은 날짜 (작년·재작년 이맘때부터, 그다음 최근 것부터. 경매가 없는 일요일은 뺀다)."""
    done = {d for d, n, t in conn.execute("SELECT trd_date, rows, tries FROM done") if n or t >= EMPTY_TRIES}
    first = [a + i for a in ANCHORS.values() for i in sorted(range(-NEAR_DAYS - 3, NEAR_DAYS + 4), key=abs)]
    days = (today - timedelta(days=i) for i in dict.fromkeys([*first, *range(SETTLE_DAYS, KEEP_DAYS)]))
    return [d.isoformat() for d in days if d.weekday() != 6 and d.isoformat() not in done]


def fetch_day(key: str, trd_date: str, markets: dict[str, str]) -> tuple[list[tuple], int]:
    """하루치 거래 [(지역, 품목, 종류, 단위, 평균가, 상자 수)]와 쓴 요청 수. 하나라도 실패하면 ApiError."""
    out, used = [], 0
    for code in markets:
        page, got = 1, 0
        while True:
            body = c.call_api(c.SETTLEMENT_URL, key, {
                "pageNo": page, "numOfRows": c.PAGE_SIZE,
                "cond[trd_clcln_ymd::EQ]": trd_date, "cond[whsl_mrkt_cd::EQ]": code})
            used += 1
            time.sleep(PAUSE_SEC)
            items = c.body_items(body)
            got += len(items)
            for it in items:
                avg, amt, uq = (c.to_number(it.get(k)) for k in ("avgprc", "totprc", "unit_qty"))
                if avg and amt and avg > 0 and amt > 0:
                    unit = (f"{uq:g}" if uq is not None else "") + (it.get("unit_nm") or "")
                    out.append((code[:2], it.get("gds_mclsf_nm") or "", it.get("gds_sclsf_nm") or "", unit, avg, amt / avg))
            if not items or got >= int(body.get("totalCount") or 0):
                break
            page += 1
    return out, used


def drop_outliers(trades: list[tuple]) -> list[tuple]:
    """잘못 입력된 동떨어진 가격을 뺀다 (collector.flag_outliers와 같은 기준: 중간 가격의 5배 밖)."""
    groups: dict[tuple, list] = {}
    for t in trades:
        groups.setdefault(t[1:4], []).append(t)
    keep = []
    for lst in groups.values():
        if len(lst) < 3:
            keep += lst
            continue
        lst.sort(key=lambda t: t[4])
        half, acc, median = sum(t[5] for t in lst) / 2, 0.0, lst[-1][4]
        for t in lst:
            acc += t[5]
            if acc >= half:
                median = t[4]
                break
        keep += [t for t in lst if median / c.OUTLIER_FACTOR <= t[4] <= median * c.OUTLIER_FACTOR]
    return keep


def save_day(conn: sqlite3.Connection, trd_date: str, trades: list[tuple]) -> None:
    """그날 거래를 주 합계에 더하고 받은 날로 표시한다. 한 번에 저장해서 중간에 꺼져도 두 번 더해지지 않는다."""
    sums: dict[tuple, list] = {}
    for region, item, variety, unit, avg, qty in drop_outliers(trades):
        s = sums.setdefault((region, item, variety, unit), [0.0, 0.0])
        s[0] += avg * qty
        s[1] += qty
    week = week_of(trd_date)
    with conn:
        conn.executemany(
            """INSERT INTO week VALUES (?,?,?,?,?,?,?)
               ON CONFLICT DO UPDATE SET amt = amt + excluded.amt, qty = qty + excluded.qty""",
            [(*k, week, a, q) for k, (a, q) in sums.items()])
        conn.execute("""INSERT INTO done VALUES (?,?,1)
                        ON CONFLICT DO UPDATE SET rows = excluded.rows, tries = tries + 1""", (trd_date, len(trades)))


def past_prices(wanted: dict[tuple, str], region: str | None = None) -> dict[tuple, dict]:
    """{(품목, 종류, 단위): 기준 날짜} → {(품목, 종류, 단위): {"y1": 작년 이맘때, "y2": 재작년 이맘때, "after": 작년의 한 달 뒤}}.

    이맘때 = 같은 날 앞뒤로 일주일 남짓(그날과 목요일이 8일 안에 있는 주들)의 평균. 자료가 없는 해는 넣지 않는다.
    """
    if not DB_PATH.exists():
        return {}
    where, params = ("WHERE region = ?", (region,)) if region else ("", ())
    weeks: dict[tuple, list] = {}
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    try:
        for item, variety, unit, week, amt, qty in conn.execute(
                f"SELECT item, variety, unit, week, SUM(amt), SUM(qty) FROM week {where} GROUP BY 1, 2, 3, 4", params):
            k = (item, variety, unit)
            if k in wanted and qty:
                weeks.setdefault(k, []).append((date.fromisoformat(week) + timedelta(days=3), amt, qty))
    finally:
        conn.close()
    out = {}
    for k, lst in weeks.items():
        base, got = date.fromisoformat(wanted[k]), {}
        for name, days in ANCHORS.items():
            near = [(a, q) for mid, a, q in lst if abs((base - timedelta(days=days) - mid).days) <= NEAR_DAYS]
            if near:
                got[name] = round(sum(a for a, _ in near) / sum(q for _, q in near))
        if got:
            out[k] = got
    return out


def main() -> None:
    p = argparse.ArgumentParser(description="지난 2년 시세를 주 평균으로 받기")
    p.add_argument("--max-requests", type=int, default=1400, help="이번에 쓸 요청 수 상한")
    args = p.parse_args()
    c.setup_logging()
    key, markets = c.load_api_key(), c.load_markets()
    conn = open_db()
    todo = pending_dates(conn, date.today())
    used = days = biggest = 0
    for d in todo:
        if used + max(biggest, 60) > args.max_requests:
            break
        try:
            trades, n = fetch_day(key, d, markets)
        except c.ApiError as e:
            c.log.warning("지난 시세 %s에서 멈춤 (다음에 이어 받음): %s", d, e)
            break
        save_day(conn, d, trades)
        used, days, biggest = used + n, days + 1, max(biggest, n)
    with conn:
        conn.execute("DELETE FROM week WHERE week < ?", ((date.today() - timedelta(days=KEEP_DAYS + 7)).isoformat(),))
    c.log.info("지난 시세: %d일치 받음 (요청 %d번), 남은 날 %d일", days, used, len(todo) - days)
    conn.close()


if __name__ == "__main__":
    main()
