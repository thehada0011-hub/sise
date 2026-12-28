"""첫 화면 '농사 소식': 농림축산식품부 보도자료·설명자료에서 농사짓는 분께 쓸모 있는 제목만 골라 둔다.

  python3 news.py        # 받아서 data/news.json 에 저장하고 목록을 보여 준다

제목·날짜·원문 주소만 쓰고 본문과 사진은 싣지 않는다. 제목은 고치지 않는다 (병해충 소식은 틀리면 안 된다).
농촌진흥청 병해충 발생정보(ncpms.rda.go.kr)는 수익이 있는 서비스에 쓰려면 사전 허락이 필요해서
자료를 가져오지 않고 화면에서 바로가기만 연다.
"""

from __future__ import annotations

import html
import json
import re
import urllib.request
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

import collector as c

PATH = c.DATA_DIR / "news.json"
SITE = "https://www.mafra.go.kr/"
FEEDS = [f"{SITE}bbs/home/{board}/rssList.do?row=200" for board in (792, 793)]  # 보도자료, 설명자료
KEEP_DAYS = 21        # 보통 소식
KEEP_PEST_DAYS = 60   # 병해충 소식은 더 오래 둔다
MAX_NEWS = 10
MAX_PEST = 3

PEST = re.compile(r"병해충|바이러스|화상병|탄저병|역병|해충|멸구|나방|총채벌레|진딧물")
FARM = re.compile(r"농약|비료|농자재|한파|대설|폭설|냉해|저온|우박|가뭄|폭염|호우|태풍|재해|보험|직불|면세유|농업인|청년농|농가"
                  r"|농지|영농|계절근로|일손|도매시장|도매법인|수급|가격안정|생산량|채소|과일|과수|농업기계|비닐|시설하우스|귀농")
# 가축 소식과 행사·인사 소식은 뺀다
LIVESTOCK = re.compile(r"조류인플루엔자|구제역|럼피스킨|돼지|가축|축산|한우|낙농|계란|산란계|오리|반려|동물|감염병")
EVENT = re.compile(r"장관|차관|실장|회의|위촉|시상|수상|수여|성료|워크숍|포럼|공무원|K-|수출|푸드|개최|논의|경진대회")
# 이 병이 옮는 작물 (농식품부 설명자료 기준): 제목에 없는 작물도 즐겨찾기와 이어 준다
HOSTS = {"토마토갈색주름과실바이러스": ["토마토", "고추", "파프리카"], "과수화상병": ["사과", "배"]}
CROPS = ["토마토", "고추", "파프리카", "오이", "딸기", "호박", "수박", "참외", "멜론", "가지", "상추", "배추", "무", "양파", "마늘",
         "대파", "감자", "고구마", "사과", "포도", "복숭아", "감귤", "단감", "자두", "매실"]


def parse(xml: str) -> list[dict]:
    out = []
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        get = lambda tag: (re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S) or [None, ""])[1]
        title = re.sub(r"<!\[CDATA\[|\]\]>", "", get("title"))
        title = " ".join(html.unescape(title).split())
        url = html.unescape(get("link")).strip()
        try:
            day = parsedate_to_datetime(get("pubDate").strip()).date()
        except (TypeError, ValueError):
            continue
        if title and url.startswith(SITE):
            out.append({"title": title, "url": url, "date": day.isoformat()})
    return out


def pick(items: list[dict], today: date) -> list[dict]:
    """병해충 소식을 앞에, 그다음 새 소식 순서로."""
    chosen, seen = [], set()
    for it in sorted(items, key=lambda x: x["date"], reverse=True):
        title = it["title"]
        pest = bool(PEST.search(title))
        keep = KEEP_PEST_DAYS if pest else KEEP_DAYS
        if title in seen or date.fromisoformat(it["date"]) < today - timedelta(days=keep) or LIVESTOCK.search(title):
            continue
        if not pest and (EVENT.search(title) or not FARM.search(title)):
            continue
        seen.add(title)
        row = dict(it)
        if pest:
            crops = [x for x in CROPS if len(x) > 1 and x in title]
            for disease, hosts in HOSTS.items():
                if disease in title:
                    crops += hosts
            row.update(pest=True, crops=list(dict.fromkeys(crops)))
        chosen.append(row)
    pests = [x for x in chosen if x.get("pest")][:MAX_PEST]
    return (pests + [x for x in chosen if not x.get("pest")])[:MAX_NEWS]


def refresh() -> list[dict]:
    """새로 받아 저장한다. 한 곳이라도 못 받으면 지난번 목록을 그대로 둔다."""
    items = []
    for url in FEEDS:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            got = parse(r.read().decode("utf-8", "replace"))
        if not got:
            raise ValueError(f"소식 목록이 비어 있음: {url}")
        items += got
    news = pick(items, date.today())
    PATH.parent.mkdir(exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"at": datetime.now().isoformat(timespec="minutes"), "items": news}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(PATH)
    return news


def load() -> list[dict]:
    """저장해 둔 목록. 오래 못 받았으면 날짜가 지난 소식은 뺀다."""
    try:
        items = json.loads(PATH.read_text(encoding="utf-8"))["items"]
    except (OSError, ValueError, KeyError):
        return []
    today = date.today()
    return [x for x in items if date.fromisoformat(x["date"]) >= today - timedelta(days=KEEP_PEST_DAYS if x.get("pest") else KEEP_DAYS)]


if __name__ == "__main__":
    for n in refresh():
        print(n["date"], "[병해충]" if n.get("pest") else "", n["title"], n.get("crops") or "")
