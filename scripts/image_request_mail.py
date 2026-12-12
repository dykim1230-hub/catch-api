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
SUBJECT = "[CATCH] 이미지 생성 요청"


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


def build_body(missing):
    # GPT가 정한 형식: 아이템마다 trend_id / name / description 세 줄
    blocks = [
        f"trend_id: {t['id']}\nname: {t['name']}\ndescription: {t.get('description', '')}"
        for t in missing
    ]
    return "\n\n".join(blocks) + "\n"


def main():
    if os.environ.get("DRY_RUN") != "1":
        empty = [k for k in ("MAIL_USER", "MAIL_APP_PASSWORD", "MAIL_TO") if not os.environ.get(k)]
        if empty:
            sys.exit("secret이 비어 있음: " + ", ".join(empty))
    with get(API) as r:
        feed = json.load(r)
    missing = [t for t in feed["trends"] if not has_image(t["id"])]
    if not missing:
        print("모든 아이템에 이미지가 있음. 메일 안 보냄.")
        return

    names = ", ".join(t["name"] for t in missing)
    print("이미지 없음:", names)

    msg = EmailMessage()
    msg["Subject"] = SUBJECT
    msg["From"] = os.environ["MAIL_USER"]
    msg["To"] = os.environ["MAIL_TO"]
    msg.set_content(build_body(missing))

    if os.environ.get("DRY_RUN") == "1":
        print(msg)
        return
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as s:
        s.login(os.environ["MAIL_USER"], os.environ["MAIL_APP_PASSWORD"])
        s.send_message(msg)
    print("메일 보냄")


if __name__ == "__main__":
    sys.exit(main())
