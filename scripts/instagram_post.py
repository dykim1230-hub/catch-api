"""이번 주 피드 5개를 인스타그램 캐러셀 게시물 하나로 올린다.

- 인스타 전용 이미지(catch-web/ig/{id}.jpg → catch.ahdoyoon.site/ig/{id}.jpg)를 쓴다. 웹사이트용 img/와 별개다.
  5개 모두 있어야 올린다. 하나라도 없으면 다음 실행을 기다린다.
- 최근 MIN_GAP_DAYS일 안에 이 계정에 올린 글이 있으면 올리지 않는다(같은 주 중복 방지).
- 캡션은 피드에 이미 있는 문구(name, description, see_it_ko)로 만든다. 추가 API 비용 없음.

환경변수: INSTAGRAM_TOKEN, INSTAGRAM_USER_ID (토큰에 instagram_content_publish 권한 필요)
DRY_RUN=1 이면 올리지 않고 캡션과 이미지 주소만 출력한다.
FORCE=1 이면 최근 게시 여부를 보지 않고 올린다(수동 재게시용).
표준 라이브러리만 쓴다.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://catch-api-xin9.onrender.com/buzz/latest"
SITE = "https://catch.ahdoyoon.site/"
SITE_IMG = SITE + "ig/{id}.jpg"  # 인스타 전용 이미지 (JPEG, 비율 4:5 권장)
GRAPH_URL = "https://graph.facebook.com/v23.0"
MIN_GAP_DAYS = 6
KST = timezone(timedelta(hours=9))


def get(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "catch-instagram-post"})
    return urllib.request.urlopen(req, timeout=timeout)


def has_image(trend_id):
    try:
        with get(SITE_IMG.format(id=trend_id), timeout=30) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def graph(method, path, params):
    """Graph API 호출. 오류 문구에 토큰이 든 URL이 섞이지 않게 상태 코드와 응답 본문만 남긴다."""
    data = urllib.parse.urlencode(params).encode()
    url = f"{GRAPH_URL}/{path}"
    if method == "GET":
        req = urllib.request.Request(url + "?" + data.decode())
    else:
        req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        sys.exit(f"Graph API {method} {path.split('?')[0]} 실패 {e.code}: {body}")


def hashtag(text):
    return "#" + "".join(ch for ch in text if ch.isalnum())


def build_caption(feed):
    day = feed.get("date", "")
    lines = [f"CATCH — what Seoul is wearing this week ({day})", ""]
    tags = ["#CATCH", "#서울패션", "#패션트렌드"]
    for t in feed["trends"]:
        lines.append(f"{t['rank']}. {t['name']} {t.get('status_label', '')}".rstrip())
        if t.get("description"):
            lines.append(t["description"])
        lines.append("")
        if t.get("see_it_ko"):
            tag = hashtag(t["see_it_ko"])
            if tag not in tags:
                tags.append(tag)
    lines.append(f"More → {SITE}")
    lines.append("")
    lines.append(" ".join(tags[:30]))  # 인스타 해시태그는 글당 30개까지
    return "\n".join(lines)[:2200]  # 캡션 최대 2,200자


def posted_recently(token, user_id):
    data = graph("GET", f"{user_id}/media", {"fields": "id,timestamp", "limit": 5, "access_token": token})
    since = datetime.now(timezone.utc) - timedelta(days=MIN_GAP_DAYS)
    for m in data.get("data", []):
        ts = datetime.strptime(m["timestamp"], "%Y-%m-%dT%H:%M:%S%z")
        if ts >= since:
            return ts
    return None


def wait_ready(container_id, token):
    # 컨테이너가 FINISHED가 돼야 게시할 수 있다
    for _ in range(30):
        status = graph("GET", container_id, {"fields": "status_code", "access_token": token}).get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            sys.exit(f"컨테이너 {container_id} 상태 {status}")
        time.sleep(5)
    sys.exit(f"컨테이너 {container_id}가 준비되지 않음")


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    token = os.environ.get("INSTAGRAM_TOKEN", "")
    user_id = os.environ.get("INSTAGRAM_USER_ID", "")
    if not dry and (not token or not user_id):
        sys.exit("secret이 비어 있음: " + ", ".join(k for k, v in
                 (("INSTAGRAM_TOKEN", token), ("INSTAGRAM_USER_ID", user_id)) if not v))

    with get(API) as r:
        feed = json.load(r)
    trends = sorted(feed["trends"], key=lambda t: t["rank"])
    feed["trends"] = trends

    missing = [t["id"] for t in trends if not has_image(t["id"])]
    if missing:
        print("인스타용 이미지(ig/)가 아직 없어 올리지 않음:", ", ".join(missing))
        return

    caption = build_caption(feed)
    urls = [SITE_IMG.format(id=t["id"]) for t in trends]
    if dry:
        print(caption)
        print("\n".join(urls))
        return

    last = None if os.environ.get("FORCE") == "1" else posted_recently(token, user_id)
    if last:
        print(f"{MIN_GAP_DAYS}일 안에 올린 글이 있어 건너뜀: {last.astimezone(KST):%Y-%m-%d %H:%M} KST")
        return

    children = []
    for url in urls:
        c = graph("POST", f"{user_id}/media",
                  {"image_url": url, "is_carousel_item": "true", "access_token": token})
        children.append(c["id"])
    for c in children:
        wait_ready(c, token)
    carousel = graph("POST", f"{user_id}/media", {"media_type": "CAROUSEL", "children": ",".join(children),
                                                   "caption": caption, "access_token": token})
    wait_ready(carousel["id"], token)
    published = graph("POST", f"{user_id}/media_publish", {"creation_id": carousel["id"], "access_token": token})
    print("게시함:", published.get("id"))


if __name__ == "__main__":
    sys.exit(main())
