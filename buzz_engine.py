"""
CATCH Buzz Engine — 신호 수집 + 점수 계산
트렌드 목록은 Firestore catch_config/trends 에서 로드됩니다 (main.py 참조).
신호원: Naver DataLab · Google Trends · Naver 블로그 글 수 · YouTube 영상 수 · 인스타그램 해시태그 게시물 수
"""
import os
import re
import html
import json
import math
import time
import logging
from datetime import date, datetime, timedelta
import requests

logger = logging.getLogger(__name__)

NAVER_MAX_GROUPS = 5
NAVER_WEEKS = 8
BLOG_URL = "https://naverapihub.apigw.ntruss.com/search/v1/blog"
BLOG_PAGE_SIZE = 100
BLOG_MAX_START = 1000
BLOG_FULL_SCALE = 10000  # 한 주 글 수가 이만큼이면 100점. 1,000이면 상위 아이템이 모두 100점이 됨 (2026-11-28)
# 한 주 글 수가 이만큼 이하면 0점. 0부터 로그를 재면 상위권이 80점대에 몰려 차이가 안 났다 (2026-12-05)
BLOG_ZERO_SCALE = 100
YOUTUBE_URL = "https://www.googleapis.com/youtube/v3/search"
YOUTUBE_WEEKS = 2  # 호출 1회가 100유닛이라 변화량에 필요한 2주만 본다
YOUTUBE_PAGE_SIZE = 50
YOUTUBE_MAX_PAGES = 2  # 키워드당. 호출 수 = 트렌드 × 키워드 × 페이지
YOUTUBE_MAX_KEYWORDS = 3
MIN_READ_DAYS = 2  # 호출 한도로 일부만 읽은 주는 이만큼 읽었을 때만 주간 값을 추정한다
SPELLING_VARIANTS = {"재킷": "자켓", "카디건": "가디건"}
YOUTUBE_FULL_SCALE = 100  # 한 주 영상 수가 이만큼이면 100점 (실제 분포를 보고 조정)
# Google·네이버는 "검색" 한 묶음이라, 어느 한쪽이 없어도 검색 비중은 그대로다.
SEARCH_SPLIT = {"google": 0.60, "naver": 0.40}
WEIGHTS = {"search": 0.30, "blog": 0.10, "youtube": 0.20, "instagram": 0.40}
GRAPH_URL = "https://graph.facebook.com/v23.0"
# 페이지마다 1~2개만 와서 끝까지 읽으면 해시태그당 30번 가까이 호출하게 된다.
# 앱 한도는 호출 수보다 처리 시간(total_time)이 먼저 차서 호출 약 80번이면 100%가 된다(2026-12-05 측정).
# 그래서 해시태그당 이만큼만 읽고, 다 못 읽으면 읽은 구간의 게시 속도로 24시간 값을 추정한다.
INSTAGRAM_MAX_PAGES = 10
INSTAGRAM_MAX_TAGS = 2  # 트렌드당 시도할 해시태그 수 (없는 해시태그면 다음 키워드). 7일에 30개 한도가 있다
INSTAGRAM_USAGE_LIMIT = 90  # 앱 사용률(호출 수·처리 시간 중 큰 값, %)이 이만큼 차면 나머지는 건너뛴다
INSTAGRAM_MIN_HOURS = 1  # 추정할 때 읽은 구간이 이보다 짧으면 이 값으로 본다 (과대 추정 방지)
INSTAGRAM_FULL_SCALE = 300  # 24시간 게시물 수가 이만큼이면 100점 (실제 분포를 보고 조정)
TAG_PATTERN = re.compile(r"<[^>]+>")
# 단독으로 쓰면 무관한 글까지 잡히는 넓은 검색어 (공백 제거 후 비교)
BROAD_KEYWORDS = {
    "스트릿패션", "데일리룩", "코디", "패션", "아우터",
    "스카프", "머플러", "패딩", "니트", "코트", "재킷", "자켓", "가디건", "카디건",
    "바지", "팬츠", "청바지", "스커트", "원피스", "가방", "신발", "모자",
}


# ── 신호 수집 함수 ────────────────────────────────────────────────────────────

def get_google_signal(trend: dict) -> float:
    """Google Trends 7일 평균 관심도 (0-100). 실패 시 -1."""
    try:
        from pytrends.request import TrendReq
        kws = trend.get("google_kw", [])[:5]
        if not kws:
            return -1.0
        pt = TrendReq(hl="ko", tz=540, timeout=(10, 30), retries=2, backoff_factor=1.0)
        pt.build_payload(kws, cat=0, timeframe="now 7-d", geo="KR")
        df = pt.interest_over_time()
        if df.empty:
            return -1.0
        return float(df[kws].mean(axis=1).mean())
    except Exception as e:
        logger.warning(f"[Google Trends] {trend['id']}: {e}")
        return -1.0


def get_naver_weekly(trends: list, client_id: str, client_secret: str) -> list:
    """
    Naver DataLab 주간 평균 목록(오래된 주 → 최근 주, 0-100). 이번 주 데이터가 없으면 None.
    DataLab 비율은 요청 안의 최댓값이 100인 상대값이라, 다른 요청의 값과 비교할 수 없다.
    그래서 트렌드들과 여러 주를 한 요청에 함께 넣어 같은 기준의 값을 받는다.
    한 요청 최대 5그룹이므로 초과분은 수집하지 않는다.
    """
    weekly = [None] * len(trends)
    if not client_id or not client_secret:
        return weekly
    targets = [(i, t) for i, t in enumerate(trends) if t.get("naver_kw")]
    if len(targets) > NAVER_MAX_GROUPS:
        logger.warning(f"[Naver DataLab] 트렌드 {len(targets)}개 중 {NAVER_MAX_GROUPS}개만 수집")
        targets = targets[:NAVER_MAX_GROUPS]
    if not targets:
        return weekly
    try:
        # 오늘은 아직 집계 중이라 어제까지만 본다
        end = date.today() - timedelta(days=1)
        start = end - timedelta(days=NAVER_WEEKS * 7 - 1)
        body = {
            "startDate": start.strftime("%Y-%m-%d"),
            "endDate": end.strftime("%Y-%m-%d"),
            "timeUnit": "date",
            "keywordGroups": [
                {"groupName": t["id"], "keywords": t["naver_kw"][:5]} for _, t in targets
            ],
        }
        r = requests.post(
            "https://naverapihub.apigw.ntruss.com/search-trend/v1/search",
            json=body,
            headers={
                "X-NCP-APIGW-API-KEY-ID": client_id,
                "X-NCP-APIGW-API-KEY": client_secret,
                "Content-Type": "application/json",
            },
            timeout=10,
        )
        r.raise_for_status()
        by_id = {item["title"]: item["data"] for item in r.json().get("results", [])}
        for i, t in targets:
            totals = [0.0] * NAVER_WEEKS
            has_this_week = False
            for point in by_id.get(t["id"], []):
                days_ago = (end - date.fromisoformat(point["period"])).days
                week = NAVER_WEEKS - 1 - days_ago // 7
                if 0 <= week < NAVER_WEEKS:
                    totals[week] += point["ratio"]
                    has_this_week = has_this_week or week == NAVER_WEEKS - 1
            if has_this_week:
                # 검색량이 없는 날은 응답에서 빠지므로 7일로 나눈다
                weekly[i] = [total / 7 for total in totals]
    except Exception as e:
        logger.warning(f"[Naver DataLab] {e}")
    return weekly


def _naver_sums(groups: list, start: date, end: date, client_id: str, client_secret: str) -> dict:
    """한 요청(최대 5그룹)의 그룹별 비율 합계. 응답에 없는 그룹은 0."""
    r = requests.post(
        "https://naverapihub.apigw.ntruss.com/search-trend/v1/search",
        json={
            "startDate": start.strftime("%Y-%m-%d"),
            "endDate": end.strftime("%Y-%m-%d"),
            "timeUnit": "date",
            "keywordGroups": [{"groupName": t["id"], "keywords": t["naver_kw"][:5]} for t in groups],
        },
        headers={
            "X-NCP-APIGW-API-KEY-ID": client_id,
            "X-NCP-APIGW-API-KEY": client_secret,
            "Content-Type": "application/json",
        },
        timeout=10,
    )
    r.raise_for_status()
    sums = {t["id"]: 0.0 for t in groups}
    for item in r.json().get("results", []):
        sums[item["title"]] = sum(point["ratio"] for point in item.get("data", []))
    return sums


def get_naver_this_week(trends: list, client_id: str, client_secret: str) -> list:
    """
    최근 7일 검색량을 트렌드끼리 비교할 수 있는 값으로 반환한다(같은 순서, 없으면 0).
    한 요청에 5그룹까지만 넣을 수 있어 5개가 넘으면 여러 번 요청한다.
    DataLab 값은 요청마다 기준이 달라서, 첫 요청에서 검색량이 가장 많은 트렌드를
    기준으로 삼아 나머지 요청에 함께 넣고 그 값의 비율로 맞춘다.
    """
    targets = [t for t in trends if t.get("naver_kw")]
    if not client_id or not client_secret or not targets:
        return [0.0] * len(trends)
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=6)
    first = targets[:NAVER_MAX_GROUPS]
    values = _naver_sums(first, start, end, client_id, client_secret)
    anchor = max(first, key=lambda t: values[t["id"]])
    anchor_value = values[anchor["id"]]
    rest = targets[NAVER_MAX_GROUPS:]
    if rest and anchor_value <= 0:
        raise RuntimeError("기준 트렌드의 검색량이 0이라 비교할 수 없음")
    for k in range(0, len(rest), NAVER_MAX_GROUPS - 1):
        chunk = rest[k:k + NAVER_MAX_GROUPS - 1]
        sums = _naver_sums([anchor] + chunk, start, end, client_id, client_secret)
        if sums[anchor["id"]] <= 0:
            raise RuntimeError("기준 트렌드의 검색량이 0이라 비교할 수 없음")
        scale = anchor_value / sums[anchor["id"]]
        for t in chunk:
            values[t["id"]] = sums[t["id"]] * scale
    return [values.get(t["id"], 0.0) for t in trends]


def _compact(text: str) -> str:
    compact = re.sub(r"\s+", "", html.unescape(TAG_PATTERN.sub("", text or ""))).lower()
    for variant, standard in SPELLING_VARIANTS.items():
        compact = compact.replace(variant, standard)
    return compact


def _matches(keyword: str, text: str) -> bool:
    """키워드 단어가 순서대로 가까이(8자 이내) 있어야 관련 글로 본다. 검색 결과에 무관한 글이 많아 거른다."""
    pattern = ".{0,8}".join(re.escape(_compact(word)) for word in keyword.split())
    return re.search(pattern, _compact(text)) is not None


def _keyword_weekly(dates, end: date, weeks: int, read_until: date, full_scale: int, floor=None) -> list:
    """
    한 키워드의 날짜 목록을 주별 개수(오래된 주 → 최근 주)로 묶는다.
    호출 한도로 일부만 읽은 주는 읽은 날들의 하루 평균으로 추정하고,
    MIN_READ_DAYS일도 못 읽었으면 None이다. 단 이미 만점 기준을 넘긴 주는 값을 유지하고,
    최근 주는 floor(하한 추정)가 있으면 그 값을 쓴다.
    """
    seen, complete = [0] * weeks, [0] * weeks
    for day in dates:
        week = weeks - 1 - (end - day).days // 7
        if 0 <= week < weeks:
            seen[week] += 1
            complete[week] += day >= read_until
    values = []
    for week in range(weeks):
        last_day = end - timedelta(days=(weeks - 1 - week) * 7)
        first_day = last_day - timedelta(days=6)
        days_read = (last_day - read_until).days + 1
        if first_day >= read_until:
            values.append(seen[week])
        elif days_read >= MIN_READ_DAYS:
            values.append(round(complete[week] * 7 / days_read))
        elif seen[week] >= full_scale:
            values.append(seen[week])
        elif week == weeks - 1 and floor is not None:
            values.append(max(seen[week], floor))
        else:
            values.append(None)
    return values


def _weekly_counts(per_keyword: list, end: date, weeks: int, full_scale: int) -> list:
    """per_keyword: [(날짜 목록, read_until[, floor])]. 키워드별 값을 더하고, 하나라도 모르면 그 주는 None이다."""
    totals = [0] * weeks
    for dates, read_until, *floor in per_keyword:
        for week, value in enumerate(_keyword_weekly(dates, end, weeks, read_until, full_scale, *floor)):
            totals[week] = None if value is None or totals[week] is None else totals[week] + value
    return totals


def _blog_posts(keyword: str, oldest: date, headers: dict) -> tuple:
    """
    keyword가 제목·요약에 실제로 들어간 글을 최신순으로 oldest까지 모은다.
    반환: ({링크: 작성일}, 글을 빠짐없이 읽은 가장 오래된 날짜, 주간 글 수 하한).
    끝까지 읽었으면 날짜는 oldest, 하한은 None.
    API는 1,000번째 글까지만 주므로, 그 전에 끊기면 마지막 날은 일부만 읽은 것으로 보고 뺀다.
    이때 글 수가 너무 많아 며칠도 못 읽은 키워드는 주간 값을 낼 수 없으므로 하한을 계산한다:
    인정한 글 수를 읽은 글이 걸친 날수(오늘·마지막 날 포함, 일부만 읽은 날도 하루로 셈)로 나눠 7일을 곱한다.
    """
    posts, reached = {}, None
    for start in range(1, BLOG_MAX_START + 1, BLOG_PAGE_SIZE):
        r = requests.get(
            BLOG_URL,
            params={"query": keyword, "display": BLOG_PAGE_SIZE, "start": start, "sort": "date"},
            headers=headers,
            timeout=10,
        )
        r.raise_for_status()
        items = r.json().get("items", [])
        for item in items:
            try:
                posted = datetime.strptime(item.get("postdate", ""), "%Y%m%d").date()
            except ValueError:
                continue
            reached = posted
            if posted >= oldest and _matches(keyword, f"{item.get('title')} {item.get('description')}"):
                posts[item["link"]] = posted
        if len(items) < BLOG_PAGE_SIZE or (reached and reached < oldest):
            return posts, oldest, None
    if not reached:
        return posts, date.max, None
    days_spanned = (date.today() - reached).days + 1
    floor = round(len(posts) * 7 / days_spanned)
    return posts, reached + timedelta(days=1), floor


def get_blog_weekly(trends: list, client_id: str, client_secret: str) -> list:
    """
    트렌드별 주간 블로그 글 수(오래된 주 → 최근 주). 수집에 실패하면 None.
    함께 키워드별 수집 기록(읽은 범위·인정한 글 수·오류)을 돌려준다.
    """
    results, diag = [None] * len(trends), [[] for _ in trends]
    if not client_id or not client_secret:
        return results, diag
    headers = {"X-NCP-APIGW-API-KEY-ID": client_id, "X-NCP-APIGW-API-KEY": client_secret}
    # 오늘은 아직 집계 중이라 어제까지만 본다 (DataLab 주 구분과 동일)
    end = date.today() - timedelta(days=1)
    oldest = end - timedelta(days=NAVER_WEEKS * 7 - 1)
    for i, trend in enumerate(trends):
        keywords = trend.get("naver_kw", [])[:5]
        if not keywords:
            continue
        # 실패한 키워드는 모든 주에서 빠지므로 주간 비교는 그대로 유지된다
        per_keyword, seen_links = [], set()
        for keyword in keywords:
            try:
                found, reached, floor = _blog_posts(keyword, oldest, headers)
            except (requests.RequestException, ValueError) as e:
                # 키를 남기지 않도록 URL 없이 기록한다
                status = getattr(getattr(e, "response", None), "status_code", type(e).__name__)
                logger.warning(f"[Naver 블로그] {trend['id']} / {keyword}: {status}")
                diag[i].append({"kw": keyword, "error": str(status)})
                continue
            per_keyword.append(([d for link, d in found.items() if link not in seen_links], reached, floor))
            seen_links.update(found)
            diag[i].append({"kw": keyword, "read_until": reached.isoformat(), "matched": len(found), "floor": floor})
        if per_keyword:
            results[i] = _weekly_counts(per_keyword, end, NAVER_WEEKS, BLOG_FULL_SCALE)
    return results, diag


def _youtube_dates(keyword: str, oldest: date, end: date, api_key: str) -> tuple:
    """
    기간 안의 영상 중 제목·설명에 키워드가 들어간 것을 모은다. 반환: ({영상 id: 게시일}, oldest).
    최신순 정렬은 결과가 일찍 끊겨 기본(관련도) 정렬을 쓴다. 호출마다 100유닛이라 페이지 수를 제한하며,
    그 안에서 센 개수를 그대로 쓴다.
    """
    params = {
        "part": "snippet",
        "q": keyword,
        "type": "video",
        "regionCode": "KR",
        "relevanceLanguage": "ko",
        "maxResults": YOUTUBE_PAGE_SIZE,
        "publishedAfter": f"{oldest.isoformat()}T00:00:00Z",
        "publishedBefore": f"{(end + timedelta(days=1)).isoformat()}T00:00:00Z",
        "key": api_key,
    }
    videos = {}
    for _ in range(YOUTUBE_MAX_PAGES):
        r = requests.get(YOUTUBE_URL, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        for item in data.get("items", []):
            snippet = item["snippet"]
            if _matches(keyword, f"{snippet.get('title')} {snippet.get('description')}"):
                videos[item["id"]["videoId"]] = date.fromisoformat(snippet["publishedAt"][:10])
        if not data.get("nextPageToken"):
            break
        params["pageToken"] = data["nextPageToken"]
    return videos, oldest


def get_youtube_weekly(trends: list, api_key: str) -> list:
    """
    트렌드별 주간 영상 수. 길이는 NAVER_WEEKS로 맞추고 보지 않은 과거 주는 None이다.
    수집에 실패하면 None. totalResults는 추정치라 영상을 직접 센다.
    """
    results = [None] * len(trends)
    if not api_key:
        return results
    end = date.today() - timedelta(days=1)
    oldest = end - timedelta(days=YOUTUBE_WEEKS * 7 - 1)
    for i, trend in enumerate(trends):
        keywords = trend.get("naver_kw", [])[:YOUTUBE_MAX_KEYWORDS]
        if not keywords:
            continue
        try:
            per_keyword, seen_ids = [], set()
            for keyword in keywords:
                videos, reached = _youtube_dates(keyword, oldest, end, api_key)
                per_keyword.append(([d for vid, d in videos.items() if vid not in seen_ids], reached))
                seen_ids.update(videos)
        except (requests.RequestException, ValueError, KeyError) as e:
            # 예외 문구에 키가 든 URL이 포함되므로 상태 코드만 남긴다
            status = getattr(getattr(e, "response", None), "status_code", type(e).__name__)
            logger.warning(f"[YouTube] {trend['id']}: {status}")
            continue
        counts = _weekly_counts(per_keyword, end, YOUTUBE_WEEKS, YOUTUBE_FULL_SCALE)
        results[i] = [None] * (NAVER_WEEKS - YOUTUBE_WEEKS) + counts
    return results


def specific_keywords(keywords: list) -> list:
    """넓은 검색어를 뺀 키워드 목록."""
    return [kw for kw in keywords if isinstance(kw, str) and re.sub(r"\s+", "", kw) not in BROAD_KEYWORDS]


def instagram_tags(trend: dict) -> list:
    """시도할 해시태그 후보. ig_tag, 그다음 넓지 않은 네이버 키워드 순. 띄어쓰기를 빼고 표기를 맞춘다."""
    tags = []
    for tag in [trend.get("ig_tag")] + specific_keywords(trend.get("naver_kw", [])):
        if not isinstance(tag, str):
            continue
        tag = re.sub(r"[\s#]+", "", tag)
        for variant, standard in SPELLING_VARIANTS.items():
            tag = tag.replace(variant, standard)  # 인스타에서는 플리스자켓이 플리스재킷보다 훨씬 흔하다
        if tag and tag not in tags:
            tags.append(tag)
    return tags[:INSTAGRAM_MAX_TAGS]


def _graph_get(url: str, params: dict) -> tuple:
    """Graph API GET. 반환: (응답 JSON, 앱 사용률 %). 사용률은 호출 수·처리 시간·CPU 시간 중 가장 큰 값."""
    r = requests.get(url, params=params, timeout=20)
    r.raise_for_status()
    usage = json.loads(r.headers.get("X-App-Usage") or "{}")
    return r.json(), max([usage.get(k, 0) for k in ("call_count", "total_time", "total_cputime")])


def _hashtag_posts(tag: str, token: str, user_id: str, since: datetime, usage: int) -> tuple:
    """해시태그의 최근 24시간 게시물 수. 반환: (게시물 수 또는 None, 기록, 앱 사용률)."""
    found, usage = _graph_get(f"{GRAPH_URL}/ig_hashtag_search",
                              {"user_id": user_id, "q": tag, "access_token": token})
    if not found.get("data"):
        return None, {"tag": tag, "error": "해시태그 없음"}, usage
    url = f"{GRAPH_URL}/{found['data'][0]['id']}/recent_media"
    params = {"user_id": user_id, "fields": "id,timestamp", "limit": 50, "access_token": token}
    posts, oldest, pages, complete = set(), None, 0, False
    while pages < INSTAGRAM_MAX_PAGES and usage < INSTAGRAM_USAGE_LIMIT:
        data, usage = _graph_get(url, params)
        pages += 1
        for item in data.get("data", []):
            posted = datetime.strptime(item["timestamp"], "%Y-%m-%dT%H:%M:%S%z").replace(tzinfo=None)
            if posted >= since:
                posts.add(item["id"])
                oldest = posted if oldest is None or posted < oldest else oldest
        url = data.get("paging", {}).get("next")
        params = {}  # next 주소에 조건과 토큰이 들어 있다
        if not url:
            complete = True
            break
    count = len(posts)
    if not complete and posts:
        # 최신 글부터 오므로, 읽은 구간(지금~가장 오래된 글)의 게시 속도로 24시간 값을 추정한다
        hours = max((datetime.utcnow() - oldest).total_seconds() / 3600, INSTAGRAM_MIN_HOURS)
        count = round(len(posts) * 24 / hours)
    diag = {"tag": tag, "posts": count, "read": len(posts), "pages": pages,
            "complete": complete, "usage": usage}
    return count, diag, usage


def get_instagram_counts(trends: list, token: str, user_id: str) -> tuple:
    """
    트렌드별 해시태그의 최근 24시간 공개 게시물 수(광고·스토리 제외). 실패하면 None.
    공식 API는 해시태그 전체 게시물 수를 주지 않고 최근 24시간 게시물만 주므로, 실행 시점의 하루치 표본이다.
    다 읽지 못한 해시태그는 추정값이다(기록의 complete=False).
    반환: (개수 목록, 트렌드별 수집 기록)
    """
    results, diag = [None] * len(trends), [None] * len(trends)
    if not token or not user_id:
        return results, diag
    since = datetime.utcnow() - timedelta(hours=24)
    usage = 0
    for i, trend in enumerate(trends):
        tried = []
        for tag in instagram_tags(trend):
            if usage >= INSTAGRAM_USAGE_LIMIT:
                tried.append({"tag": tag, "error": f"호출 한도 {usage}%"})
                break
            try:
                count, info, usage = _hashtag_posts(tag, token, user_id, since, usage)
            except (requests.RequestException, ValueError, KeyError) as e:
                # 예외 문구에 토큰이 든 URL이 포함되므로 상태 코드만 남긴다
                status = getattr(getattr(e, "response", None), "status_code", type(e).__name__)
                logger.warning(f"[Instagram] {trend['id']} / {tag}: {status}")
                tried.append({"tag": tag, "error": str(status)})
                if status == 403:
                    usage = 100  # 앱 한도에 걸리면 남은 트렌드도 실패하므로 더 부르지 않는다
                break
            tried.append(info)
            if count is not None:
                # 0개면 잘 안 쓰는 표기일 수 있어 다음 후보도 재고 큰 값을 쓴다
                results[i] = max(count, results[i] or 0)
                if count > 0:
                    break
        diag[i] = tried or None
        logger.info(f"[Instagram] {trend['id']}: {tried}")
    return results, diag


def _log_score(count: int, full_scale: int, zero_scale: int = 0) -> float:
    """개수를 고정 기준의 0-100으로 바꾼다. 차이가 커서 로그를 쓴다. zero_scale 이하는 0점."""
    low, high = math.log10(1 + zero_scale), math.log10(1 + full_scale)
    return min(100.0, max(0.0, 100 * (math.log10(1 + count) - low) / (high - low)))


def blog_score(count: int) -> float:
    return _log_score(count, BLOG_FULL_SCALE, BLOG_ZERO_SCALE)


def youtube_score(count: int) -> float:
    return _log_score(count, YOUTUBE_FULL_SCALE)


def instagram_score(count: int) -> float:
    return _log_score(count, INSTAGRAM_FULL_SCALE)


# ── 점수 계산 ────────────────────────────────────────────────────────

def compute_score(signals: dict):
    """수집된 신호만 가중 평균(가중치 재분배). 신호가 하나도 없으면 None."""
    groups = {k: v for k, v in signals.items() if k in WEIGHTS and v >= 0}
    search = {k: signals[k] for k in SEARCH_SPLIT if signals.get(k, -1.0) >= 0}
    if search:
        groups["search"] = sum(v * SEARCH_SPLIT[k] for k, v in search.items()) / sum(SEARCH_SPLIT[k] for k in search)
    if not groups:
        return None
    total = sum(WEIGHTS[k] for k in groups)
    return round(sum(v * WEIGHTS[k] for k, v in groups.items()) / total)


def compute_status(score: float, delta: float):
    if score >= 70 and -8 <= delta <= 8:
        return "hot", "● Hot · at peak"
    elif delta >= 20:
        return "rise", "▲ Rising fast"
    elif delta >= 8:
        return "rise", "▲ Rising"
    elif delta <= -8:
        return "cool", "▼ Cooling"
    else:
        return "steady", "→ Steady"


# ── 메인 업데이트 함수 ────────────────────────────────────────────────────────

def run_buzz_update(prev_data: dict, trends_config: list):
    """
    신호 수집 → 점수 계산 → (점수 있는 트렌드 리스트, 신호 없는 트렌드 id 리스트) 반환.
    prev_data: {trend_id: {score, history}} (Firestore 직전 데이터)
    trends_config: Firestore catch_config/trends 에서 로드한 트렌드 목록
    """
    naver_id      = os.environ.get("NAVER_CLIENT_ID", "")
    naver_secret  = os.environ.get("NAVER_CLIENT_SECRET", "")

    google_raw = []

    for trend in trends_config:
        logger.info(f"Collecting: {trend['id']}")

        google_raw.append(get_google_signal(trend))
        time.sleep(2)

    naver_weekly = get_naver_weekly(trends_config, naver_id, naver_secret)
    blog_weekly, blog_diag = get_blog_weekly(trends_config, naver_id, naver_secret)
    youtube_weekly = get_youtube_weekly(trends_config, os.environ.get("YOUTUBE_API_KEY", ""))
    instagram_counts, instagram_diag = get_instagram_counts(
        trends_config, os.environ.get("INSTAGRAM_TOKEN", ""), os.environ.get("INSTAGRAM_USER_ID", ""))

    results, insufficient = [], []
    for i, trend in enumerate(trends_config):
        weeks = naver_weekly[i]
        blog_counts = blog_weekly[i]
        blog_posts = blog_counts[-1] if blog_counts else None
        youtube_counts = youtube_weekly[i]
        youtube_videos = youtube_counts[-1] if youtube_counts else None
        search ={"google": google_raw[i], "naver": weeks[-1] if weeks else -1.0}
        # 이번 주 검색 신호가 없는 트렌드는 글 수만으로 피드에 올리지 않는다
        if compute_score(search) is None:
            insufficient.append(trend["id"])
            continue
        signals = {
            **search,
            "blog": blog_score(blog_posts) if blog_posts is not None else -1.0,
            "youtube": youtube_score(youtube_videos) if youtube_videos is not None else -1.0,
            "instagram": instagram_score(instagram_counts[i]) if instagram_counts[i] is not None else -1.0,
        }
        score = compute_score(signals)

        if weeks:
            # 네이버 값은 이전 문서와 비교할 수 없어 같은 응답의 주간 값으로 추이를 만든다.
            # 과거 값을 알 수 없는 신호는 이번 값으로 고정한다.
            blog_history = blog_counts or [None] * len(weeks)
            youtube_history = youtube_counts or [None] * len(weeks)
            # 인스타는 실행 시점의 하루치라 과거 주 값이 없다. 직전 문서 값이 있으면 지난주에 쓴다
            prev_instagram = prev_data.get(trend["id"], {}).get("instagram_posts")
            instagram_history = [None] * len(weeks)
            if prev_instagram is not None and instagram_counts[i] is not None and len(weeks) >= 2:
                instagram_history[-2] = prev_instagram
            history = [
                compute_score({
                    **signals,
                    "naver": week,
                    "blog": blog_score(posts) if posts is not None else signals["blog"],
                    "youtube": youtube_score(videos) if videos is not None else signals["youtube"],
                    "instagram": instagram_score(ig) if ig is not None else signals["instagram"],
                })
                for week, posts, videos, ig in zip(weeks, blog_history, youtube_history, instagram_history)
            ]
            delta = history[-1] - history[-2]
        else:
            prev_score = prev_data.get(trend["id"], {}).get("score", score)
            delta = round(score - prev_score)
            prev_history = prev_data.get(trend["id"], {}).get("history", [])
            history = (prev_history[-6:] if prev_history else []) + [score]

        status, status_label = compute_status(score, delta)

        results.append({
            "id":           trend["id"],
            "name":         trend.get("name", trend["id"]),
            "description":  trend.get("description", ""),
            "see_it_kw":    trend.get("see_it_kw", trend.get("name", "") + " korean fashion"),
            # 구글 이미지 검색은 한글로 해야 한국 사진이 주로 나옴
            "see_it_ko":    f"{trend['naver_kw'][0]} 코디" if trend.get("naver_kw") else None,
            "score":        score,
            "delta":        delta,
            "status":       status,
            "status_label": status_label,
            "history":      history,
            "signals": {k: round(v, 1) for k, v in signals.items()},
            "blog_posts":   blog_posts,
            "blog_diag":    blog_diag[i],
            "youtube_videos": youtube_videos,
            "instagram_posts": instagram_counts[i],
            "instagram_diag": instagram_diag[i],
        })

    results.sort(key=lambda x: x["score"], reverse=True)
    for i, r in enumerate(results):
        r["rank"] = i + 1
        r["hero"] = (i == 0)

    return results, insufficient
