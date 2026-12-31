"""즐겨찾기 시세 알림 보내기 (Firebase Cloud Messaging, 표준 라이브러리 + openssl).

앱이 품목마다 정해진 '주제'를 휴대폰에서 직접 구독하고, 서버는 주제로만 보낸다.
그래서 누가 무엇을 즐겨찾기했는지 이 서버에는 남지 않는다.

  python3 server/push.py             오늘 시세가 있으면 아침·저녁 한 번씩 보낸다
  python3 server/push.py --dry-run   보내지 않고 문구만 본다
비밀 키(server/firebase-key.json)가 없으면 아무것도 하지 않는다. 이 파일은 절대 저장소에 올리지 않는다.
"""
import argparse, base64, json, os, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
KEY = BASE / "server" / "firebase-key.json"
SITE = BASE / "site_pc" / "data"
SENT = BASE / "data" / "push_sent.json"
KST = timezone(timedelta(hours=9))
MORNING, EVENING = 9, 17   # 9시면 그날 경매의 95% 이상이 끝나 있다. 아침에 못 보냈으면 11·13시 수집 때 다시 해 본다
WORKERS = 8
UP, DOWN, SAME = "#d92d2a", "#1c62d1", "#0a6c42"   # 알림 동그라미 색: 오르면 빨강, 내리면 파랑 (앱과 같은 뜻)
MAX_FAILS = 20          # 이만큼 실패하면 멈춘다 (키 오류·한도 초과)


def topic(item, variety, unit):
    """앱(simple.html)의 alertTopic과 반드시 같아야 한다"""
    return "p1." + urllib.parse.quote("|".join([item, variety or "", unit or ""]), safe="")


def message(date, item, r, when=""):
    variety = r["variety"] or ""
    # 앱과 같은 이름: 품종이 품목과 같거나 비었으면 품목만
    name = item if not variety or variety == item else f"{item} {variety}"
    won = lambda v: f"{round(v / 100) * 100:,}원"
    diff = round((r["avg"] - r["prev_avg"]) / 100) * 100 if r.get("prev_avg") else None
    if diff is None:
        lines = []
    elif diff:
        lines = [f"{'▲' if diff > 0 else '▼'} 지난 경매보다 {abs(diff):,}원 {'올랐어요' if diff > 0 else '내렸어요'}"]
    else:
        lines = ["지난 경매와 비슷해요"]
    y1 = (r.get("past") or {}).get("y1")
    lines.append(f"{when} 전국 평균".strip() + (f" (작년 이맘때 {won(y1)})" if y1 else ""))
    # 이름이 길면 제목 끝이 잘려 가격이 안 보일 수 있다: 가격을 아래 줄 맨 앞에 쓴다
    title, price = f"{name} {r['unit'] or ''}".strip(), won(r["avg"])
    if len(title) <= 13:
        title += f"  {price}"
    else:
        lines[0] = f"{price}  {lines[0].replace('지난 경매보다 ', '')}"   # 한 줄에 들어가게
        if diff:
            lines[1] += ", 지난 경매와 비교"
    t = topic(item, variety, r["unit"])
    return {"topic": t,
            "notification": {"title": title, "body": "\n".join(lines)},
            "data": {"item": item, "variety": variety, "unit": r["unit"] or "", "date": date},
            "android": {"ttl": "28800s",  # 8시간 지나면 버린다 (꺼져 있던 휴대폰에 묵은 시세가 가지 않게)
                        "notification": {"channel_id": "oneulgongpan", "tag": t, "color": UP if diff and diff > 0 else DOWN if diff else SAME}}}


def messages(when="", site=SITE):
    """(날짜, 그날 거래가 있는 모든 품목·품종·단위의 알림)"""
    simple = json.loads((site / "simple.json").read_text("utf-8"))
    out = []
    for item, f in simple["files"].items():
        d = json.loads((site / "items" / f).read_text("utf-8"))
        if d["date"] == simple["date"]:
            out += [message(d["date"], item, r, when) for r in d["rows"] if r.get("avg")]
    # 같은 이름이 두 줄이면 앱이 보여 주는 첫 줄만 보낸다
    first = {}
    for m in out:
        first.setdefault(m["topic"], m)
    return simple["date"], list(first.values())


def b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def signed_jwt(key, now):
    claims = {"iss": key["client_email"], "scope": "https://www.googleapis.com/auth/firebase.messaging",
              "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600}
    head = b64(b'{"alg":"RS256","typ":"JWT"}') + "." + b64(json.dumps(claims).encode())
    fd, pem = tempfile.mkstemp()   # 본인만 읽을 수 있게 만들어지는 임시 파일
    try:
        with os.fdopen(fd, "w") as f:
            f.write(key["private_key"])
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", pem], input=head.encode(),
                             capture_output=True, check=True).stdout
    finally:
        os.unlink(pem)
    return head + "." + b64(sig)


def access_token(key):
    data = urllib.parse.urlencode({"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                                   "assertion": signed_jwt(key, int(time.time()))}).encode()
    with urllib.request.urlopen("https://oauth2.googleapis.com/token", data, timeout=30) as r:
        return json.load(r)["access_token"]


def send_all(msgs, post, max_fails=MAX_FAILS):
    """(보낸 수, 실패 수). 실패가 많으면 남은 것은 보내지 않는다."""
    ok, bad, lock = 0, 0, threading.Lock()

    def one(m):
        nonlocal ok, bad
        if bad >= max_fails:
            return
        for wait in (2, 8, None):
            try:
                post(m)
                with lock:
                    ok += 1
                return
            except urllib.error.HTTPError as e:
                if e.code not in (429, 500, 503) or wait is None:
                    break
            except OSError:
                if wait is None:
                    break
            time.sleep(wait)
        with lock:
            bad += 1

    with ThreadPoolExecutor(WORKERS) as ex:
        list(ex.map(one, msgs))
    return ok, bad


def slot(now):
    """지금 보낼 차례: 아침, 마감, 또는 아직 아님("")"""
    return "마감" if now.hour >= EVENING else "아침" if now.hour >= MORNING else ""


def due(date, now, sent):
    """sent는 마지막으로 보낸 '날짜 차례' (예: 2026-12-31 아침)"""
    return date == now.date().isoformat() and bool(slot(now)) and sent != f"{date} {slot(now)}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not a.dry_run and not KEY.exists():
        return print("알림: 키 파일이 없어 보내지 않습니다")
    now = datetime.now(KST)
    date, msgs = messages(f"오늘 {slot(now)}" if slot(now) else "")
    if a.dry_run:
        for m in msgs[:5]:
            print(m["notification"])
        return print(f"{date} 알림 {len(msgs)}개 (보내지 않음)")
    sent = json.loads(SENT.read_text("utf-8")).get("sent", "") if SENT.exists() else ""
    if not due(date, now, sent):
        return print(f"알림: 보낼 때가 아닙니다 (시세 {date}, 마지막 발송 {sent or '없음'})")
    key = json.loads(KEY.read_text("utf-8"))
    token = access_token(key)
    url = f"https://fcm.googleapis.com/v1/projects/{key['project_id']}/messages:send"

    def post(m):
        req = urllib.request.Request(url, json.dumps({"message": m}).encode(),
                                     {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=20).read()

    # 보내기 전에 적어 둔다: 중간에 끊겨도 같은 알림이 두 번 가지 않게
    SENT.write_text(json.dumps({"sent": f"{date} {slot(now)}"}, ensure_ascii=False), "utf-8")
    ok, bad = send_all(msgs, post)
    if not ok:
        SENT.unlink()   # 하나도 못 보냈으면 다음 수집 때 다시 해 본다
    print(f"알림: {date} {ok}개 보냄, {bad}개 실패")
    if bad:
        sys.exit(1)


if __name__ == "__main__":
    main()
