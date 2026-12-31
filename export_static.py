"""부모님용 쉬운 화면(web/simple.html)을 인터넷에 올릴 정적 사이트로 내보낸다.

  py export_static.py --out site

GitHub Actions가 수집 직후 실행해 GitHub Pages에 올린다. 서버 없이 동작하도록
dashboard.py의 /api/simple, /api/item 응답을 JSON 파일로 미리 만들어 둔다.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
from datetime import datetime
from pathlib import Path

import dashboard
import history

BASE_DIR = Path(__file__).resolve().parent
APP_NAME = "오늘공판"


def slim(v):
    """파일 크기를 줄이려고 소수점을 정리한다 (화면은 원 단위로만 보여준다)."""
    if isinstance(v, float):
        return round(v) if abs(v) >= 100 else round(v, 1)
    if isinstance(v, dict):
        return {k: slim(x) for k, x in v.items()}
    if isinstance(v, list):
        return [slim(x) for x in v]
    return v


BASE_ICONS = Path(__file__).resolve().parent / "web" / "icons"  # 홈 화면에 추가했을 때의 아이콘


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(slim(data), ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


# ---------------------------------------------------------------- 사이트

MANIFEST = {
    "id": "./",
    "name": APP_NAME,
    "description": "전국 공영도매시장 경매 시세를 큰 글씨로 보는 앱",
    "categories": ["business", "utilities"],
    "short_name": APP_NAME,
    "lang": "ko",
    "start_url": "./",
    "scope": "./",
    "display": "standalone",
    "background_color": "#ecf2ee",
    "theme_color": "#0a6c42",
    "icons": [
        {"src": "icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        {"src": "icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
    ],
}

# 화면은 캐시해 두고, 시세(JSON)는 항상 새로 받되 인터넷이 끊기면 마지막 시세를 보여준다.
# 캐시 이름에 빌드 시각을 넣어 배포할 때마다 sw.js 내용이 바뀌게 한다 → 휴대폰이 새 버전을 알아채고 옛 캐시를 지운다.
SERVICE_WORKER = """
const CACHE = "sise-__BUILD__";
self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(["./", "manifest.webmanifest", "icons/icon-192.png"])));
  self.skipWaiting();
});
self.addEventListener("activate", (e) => e.waitUntil(
  caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim())
));
self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET") return;
  e.respondWith(
    fetch(e.request)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE).then((c) => c.put(e.request, copy));
        return res;
      })
      .catch(() => caches.match(e.request, { ignoreSearch: true }))
  );
});
""".lstrip()

# 앱 스토어 등록에 필요한 개인정보처리방침 (앱 안 '앱 정보'에서도 연결)
PRIVACY_HTML = """<!doctype html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>개인정보처리방침 - 오늘공판</title>
<style>body{margin:0;background:#eef2ef;color:#121614;font:1.1rem/1.6 "Malgun Gothic",system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:24px 18px 48px}h1{font-size:1.6rem}h2{font-size:1.2rem;margin-top:28px}
a{color:#0d5c36}</style></head>
<body><main>
<h1>개인정보처리방침</h1>
<p>‘오늘공판’ 앱(이하 “앱”)은 이름·전화번호·위치 같은 개인정보를 수집하지 않습니다. 시세 알림을 켠 경우에만 알림을 보내는 데 필요한 정보가 구글로 전송됩니다(2번).</p>
<h2>1. 수집하는 정보</h2>
<p>앱은 회원가입이 없고, 이름·전화번호·위치 등 개인정보를 운영자 서버로 보내거나 저장하지 않습니다.</p>
<h2>2. 시세 알림을 켠 경우</h2>
<p>시세 알림은 처음에 꺼져 있으며, ‘시세 알림 받기’를 누르고 휴대폰의 알림 권한을 허용한 경우에만 동작합니다. 알림은 구글의 Firebase Cloud Messaging으로 보냅니다.</p>
<p>· 구글로 전송되는 정보: 앱 설치를 구분하는 번호(알림 토큰, Firebase 설치 ID), 알림을 받기로 한 품목, 앱 버전 등 알림 전달에 필요한 기술 정보<br>
· 쓰는 목적: 고른 품목의 시세 알림 전달<br>
· 운영자 서버에는 누가 어떤 품목의 알림을 켰는지 저장하지 않습니다.<br>
· 그만 받기: 앱에서 ‘시세 알림 켜짐’을 다시 누르면 그 품목의 알림이 해지됩니다. 앱을 지우면 알림이 더 오지 않습니다.<br>
· 구글의 처리 방법: <a href="https://firebase.google.com/support/privacy?hl=ko">Firebase의 개인정보 보호 및 보안</a></p>
<h2>3. 휴대폰 안에 저장되는 정보</h2>
<p>즐겨찾기한 품목, 고른 지역, 글씨 크기 설정, 읽은 소식 표시, 알림을 켠 품목, ‘얼마 받을까’에 넣은 숫자와 판매 일지는 이용자 휴대폰(브라우저 저장소)에 저장되며 앱 운영자에게 전송되지 않습니다. 앱을 지우거나 브라우저 데이터를 지우면 함께 삭제됩니다.</p>
<h2>4. 시세 자료의 출처</h2>
<p>시세는 공공데이터포털에서 제공하는 한국농수산식품유통공사(aT) 전국 공영도매시장 경매 정보를 가공한 것입니다. 앱은 해당 기관을 대표하거나 제휴되어 있지 않으며, 실제 거래 가격과 차이가 있을 수 있습니다.</p>
<h2>5. 광고·제3자 제공</h2>
<p>앱에는 광고가 없고, 이용자 정보를 팔거나 광고에 쓰지 않습니다. 시세 알림을 켠 경우에는 알림 전달을 위해 2번의 정보를 구글이 처리합니다.</p>
<h2>6. 문의</h2>
<p>문의는 앱을 내려받은 스토어의 개발자 연락처로 보내 주세요.</p>
<p>시행일: 2026년 12월 30일</p>
<p><a href="./">← 앱으로 돌아가기</a></p>
</main></body></html>
"""

HEAD = """<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="icons/icon-192.png">"""


def build(out: Path) -> None:
    if out.exists():
        shutil.rmtree(out)
    (out / "data" / "items").mkdir(parents=True)
    (out / "icons").mkdir()

    simple = dashboard.api_simple({})
    if not simple["date"]:
        raise SystemExit("수집된 데이터가 없어 내보낼 수 없습니다.")
    simple["watch"] = []  # 공개 앱: 즐겨찾기는 각자 빈 상태로 시작한다

    # 품목 이름에는 괄호·공백이 섞여 있어 파일 이름은 번호로 쓰고 이름→파일 표를 함께 내보낸다
    files, wanted, owners = {}, [], []
    pages: dict[str, dict] = {}
    for i, name in enumerate(dict.fromkeys(n["item"] for n in simple["names"])):
        item = dashboard.api_item({"name": name})
        if item["rows"]:
            files[name] = f"i{i}.json"
            pages[name] = item
            for r in item["rows"]:
                wanted.append(({"item": name, "variety": r["variety"], "unit": r["unit"]}, item["date"]))
                owners.append(files[name])
    simple["files"] = files

    # 작년·재작년 이맘때 가격 (history.py가 받아 둔 만큼만. 없으면 화면에서 그 칸이 빠진다)
    keys = [(k["item"], k["variety"], k["unit"]) for k, _ in wanted]
    dates = {(k["item"], k["variety"], k["unit"]): d for k, d in wanted}
    dates_kg = {(i, v, dashboard.KG_UNIT): d for (i, v, _), d in dates.items()}
    past_all = history.past_prices(dates)
    for name, item in pages.items():
        for r in item["rows"]:
            r["past"] = past_all.get((name, r["variety"], r["unit"]))
        write_json(out / "data" / "items" / files[name], item)

    # 지역 상세는 사용자가 고른 지역 것만 받도록 지역·품목별 파일로 따로 낸다:
    # data/r/<지역코드>/<품목 파일> = 품목 파일의 rows 순서대로 지역 상세(없으면 null)
    regions = []
    for reg in simple["regions"]:
        locals_ = dashboard.region_locals(reg["code"], wanted)
        past_reg = history.past_prices({**dates_kg, **dates}, reg["code"])
        for k, loc in zip(keys, locals_):
            if loc and loc.get("conv"):  # 1kg로 기록하는 시장: 지난 가격도 같은 무게로 바꾼다
                kg = past_reg.get((k[0], k[1], dashboard.KG_UNIT))
                loc["past"] = kg and {k2: round(x * loc["conv"]) for k2, x in kg.items()}
            elif loc:
                loc["past"] = past_reg.get(k)
        per_file: dict[str, list] = {}
        for f, loc in zip(owners, locals_):
            per_file.setdefault(f, []).append(loc)
        written = 0
        for f, locs in per_file.items():
            if any(locs):
                write_json(out / "data" / "r" / reg["code"] / f, locs)
                written += 1
        if written:
            regions.append(reg)
    simple["regions"] = regions
    write_json(out / "data" / "simple.json", simple)

    html = (BASE_DIR / "web" / "simple.html").read_text(encoding="utf-8")
    for marker, replacement in [
        ("const STATIC_DATA = false;", "const STATIC_DATA = true;"),
        ("<!-- export:head -->", HEAD),
    ]:
        if marker not in html:
            raise SystemExit(f"simple.html에서 '{marker}'를 찾지 못했습니다.")
        html = html.replace(marker, replacement)
    (out / "index.html").write_text(html, encoding="utf-8")
    write_json(out / "manifest.webmanifest", MANIFEST)
    build_id = datetime.now().strftime("%Y%m%d%H%M%S")
    (out / "sw.js").write_text(SERVICE_WORKER.replace("__BUILD__", build_id), encoding="utf-8")
    for size in (192, 512):
        shutil.copyfile(BASE_ICONS / f"icon-{size}.png", out / "icons" / f"icon-{size}.png")
    shutil.copytree(BASE_ICONS.parent / "sounds", out / "sounds")  # 알림 소리 미리 듣기
    (out / "privacy.html").write_text(PRIVACY_HTML, encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")  # GitHub Pages가 파일을 그대로 올리게 한다

    print(f"{simple['date']} 기준, 품목 {len(files)}개 → {out}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--out", default="site")
    args = p.parse_args()
    build(BASE_DIR / args.out)


if __name__ == "__main__":
    main()
