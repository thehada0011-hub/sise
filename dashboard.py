"""수집한 경락가격을 보여주는 로컬 대시보드.

  py dashboard.py            # http://127.0.0.1:8517 에서 열림
  py dashboard.py --lan      # 같은 와이파이의 휴대폰에서도 접속 가능

외부 패키지 없이 파이썬 기본 기능만 사용한다.
가격 데이터(prices.db)는 읽기만 하고, 관심 품목 목록(watchlist.json)만 저장한다.
"""

from __future__ import annotations

import argparse
import json
import re
import socket
import sqlite3
import webbrowser
from datetime import date, datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import news

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "prices.db"
WEB_DIR = BASE_DIR / "web"
WATCH_PATH = BASE_DIR / "data" / "watchlist.json"

# 가중평균가: 총금액 / (총금액/평균가 = 거래 건수) 로 시장·등급이 섞여도 거래량 비중대로 평균낸다
WEIGHTED_AVG = "SUM(totprc) / NULLIF(SUM(totprc / avgprc), 0)"
# 최저가가 0 이하로 찍힌 행은 실제 낙찰가가 아니다
# 최저·최고가: 0 이하는 실제 낙찰가가 아니고, 그 거래 평균가의 5배를 넘거나 1/5 아래인 값은
# 한 경매 건만 잘못 입력된 것(예: 사과 10kg 3,940,000원)이라 그 거래의 평균가로 대신한다
LOW = "MIN(CASE WHEN lwprc > 0 AND lwprc * 5 >= avgprc THEN lwprc ELSE avgprc END)"
HIGH = "MAX(CASE WHEN hgprc > 0 AND hgprc <= avgprc * 5 THEN hgprc ELSE avgprc END)"
UNIT = "COALESCE(printf('%g', unit_qty), '') || COALESCE(unit_nm, '')"
# 일요일·연휴에 몇 건만 정산되는 날은 비교 기준에서 뺀다 (평일은 하루 수만 건)
TRADING_DAY_ROWS = 1000
TRADING_DAYS = f"SELECT trd_date FROM collect_log WHERE rows >= {TRADING_DAY_ROWS}"
# 정상 거래만: 금액·평균가가 0 이하인 정정·취소분과 동떨어진 가격(bad, collector.flag_outliers)은 뺀다
VALID = "totprc > 0 AND avgprc > 0 AND bad IS NULL"
# 지역 상세: 도매시장 코드 앞 두 자리가 지역이다. 사용자가 앱에서 하나를 고른다.
REGIONS = {
    "11": "서울", "21": "부산", "22": "대구", "23": "인천", "24": "광주", "25": "대전",
    "31": "경기", "32": "강원", "33": "충북", "34": "충남", "35": "전북", "36": "전남",
    "37": "경북", "38": "경남·울산",
}
# 크기 이름 중 뜻이 없는 값 ('.'은 크기 구분 없이 올린 것)
NO_SIZE = ("", ".", "-", "기타")


def db() -> sqlite3.Connection:
    # 읽기 전용으로 열어 수집기와 동시에 돌아도 데이터를 건드리지 않는다
    conn = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rows(sql: str, params: tuple = ()) -> list[dict]:
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def market_filter(q: dict) -> tuple[str, list]:
    # 금액·평균가가 0 이하인 행은 정정·취소분이라 가격 계산에서 뺀다
    where, params = [VALID], []
    if q.get("market"):
        where.append("whsl_mrkt_cd = ?")
        params.append(q["market"])
    if q.get("category"):
        where.append("gds_lclsf_nm = ?")
        params.append(q["category"])
    if q.get("item_name"):
        where.append("gds_mclsf_nm = ?")
        params.append(q["item_name"])
    if q.get("region"):
        where.append("whsl_mrkt_cd LIKE ? || '%'")
        params.append(q["region"])
    # 공판장(농협·원협 등)은 법인명 끝에 '(공)'이 붙어 온다
    if q.get("corp_type") == "gong":
        where.append("corp_nm LIKE '%(공)%'")
    elif q.get("corp_type") == "corp":
        where.append("corp_nm NOT LIKE '%(공)%'")
    return "".join(f" AND {w}" for w in where), params


def api_meta(q: dict) -> dict:
    return {
        "dates": [r["d"] for r in rows(
            f"SELECT trd_date AS d FROM ({TRADING_DAYS}) ORDER BY d DESC LIMIT 400")],
        "markets": rows(
            "SELECT DISTINCT whsl_mrkt_cd AS code, whsl_mrkt_nm AS name FROM trades "
            "WHERE whsl_mrkt_cd IS NOT NULL ORDER BY name"),
        "categories": [r["c"] for r in rows(
            "SELECT DISTINCT gds_lclsf_nm AS c FROM trades "
            "WHERE gds_lclsf_nm IS NOT NULL ORDER BY c")],
        "log": rows("SELECT * FROM collect_log ORDER BY trd_date DESC LIMIT 1"),
    }


def api_summary(q: dict) -> list[dict]:
    """선택한 날짜의 품목·품종·단위별 요약 + 전 거래일 대비 변동."""
    extra, params = market_filter(q)
    date = q["date"]
    prev = rows(
        f"SELECT MAX(trd_date) AS d FROM ({TRADING_DAYS}) WHERE trd_date < ?", (date,))[0]["d"]
    sql = f"""
        WITH cur AS (
          SELECT gds_lclsf_nm AS category, gds_mclsf_nm AS item, gds_sclsf_nm AS variety,
                 {UNIT} AS unit, COUNT(DISTINCT whsl_mrkt_cd) AS markets,
                 SUM(totprc) AS amount, {LOW} AS low, {HIGH} AS high,
                 {WEIGHTED_AVG} AS avg
          FROM trades WHERE trd_clcln_ymd = ? {extra}
          GROUP BY 1, 2, 3, 4
        ), prv AS (
          SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, {UNIT} AS unit,
                 {WEIGHTED_AVG} AS avg
          FROM trades WHERE trd_clcln_ymd = ? {extra}
          GROUP BY 1, 2, 3
        )
        SELECT cur.*, prv.avg AS prev_avg
        FROM cur LEFT JOIN prv
          ON prv.item IS cur.item AND prv.variety IS cur.variety AND prv.unit IS cur.unit
        ORDER BY cur.amount DESC
    """
    return rows(sql, (date, *params, prev or "", *params))


def api_trend(q: dict) -> list[dict]:
    """한 품목의 일별 가격. 기준일(to)부터 days일 전까지."""
    extra, params = market_filter(q)
    days = int(q.get("days", 30))
    to = q.get("to") or date.today().isoformat()
    sql = f"""
        SELECT trd_clcln_ymd AS date, {WEIGHTED_AVG} AS avg,
               {LOW} AS low, {HIGH} AS high, SUM(totprc) AS amount
        FROM trades
        WHERE gds_mclsf_nm IS ? AND gds_sclsf_nm IS ? AND {UNIT} = ? {extra}
          AND trd_clcln_ymd BETWEEN date(?, ?) AND ?
          AND trd_clcln_ymd IN ({TRADING_DAYS})
        GROUP BY 1 ORDER BY 1
    """
    return rows(sql, (q.get("item"), q.get("variety"), q.get("unit", ""), *params,
                      to, f"-{days} day", to))


# ---------------------------------------------------------------- 관심 품목

WATCH_KEYS = ("item", "variety", "unit", "market", "corp_type")


def load_watch() -> list[dict]:
    if WATCH_PATH.exists():
        return json.loads(WATCH_PATH.read_text(encoding="utf-8"))
    return []


def clean_entry(raw: dict) -> dict:
    entry = {k: str(raw.get(k) or "") for k in WATCH_KEYS}
    if not entry["item"]:
        raise ValueError("품목이 비어 있습니다.")
    return entry


def market_name(code: str) -> str:
    if not code:
        return ""
    r = rows("SELECT whsl_mrkt_nm AS n FROM trades WHERE whsl_mrkt_cd = ? LIMIT 1", (code,))
    return r[0]["n"] if r else code


def api_watch(q: dict) -> list[dict]:
    """관심 품목마다 기준일까지 최근 30일 가격을 붙여 돌려준다."""
    out = []
    for entry in load_watch():
        cond = {**entry, "variety": entry["variety"] or None, "to": q.get("to"), "days": 30}
        out.append({**entry, "market_name": market_name(entry["market"]), "points": api_trend(cond)})
    return out


def update_watch(body: dict) -> list[dict]:
    """관심 품목 추가(action=add) / 삭제(action=remove)."""
    entry = clean_entry(body.get("entry") or {})
    entries = [e for e in load_watch() if clean_entry(e) != entry]
    if body.get("action") == "add":
        entries.append(entry)
    WATCH_PATH.parent.mkdir(exist_ok=True)
    WATCH_PATH.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    return entries


def api_markets(q: dict) -> list[dict]:
    """한 품목의 시장·법인별 가격 비교 (선택 날짜). 시장 선택은 무시하고 전국을 보여준다."""
    extra, params = market_filter({**q, "market": ""})
    sql = f"""
        SELECT whsl_mrkt_nm AS market, corp_nm AS corp, {WEIGHTED_AVG} AS avg,
               {LOW} AS low, {HIGH} AS high, SUM(totprc) AS amount, substr(MIN(whsl_mrkt_cd), 1, 2) AS region
        FROM trades
        WHERE trd_clcln_ymd = ? AND gds_mclsf_nm IS ? AND gds_sclsf_nm IS ? AND {UNIT} = ? {extra}
        GROUP BY 1, 2 ORDER BY avg DESC
    """
    return rows(sql, (q["date"], q.get("item"), q.get("variety"), q.get("unit", ""), *params))


# 부모님용 쉬운 화면(simple.html) 데이터.
# 나중에 정적 파일(JSON)로 내보내 인터넷에 올릴 때도 이 구조를 그대로 쓴다.

def api_simple(q: dict) -> dict:
    """첫 화면용: 최근 경매일, 검색·음성용 품목 이름 목록, 처음 즐겨찾기로 쓸 관심 품목."""
    latest = rows(f"SELECT MAX(trd_date) AS d FROM ({TRADING_DAYS})")[0]["d"]
    if not latest:
        return {"date": None, "names": [], "watch": []}
    # 최근 30일 안에 거래된 품목·품종 이름 (거래가 많은 순)
    names = rows(
        f"""
        SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, SUM(totprc) AS amount
        FROM trades
        WHERE trd_clcln_ymd BETWEEN date(?, '-30 day') AND ? AND {VALID}
          AND gds_mclsf_nm IS NOT NULL
        GROUP BY 1, 2 ORDER BY amount DESC
        """,
        (latest, latest),
    )
    watch = [{k: e[k] for k in ("item", "variety", "unit")} for e in load_watch()]
    live = rows("SELECT MAX(src = 'live') AS l FROM trades WHERE trd_clcln_ymd = ?", (latest,))[0]["l"]
    regions = [{"code": c, "name": n} for c, n in REGIONS.items()]
    # 언제 받은 숫자인지 화면에 보여 주려고: DB가 마지막으로 바뀐 시각 = 마지막 수집 시각 (WAL 파일까지 본다)
    stamps = [p.stat().st_mtime for p in (DB_PATH, DB_PATH.with_name(DB_PATH.name + "-wal")) if p.exists()]
    updated = datetime.fromtimestamp(max(stamps)).strftime("%Y-%m-%dT%H:%M") if stamps else None
    return {"date": latest, "names": names, "watch": watch, "live": bool(live), "regions": regions, "updated": updated,
            "trend": market_trend(latest, updated), "news": news.load()}


# 첫 화면 '요즘 시세 흐름': 거래 많은 품목들이 지난 4주 평균보다 올랐는지 내렸는지.
# 예측은 하지 않는다 (오를지 내릴지는 보는 사람이 판단) — 지금 상태만 센다.
TREND_ITEMS = 50        # 최근 4주 거래 금액 상위 몇 개 품목·종류·단위를 볼지
TREND_DAYS = 28         # 비교 기준: 그날을 뺀 지난 4주 평균
TREND_MIN_DAYS = 5      # 4주 중 거래일이 이보다 적은 품목은 기준이 불안해 뺀다
TREND_STEP = 0.03       # ±3% 안이면 '비슷'
_trend_cache: dict = {}


def market_trend(latest: str, stamp: str | None = None) -> dict | None:
    key = (latest, stamp)
    if key in _trend_cache:
        return _trend_cache[key]
    daily = rows(
        f"""
        SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, {UNIT} AS unit, trd_clcln_ymd AS d,
               SUM(totprc) AS amt, SUM(totprc / avgprc) AS boxes
        FROM trades
        WHERE trd_clcln_ymd BETWEEN date(?, '-{TREND_DAYS} day') AND ? AND {VALID}
          AND gds_mclsf_nm IS NOT NULL AND trd_clcln_ymd IN ({TRADING_DAYS})
        GROUP BY 1, 2, 3, 4
        """,
        (latest, latest),
    )
    groups: dict[tuple, dict] = {}
    for r in daily:
        groups.setdefault((r["item"], r["variety"], r["unit"]), {})[r["d"]] = (r["amt"], r["boxes"])
    picked = []
    for k, days in groups.items():
        today = days.get(latest)
        past = [v for d, v in days.items() if d != latest]
        if not today or not today[1] or len(past) < TREND_MIN_DAYS:
            continue
        p_amt, p_box = sum(a for a, _ in past), sum(b for _, b in past)
        if not p_box:
            continue
        picked.append((p_amt + today[0], k, (today[0] / today[1]) / (p_amt / p_box) - 1))
    picked.sort(key=lambda x: -x[0])
    picked = picked[:TREND_ITEMS]
    if not picked:
        result = None
    else:
        def entry(x):
            return {"item": x[1][0], "variety": x[1][1], "unit": x[1][2], "pct": round(x[2] * 100, 1)}
        ups = sorted((x for x in picked if x[2] >= TREND_STEP), key=lambda x: -x[2])
        downs = sorted((x for x in picked if x[2] <= -TREND_STEP), key=lambda x: x[2])
        result = {"n": len(picked), "up": len(ups), "down": len(downs), "days": TREND_DAYS,
                  "top_up": [entry(x) for x in ups[:3]], "top_down": [entry(x) for x in downs[:3]]}
    _trend_cache.clear()
    _trend_cache[key] = result
    return result


def api_item(q: dict) -> dict:
    """품목 화면용: 한 품목의 품종·단위별 최근 가격, 두 달 추이, 시장별 시세."""
    name = q.get("name") or ""
    region = q.get("region") if q.get("region") in REGIONS else None
    latest = rows(
        f"""SELECT MAX(trd_clcln_ymd) AS d FROM trades
            WHERE gds_mclsf_nm = ? AND {VALID}
              AND trd_clcln_ymd IN ({TRADING_DAYS})""",
        (name,),
    )[0]["d"]
    if not latest:
        return {"name": name, "date": None, "rows": []}
    out = []
    for r in api_summary({"date": latest, "item_name": name})[:15]:
        if not r["avg"]:
            continue
        key = {"item": name, "variety": r["variety"], "unit": r["unit"]}
        trend = api_trend({**key, "to": latest, "days": 60})
        markets = api_markets({**key, "date": latest})
        day = settled_day(key, latest)
        out.append({
            **{k: r[k] for k in ("variety", "unit", "avg", "prev_avg", "low", "high", "amount")},
            "trend": [{"date": p["date"], "avg": p["avg"]} for p in trend],
            "markets": [{k: m[k] for k in ("market", "region", "corp", "avg", "low", "high")} for m in markets],
            "local": local_detail(key, latest, region) if region else None,
            "grades": national_grades(key, day),
            "sizes": national_sizes(key, day),
            "origins": national_origins(key, day),
        })
    live = rows("SELECT MAX(src = 'live') AS l FROM trades WHERE trd_clcln_ymd = ? AND gds_mclsf_nm = ?",
                (latest, name))[0]["l"]
    return {"name": name, "date": latest, "rows": out, "region": REGIONS.get(region), "live": bool(live)}


def settled_day(key: dict, latest: str) -> str | None:
    """등급·크기·산지가 들어 있는 정산 자료 기준일: 7일 안에서 그날 물량의 절반 이상이 정산된 가장 최근 날.

    실시간 자료에는 등급·크기·산지가 없고, 정산은 시장마다 다음 날부터 조금씩 올라온다.
    """
    days = rows(
        f"""SELECT trd_clcln_ymd AS d, SUM(CASE WHEN src IS NULL THEN totprc / avgprc END) AS s,
                   SUM(totprc / avgprc) AS t
            FROM trades WHERE gds_mclsf_nm IS ? AND gds_sclsf_nm IS ? AND {UNIT} = ? AND {VALID}
              AND trd_clcln_ymd BETWEEN date(?, '-7 day') AND ?
            GROUP BY 1 ORDER BY 1 DESC""",
        (key["item"], key["variety"], key["unit"], latest, latest),
    )
    return next((r["d"] for r in days if (r["s"] or 0) >= r["t"] * 0.5), None)


def settled_rows(key: dict, day: str, select: str, where: str = "", tail: str = "") -> list[dict]:
    return rows(
        f"""SELECT {select} FROM trades
            WHERE trd_clcln_ymd = ? AND gds_mclsf_nm IS ? AND gds_sclsf_nm IS ? AND {UNIT} = ?
              AND {VALID} AND src IS NULL {where} {tail}""",
        (day, key["item"], key["variety"], key["unit"]),
    )


def national_grades(key: dict, day: str | None) -> dict | None:
    """전국 등급별(특·상·중·하) 평균가 (정산 기준일)."""
    if not day:
        return None
    grades = settled_rows(
        key, day,
        f"grd_nm AS grade, {WEIGHTED_AVG} AS avg, {LOW} AS low, {HIGH} AS high, SUM(totprc / avgprc) AS boxes",
        "AND grd_nm IS NOT NULL AND grd_nm <> ''",
        "GROUP BY 1 HAVING avg IS NOT NULL ORDER BY avg DESC",
    )
    return {"date": day, "list": grades} if grades else None


def national_sizes(key: dict, day: str | None) -> dict | None:
    """전국 크기·규격별 평균가 (예: 사과 35내·40내). 크기를 적어 올린 물량이 3할 이상일 때만."""
    if not day:
        return None
    total = settled_rows(key, day, "SUM(totprc / avgprc) AS b")[0]["b"] or 0
    no_size = ", ".join(f"'{v}'" for v in NO_SIZE)
    sizes = settled_rows(
        key, day, f"sz_nm AS size, {WEIGHTED_AVG} AS avg, SUM(totprc / avgprc) AS boxes",
        f"AND sz_nm IS NOT NULL AND sz_nm NOT IN ({no_size})",
        "GROUP BY 1 ORDER BY boxes DESC LIMIT 8",
    )
    if len(sizes) < 2 or sum(x["boxes"] for x in sizes) < total * 0.3:
        return None
    return {"date": day, "total": total, "list": sizes}


# 산지 이름은 법인마다 '경상북도 안동시', '경북 안동시 OO면'처럼 제각각이라 '경북 안동'으로 묶는다
PROVINCE = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천",
    "광주광역시": "광주", "대전광역시": "대전", "울산광역시": "울산", "세종특별자치시": "세종",
    "경기도": "경기", "강원도": "강원", "강원특별자치도": "강원", "충청북도": "충북", "충청남도": "충남",
    "전라북도": "전북", "전북특별자치도": "전북", "전라남도": "전남", "경상북도": "경북", "경상남도": "경남",
    "제주특별자치도": "제주", "제주도": "제주", "전남광주통합특별시": "광주전남",
}


def lot_origin(name: str | None) -> str:
    """낙찰 한 건의 산지: 시·도는 짧게, 읍·면·동까지만 ('경남 진주시 가좌동').

    원본은 우편번호로 찾은 주소라 아파트·건물 이름, 번지, 마을(리)까지 붙어 온다.
    공개 앱에서 출하한 사람을 짐작할 수 있으므로 그 뒤는 버린다. 내 물건은 출하번호로 찾는다.
    """
    parts = (name or "").split()
    if not parts:
        return ""
    out = [PROVINCE.get(parts[0], parts[0])]
    for t in parts[1:]:
        m = re.match(r"[가-힣]+\d*동(?=\d|$)", t)
        if m or re.fullmatch(r"[가-힣]+\d*[읍면]", t):
            out.append(m[0] if m else t)
            break
        if t != "광주" and not re.fullmatch(r"[가-힣]+[시군구]", t):
            break
        out.append(t)
    return " ".join(out)


LOT_DAYS = 5  # 법인마다 낙찰 내역을 보여줄 최근 경매일 수
LOTS_WINDOW = 14  # 낙찰 내역을 찾는 기간(일). collector.LOTS_KEEP_DAYS와 같게


def region_lots(region: str, lo: str, hi: str) -> dict[tuple, dict]:
    """지역의 낙찰 한 건씩 자료를 (품목, 품종, 단위, 시장, 법인) → {날짜: 출하 목록}으로 묶는다.

    출하 하나 = 같은 출하번호·산지로 나온 물건: [산지, 출하번호, 첫 낙찰 시각, [[상자 수, 낙찰가], ...]]
    """
    try:
        recs = rows(
            f"""SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, {UNIT} AS unit, whsl_mrkt_nm AS market,
                       corp_nm AS corp, trd_clcln_ymd AS date, plor_nm AS origin, spm_no AS spm,
                       substr(scsbd_dt, 12, 5) AS t, qty, prc
                FROM lots WHERE whsl_mrkt_cd LIKE ? || '%' AND trd_clcln_ymd BETWEEN ? AND ?
                ORDER BY scsbd_dt""",
            (region, lo, hi),
        )
    except sqlite3.OperationalError:  # 낙찰 표가 아직 없는 DB
        return {}
    out: dict[tuple, dict] = {}
    for r in recs:
        days = out.setdefault((r["item"], r["variety"], r["unit"], r["market"], r["corp"]), {})
        ships = days.setdefault(r["date"], {})
        s = ships.setdefault((r["spm"], r["origin"]), [lot_origin(r["origin"]), r["spm"] or "", r["t"], []])
        s[3].append([r["qty"], round(r["prc"])])
    result = {}
    for k, days in out.items():
        keep = sorted(days, reverse=True)[:LOT_DAYS]
        result[k] = {d: [[*s[:3], sorted(s[3], key=lambda x: -x[1])] for s in days[d].values()] for d in keep}
    return result


def short_origin(name: str) -> str:
    parts = name.split()
    if not parts:
        return name
    prov = PROVINCE.get(parts[0], parts[0])
    if prov not in PROVINCE.values() or len(parts) < 2:
        return prov  # 수입산('미국')이나 시·도만 적힌 경우
    city = parts[1]
    if len(city) > 2 and city[-1] in "시군":
        city = city[:-1]
    return f"{prov} {city}"


def national_origins(key: dict, day: str | None) -> dict | None:
    """전국 경매에 많이 나온 산지 (상자 수 순 5곳, 정산 기준일)."""
    if not day:
        return None
    raw = settled_rows(
        key, day, "plor_nm AS origin, SUM(totprc) AS amount, SUM(totprc / avgprc) AS boxes",
        "", "GROUP BY 1",
    )
    total = sum(r["boxes"] for r in raw)
    merged: dict[str, list] = {}
    for r in raw:
        if not r["origin"]:
            continue
        m = merged.setdefault(short_origin(r["origin"]), [0.0, 0.0])
        m[0] += r["amount"]
        m[1] += r["boxes"]
    top = sorted(merged.items(), key=lambda kv: -kv[1][1])[:5]
    origins = [{"origin": k, "avg": a / b, "boxes": b} for k, (a, b) in top if b]
    return {"date": day, "total": total, "list": origins} if origins else None


def local_detail(key: dict, latest: str, region: str) -> dict | None:
    """한 품목(품종·단위)의 지역 상세: 지역 평균, 두 달 추이, 법인·공판장별 / 등급별 가격, 낙찰 내역.

    그날 지역에 거래가 없으면 최근 30일 안의 마지막 지역 경매일 기준으로 보여준다. (사이트 내보내기와 같은 계산)
    """
    return region_locals(region, [(key, latest)])[0]


# 어떤 시장은 상자 대신 1kg로 기록한다 (대구북부의 고추류 등). 그 지역에 같은 단위 거래가 없고 1kg 거래만 있으면
# 상자 무게를 곱해 견준다. 전국 평균과 너무 다르면(작은 포장 단가 등) 같은 물건으로 보기 어려워 쓰지 않는다.
KG_UNIT = "1kg"
KG_RATIO = (0.6, 1.6)
_national_cache: dict = {}


def national_avgs(lo: str, hi: str) -> dict[tuple, float]:
    k = (lo, hi)
    if k not in _national_cache:
        _national_cache.clear()
        _national_cache[k] = {(r["item"], r["variety"], r["unit"]): r["amt"] / r["boxes"] for r in rows(
            f"""SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, {UNIT} AS unit,
                       SUM(totprc) AS amt, SUM(totprc / avgprc) AS boxes
                FROM trades WHERE {VALID} AND trd_clcln_ymd BETWEEN ? AND ? GROUP BY 1, 2, 3""", (lo, hi)) if r["boxes"]}
    return _national_cache[k]


def kg_factor(unit: str) -> float | None:
    """'10kg' → 10. 2kg보다 작은 포장은 1kg 단가와 견주기 어려워 바꾸지 않는다."""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)kg", unit or "")
    return float(m[1]) if m and float(m[1]) >= 2 else None


def region_locals(region: str, wanted: list[tuple[dict, str]]) -> list[dict | None]:
    """local_detail과 같은 결과를 지역 하나의 여러 품목에 대해 한꺼번에 만든다 (사이트 내보내기용).

    wanted: [(품목 key, 그 품목의 전국 최근 경매일), ...] → 같은 순서의 지역 상세 목록.
    품목마다 쿼리를 여러 번 돌리면 지역 14곳 × 품목 수백 개라 너무 오래 걸려서,
    지역 자료를 (품목·법인·날짜·등급) 단위로 한 번에 모은 뒤 파이썬에서 나눈다.
    """
    if not wanted:
        return []
    from datetime import timedelta
    shift = lambda iso, n: (date.fromisoformat(iso) + timedelta(days=n)).isoformat()
    lo = shift(min(l for _, l in wanted), -60)
    hi = max(l for _, l in wanted)
    recs = rows(
        f"""SELECT gds_mclsf_nm AS item, gds_sclsf_nm AS variety, {UNIT} AS unit,
                   whsl_mrkt_nm AS market, corp_nm AS corp, trd_clcln_ymd AS date,
                   COALESCE(grd_nm, '-') AS grade, SUM(totprc) AS amt, SUM(totprc / avgprc) AS boxes,
                   {LOW} AS low, {HIGH} AS high, MAX(src = 'live') AS live
            FROM trades
            WHERE whsl_mrkt_cd LIKE ? || '%' AND {VALID} AND trd_clcln_ymd BETWEEN ? AND ?
              AND trd_clcln_ymd IN ({TRADING_DAYS})
            GROUP BY 1, 2, 3, 4, 5, 6, 7""",
        (region, lo, hi),
    )
    lots = region_lots(region, shift(hi, -LOTS_WINDOW), hi)
    by_key: dict[tuple, list] = {}
    for r in recs:
        by_key.setdefault((r["item"], r["variety"], r["unit"]), []).append(r)

    def agg(items: list) -> dict:
        amt = sum(x["amt"] for x in items)
        bx = sum(x["boxes"] for x in items)
        lows = [x["low"] for x in items if x["low"] is not None]
        highs = [x["high"] for x in items if x["high"] is not None]
        lives = [x["live"] for x in items if x["live"] is not None]
        return {"avg": amt / bx if bx else None, "low": min(lows) if lows else None,
                "high": max(highs) if highs else None, "boxes": bx, "live": max(lives) if lives else None}

    def group(items: list, *fields) -> dict:
        out: dict[tuple, list] = {}
        for x in items:
            out.setdefault(tuple(x[f] for f in fields), []).append(x)
        return out

    result = []
    for key, latest in wanted:
        mine = [r for r in by_key.get((key["item"], key["variety"], key["unit"]), []) if r["date"] <= latest]
        days = sorted({r["date"] for r in mine if r["date"] >= shift(latest, -30)}, reverse=True)[:2]
        conv, src_unit = None, key["unit"]
        q = kg_factor(key["unit"]) if not days else None
        if q:
            kg = [r for r in by_key.get((key["item"], key["variety"], KG_UNIT), []) if r["date"] <= latest]
            recent = [r for r in kg if r["date"] >= shift(latest, -30)]
            nat = national_avgs(shift(hi, -30), hi).get((key["item"], key["variety"], key["unit"]))
            if recent and nat:
                per_kg = agg(recent)["avg"]
                if KG_RATIO[0] <= per_kg * q / nat <= KG_RATIO[1]:
                    # 값만 상자 무게만큼 곱한다. boxes는 그대로 두어 화면에서 kg으로 보여 준다
                    mine = [{**r, "amt": r["amt"] * q, "low": r["low"] and r["low"] * q, "high": r["high"] and r["high"] * q} for r in kg]
                    days = sorted({r["date"] for r in recent}, reverse=True)[:2]
                    conv, src_unit = q, KG_UNIT
        if not days:
            result.append(None)
            continue
        day = days[0]
        today = [r for r in mine if r["date"] == day]
        total = agg(today)
        prev = agg([r for r in mine if r["date"] == days[1]])["avg"] if len(days) > 1 else None
        recent = [r for r in mine if shift(day, -30) <= r["date"] <= day]
        corps = []
        for (market, corp), items in group(today, "market", "corp").items():
            c = {"market": market, "corp": corp, **agg(items)}
            c["grades"] = sorted(
                ({"grade": g, **{k: v for k, v in agg(gi).items() if k != "live"}}
                 for (g,), gi in group(items, "grade").items()),
                key=lambda g: -(g["avg"] or 0))
            hist = sorted(
                ({"date": d, **{k: v for k, v in agg(hi).items() if k != "live"}}
                 for (d,), hi in group([r for r in recent if r["market"] == market and r["corp"] == corp],
                                       "date").items()),
                key=lambda h: h["date"], reverse=True)
            hist = [h for h in hist if h["avg"]]
            c["history"] = hist[:10]
            c["prev_avg"] = hist[1]["avg"] if len(hist) > 1 and hist[0]["date"] == day else None
            mylots = lots.get((key["item"], key["variety"], src_unit, market, corp), {})
            c["lots"] = {d: v for d, v in mylots.items() if d <= latest}
            corps.append(c)
        corps.sort(key=lambda c: -(c["avg"] or 0))
        trend = sorted(
            ({"date": d, "avg": agg(ti)["avg"]}
             for (d,), ti in group([r for r in mine if r["date"] >= shift(latest, -60)], "date").items()),
            key=lambda t: t["date"])
        result.append({"region": REGIONS[region], "date": day, "prev_avg": prev, **total,
                       "trend": trend, "corps": corps, **({"conv": conv} if conv else {})})
    return result


ROUTES = {
    "/api/meta": api_meta,
    "/api/summary": api_summary,
    "/api/trend": api_trend,
    "/api/markets": api_markets,
    "/api/watch": api_watch,
    "/api/simple": api_simple,
    "/api/item": api_item,
}


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(WEB_DIR), **kw)

    def do_GET(self):
        url = urlparse(self.path)
        route = ROUTES.get(url.path)
        if not route:
            return super().do_GET()
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if not DB_PATH.exists():
                raise FileNotFoundError("아직 수집된 데이터가 없습니다. 먼저 수집을 실행하세요.")
            status, payload = 200, route(q)
        except Exception as e:  # 화면에 원인을 그대로 보여준다
            status, payload = 500, {"error": str(e)}
        self.send_json(status, payload)

    def do_POST(self):
        # 쓰기는 관심 품목 저장 하나뿐이다
        if urlparse(self.path).path != "/api/watch":
            return self.send_json(404, {"error": "없는 주소입니다."})
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 10_000)
            status, payload = 200, update_watch(json.loads(self.rfile.read(length) or b"{}"))
        except Exception as e:
            status, payload = 400, {"error": str(e)}
        self.send_json(status, payload)

    def send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    # Windows에서는 재사용 옵션이 켜져 있으면 같은 포트에 서버가 중복으로 떠서
    # 예전 서버가 요청을 가로챈다. 꺼 두면 두 번째 실행은 바로 실패한다.
    allow_reuse_address = False


def lan_ip() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8517)
    p.add_argument("--lan", action="store_true", help="같은 와이파이 기기에서도 접속 허용")
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    # localhost는 IPv6(::1)로 풀려 같은 포트를 쓰는 다른 프로그램에 붙을 수 있어 IPv4 주소로 연다
    local = f"http://127.0.0.1:{args.port}"
    try:
        server = Server((host, args.port), Handler)
    except OSError:
        print(f"이미 대시보드가 켜져 있습니다: {local}")
        if not args.no_browser:
            webbrowser.open(local)
        return
    print(f"대시보드: {local}")
    if args.lan:
        print(f"휴대폰(같은 와이파이): http://{lan_ip()}:{args.port}")
    print("끄려면 이 창을 닫거나 Ctrl+C")
    if not args.no_browser:
        webbrowser.open(local)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
