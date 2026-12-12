"""피드에 이미지 없는 아이템이 있으면 GPT용 이미지 요청 메일을 보낸다.

환경변수: MAIL_USER(보내는 Gmail), MAIL_APP_PASSWORD(Gmail 앱 비밀번호), MAIL_TO(받는 주소)
표준 라이브러리만 쓴다.
"""
import json
import os
import smtplib
import sys
import urllib.error
import urllib.request
from email.message import EmailMessage

API = "https://catch-api-xin9.onrender.com/buzz/latest"
SITE_IMG = "https://catch.ahdoyoon.site/img/{id}.jpg"
SUBJECT_TAG = "[CATCH 이미지 요청]"

STYLE = (
    "Photorealistic street-style fashion photo. A stylish young Korean woman "
    "walking on a Seoul street in winter, natural daylight, softly blurred "
    "storefronts and trees in the background, editorial magazine look, "
    "warm neutral tones. The outfit clearly shows the trend item as the focus. "
    "No text, no logos, no brand marks, no watermark. "
    "Landscape 4:3 composition (1200x900)."
)


def get(url, timeout=120):
    req = urllib.request.Request(url, headers={"User-Agent": "catch-image-check"})
    return urllib.request.urlopen(req, timeout=timeout)


def has_image(trend_id):
    try:
        with get(SITE_IMG.format(id=trend_id), timeout=30) as r:
            return r.status == 200
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False
        raise


def build_body(missing, date):
    lines = [
        "GPT에게: 아래 각 항목마다 이미지 1장씩 만들어 주세요.",
        "각 이미지는 '파일명'에 적힌 이름 그대로 JPG로 저장할 수 있게 해 주세요.",
        "",
        f"피드 기준일: {date}  /  요청 개수: {len(missing)}",
        "",
    ]
    for i, t in enumerate(missing, 1):
        prompt = (
            f"{STYLE} Trend item: {t['name']}. {t.get('description', '')} "
            f"Styling reference: {t.get('see_it_kw', '')}."
        )
        lines += [
            f"=== {i}. {t['name']} ===",
            f"파일명: {t['id']}.jpg",
            "프롬프트:",
            prompt,
            "",
        ]
    lines += [
        "---",
        "완성된 파일은 /home/dykim/work/catch-web/img/ 에 위 파일명으로 저장하면",
        "Claude가 확인해 배포합니다.",
    ]
    return "\n".join(lines)


def main():
    with get(API) as r:
        feed = json.load(r)
    missing = [t for t in feed["trends"] if not has_image(t["id"])]
    if not missing:
        print("모든 아이템에 이미지가 있음. 메일 안 보냄.")
        return

    names = ", ".join(t["name"] for t in missing)
    print("이미지 없음:", names)

    msg = EmailMessage()
    msg["Subject"] = f"{SUBJECT_TAG} {feed.get('date', '')} {names}"
    msg["From"] = os.environ["MAIL_USER"]
    msg["To"] = os.environ["MAIL_TO"]
    msg.set_content(build_body(missing, feed.get("date", "")))

    if os.environ.get("DRY_RUN") == "1":
        print(msg)
        return
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["MAIL_USER"], os.environ["MAIL_APP_PASSWORD"])
        s.send_message(msg)
    print("메일 보냄")


if __name__ == "__main__":
    sys.exit(main())
