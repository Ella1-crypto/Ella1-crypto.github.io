"""pick.haru 쇼핑 글 예약 목록(_automation/pickharu-queue.json)에서 시각이 된 글을 올리고, 링크는 첫 댓글로 단다.

GitHub Actions(.github/workflows/threads-pickharu.yml)가 실행한다. 표준 라이브러리만 쓴다.
- 큐 파일이 push되면 바로 실행되어(--wait) 예약 시각마다 기다렸다 올린다. 한 실행이 최대 MAX_SESSION 동안 여러 글을 처리한다.
- 30분마다 도는 예약 실행은 보조다(GitHub cron은 밀리거나 건너뛴다).
안전장치 (재테크 자동 게시와 같은 방식 + 쇼핑 글 규칙):
- 올리기 전에 '올리는 중'으로 커밋·푸시. 푸시가 안 되면 올리지 않는다(중복 게시 방지).
- 토큰 계정이 pick.haru__1이 아니면 올리지 않는다.
- 쇼핑 글은 쿠팡(기본), 카카오 선물하기(kind "카카오"), 네이버 쇼핑 커넥트(kind "네이버") 세 종류. 쿠팡 글에 also:["네이버"]를 두면 두 종류 링크·고지를 한 글에 함께 단다(2026-11-24). 종류마다 하루(KST) 상한, 첫 댓글 첫 줄 광고 표시, 댓글 고지 문구·링크 형식이 따로 있다(SHOPS). 2026-11-10부터 본문 끝 [광고] 검사 없음.
- 본문 500자, 본문 주소 금지.
- 본문은 올라갔는데 댓글만 실패하면 본문은 그대로 '올림'으로 두고 reply_error에 남긴다(본문 재게시 금지).
- 토큰은 환경변수(GitHub Secrets)로만 받고 어디에도 기록하지 않는다.
"""
from __future__ import annotations

import json
from threads_review_gate import approval_problem
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from jaetech_publish import (
    BASE, BLOCK_RE, CONTAINER_WAIT_SECONDS, DONE, FAILED, IN_PROGRESS, KST, LATE_LIMIT, READY, TEXT_LIMIT,
    Http, ThreadsError, git_commit_push, git_pull, http_json, load_queue, pick_due, restart_if_code_changed, save_queue,
    session_end,
    with_status,
)

QUEUE_PATH = Path(__file__).resolve().parent / "pickharu-queue.json"
EXPECTED_USERNAME = "pick.haru__1"
SECRET_NAME = "PICKHARU_THREADS_ACCESS_TOKEN"
DAILY_CAP = 2  # 쿠팡 글 (2026-10-30 사용자 운영안: 하루 1~2개, 전엔 5개)
GENERAL_CAP = 2  # 일반(비광고) 글 (2026-10-30 사용자 운영안: 하루 1~2개)
MAX_SESSION = timedelta(minutes=320)  # push 실행 하나가 기다리며 처리하는 최대 시간(워크플로 timeout 350분보다 짧게)
# 이어달리기(2026-11-02, 인스타 발행기와 같은 방식): --wait 실행이 끝나면 다음 '예약' 글 시각에 맞춰 새 --wait 실행을 부른다.
# 30분 cron이 실제로는 3~5시간에 한 번만 돌아서(11/1·11/2 실측) push 뒤 320분이 지난 글은 cron 운에 맡겨졌다.
RELAY_LEAD = timedelta(minutes=300)  # 새 실행이 글 시각 이만큼 전에 시작하게(MAX_SESSION 320분 안)
POLL_EVERY = timedelta(minutes=5)  # --wait 실행이 자는 동안 예약 목록을 다시 보는 간격(11/12 추가)
RELAY_MIN = timedelta(minutes=10)  # 막힌 글 때문에 실행이 쉼 없이 이어지지 않게 최소 간격
RELAY_MAX = timedelta(minutes=330)  # 이어달리기 job timeout(345분)보다 짧게
DISCLOSURE = "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
LINK_RE = re.compile(r"https://(link\.coupang\.com|(www\.)?coupang\.com)/\S+")
ANY_URL_RE = re.compile(r"https?://\S+")
# 2026-10-30 사용자 지정: 독자를 '너/넌/너네'로 부르지 않고 '스치니들'로 부른다('너무' 같은 낱말은 제외)
NEO_RE = re.compile(r"(?<![가-힣])(너(는|도|네|희|한테|랑|가)?|넌|니가)(?![가-힣])")
BARE_DOMAIN_RE = re.compile(r"\b[\w-]+\.(com|net|kr|ng|co|me|ly|io)/", re.IGNORECASE)  # Threads가 자동 링크로 바꾸는 주소
# 응답이 끊기거나 이상해도 기록이 남게 넓게 잡는다(http_json은 HTTP·연결 오류만 ThreadsError로 바꾼다)
PUBLISH_ERRORS = (ThreadsError, KeyError, OSError, ValueError)
# 영상은 사이트 저장소 assets/pickharu/ 아래 mp4로 두고 GitHub Pages 주소로 Threads에 넘긴다(Threads가 직접 내려받음).
SITE_ROOT = QUEUE_PATH.parent.parent
SITE_URL = "https://ella1-crypto.github.io/"
VIDEO_RE = re.compile(r"assets/pickharu/[\w.-]+\.mp4")
VIDEO_MAX_BYTES = 100 * 1024 * 1024
VIDEO_POLL_SECONDS = 15
VIDEO_POLL_TRIES = 40  # 최대 10분 처리 대기
# 사진도 같은 assets/pickharu/ 아래 두고 Pages 주소로 넘긴다. 1장은 IMAGE, 2장 이상은 CAROUSEL(Threads 한도 20장).
IMAGE_RE = re.compile(r"assets/pickharu/[\w.-]+\.(jpg|jpeg|png)")
IMAGE_MAX_BYTES = 8 * 1024 * 1024
IMAGES_MAX = 20
# GIF는 GIPHY id로 붙인다(Threads 공식 문서: gif_attachment, 글자만 있는 글에서만, 제공처는 GIPHY만).
GIF_ID_RE = re.compile(r"[A-Za-z0-9]{10,40}")
AD_TAG = "[광고] 쿠팡파트너스"  # 첫 댓글 첫 줄 (2026-11-10 사용자: 본문 끝에서 첫 댓글로만 옮김)
GENERAL = "일반"  # 계정 신뢰용 일반 글(링크 없음). 광고 글 상한과 따로 GENERAL_CAP으로 센다.
# 이미 올라간 글에 블로그 주소를 덧붙이는 댓글(2026-10-31 사용자 "연결도 자동으로 해줘"). 광고 댓글은 링크 1개 규칙이라 따로 단다.
FOLLOWUP = "덧글"
BLOG_LINK_RE = re.compile(r"https://blog\.naver\.com/goghibli/\d+")
COUPANG, KAKAO, NAVER = "쿠팡", "카카오", "네이버"
KAKAO_DISCLOSURE = "이 포스팅은 선물하기 큐레이터 활동의 일환으로, 주문 발생 시 일정액의 수수료를 제공 받습니다."
KAKAO_LINK_RE = re.compile(r"https://(gift-link\.kakao\.com/c/[A-Za-z0-9_-]+|kko\.to/[A-Za-z0-9]+)")
# 2026-11-24 사용자 "네이버 고지 문구를 쇼핑 커넥트 원문으로 바꾸기 / 고쳐" (11/19 원문 지정).
NAVER_DISCLOSURE = "이 포스팅은 네이버 쇼핑 커넥트 활동의 일환으로, 판매 발생 시 수수료를 제공받습니다."
NAVER_LINK_RE = re.compile(r"https://naver\.me/[A-Za-z0-9]+")  # 브랜드 커넥트 링크는 naver.me 단축 주소(2026-10-27 사용자 예시)
# 올리브영 쇼핑 큐레이터(2026-11-02 승인). 가이드는 공식 문구를 제목·서두에 두라고 하지만, 2026-11-03 사용자가 위반 소지를 듣고도 다른 종류처럼(마지막 줄 [광고]+댓글 고지)으로 정함.
OLIVEYOUNG = "올영"
OY_DISCLOSURE = "이 포스팅은 올리브영 쇼핑 큐레이터 활동의 일환으로, 구매 시 일정 금액의 수수료를 제공받습니다."
OY_LINK_RE = re.compile(r"https://oy\.run/[A-Za-z0-9]+")  # 앱 '링크 생성' 단축 주소(2026-11-02 사용자 예시)
# 블프(11/1~11/7) 동안만 올영 하루 6개(2026-11-02 사용자 "블프 전에 다 올려야 돼", 11/3에 6개 지정). 끝나면 SHOPS의 2개로 돌아간다.
OY_BF_END = date(2026, 11, 7)
OY_BF_CAP = 6
# 링크프라이스 제휴마케팅(2026-11-29). G마켓·옥션 등 승인 머천트 딥링크를 여기로 묶는다.
# 링크프라이스는 공식 지정 고지 문구를 내놓지 않아, 다른 네 종류와 같은 틀로 썼다
# (공정위 「추천·보증 등에 관한 표시·광고 심사지침」: 경제적 이해관계와 대가를 명확히).
# 표시 위치도 다른 종류와 같게 — 첫 댓글 첫 줄 [광고], 그 아래 고지, 그 아래 링크.
LINKPRICE = "링크프라이스"
LP_DISCLOSURE = "이 포스팅은 링크프라이스 제휴마케팅 활동의 일환으로, 구매 발생 시 일정액의 수수료를 제공받습니다."
# 단축 주소 app.ac/<id> 와 click.linkprice.com 추적 주소 둘 다 받는다(2026-11-28 실제 링크로 확인).
LP_LINK_RE = re.compile(r"https?://(app\.ac/[A-Za-z0-9]+|click\.linkprice\.com/\S+)")
# 할인·신상·행사 소식 글(2026-11-03 사용자, pickharu/INFO_POST.md). 광고가 아니라 광고 표시·고지 없이, 첫 댓글에 공식 출처 링크만 단다.
INFO = "정보"
INFO_CAP = 4
INFO_MAX_LINKS = 3
# 소식 글은 광고가 아니므로 제휴 링크를 달면 숨은 광고가 된다(2026-11-03, FIND_TO_THREADS.md). 쿠팡 일반 상품 주소는 되고 파트너스 표시(lptag)는 막는다.
AFFILIATE_RE = re.compile(r"https?://(link\.coupang\.com|coupa\.ng|gift-link\.kakao\.com|naver\.me|oy\.run|appu\.kr"
                          r"|([\w-]+\.)*linkprice\.com|s\.click\.aliexpress\.com)/|[?&]lptag=", re.IGNORECASE)
COPY_MIN = 8  # 첫 댓글에 이 글자 수 이상인 본문 줄이 그대로 있으면 본문 복사로 본다(2026-10-31 첫 댓글 사고)
# 종류별 규칙: 광고 표시(첫 댓글 첫 줄), 댓글 고지 문구, 댓글 링크, 하루 상한 (카카오 문구·링크 형식은 2026-10-27 사용자가 준 그대로)
SHOPS = {
    COUPANG: {"tag": AD_TAG, "disclosure": DISCLOSURE, "link": LINK_RE, "cap": DAILY_CAP},
    KAKAO: {"tag": "[광고] 카카오 선물하기", "disclosure": KAKAO_DISCLOSURE, "link": KAKAO_LINK_RE, "cap": 3,
            "max_links": 5},  # 2026-10-30 사용자 지정: 하루 3개까지. 2026-12-01 사용자: 상품별 kko.to 링크(최대 4개)+기획전 링크(1개)=5개까지
    NAVER: {"tag": "[광고] 네이버 쇼핑 커넥트", "disclosure": NAVER_DISCLOSURE, "link": NAVER_LINK_RE, "cap": 3,
            "max_links": 3},  # 2026-10-30 사용자 지정: 하루 3개까지. 11-01: 같은 상품 옵션(1개·2개·세트) 링크는 한 글에 3개까지
    # 2026-11-02 사용자: 하루 1개 → 같은 날 "블프 안에 끝내"로 2개. 11-03 사용자: 본문 첫머리 문구 빼고 다른 종류처럼 마지막 줄 [광고]+댓글 고지
    OLIVEYOUNG: {"tag": "[광고] 올리브영 쇼핑 큐레이터", "disclosure": OY_DISCLOSURE, "link": OY_LINK_RE, "cap": 2,
                 "max_links": 8},  # 2026-12-30: 희야 12/2 규칙(누끼 한 장 + 첫 댓글에 상품별 링크)대로 한 글에 8개까지. 타래 대신 첫 댓글.
    # 2026-11-29: 하루 2개로 시작(쿠팡과 같게). 실제 운영을 보고 희야가 조정한다.
    LINKPRICE: {"tag": "[광고] 링크프라이스 제휴마케팅", "disclosure": LP_DISCLOSURE, "link": LP_LINK_RE, "cap": 2},
}


def video_problem(item: dict, root: Path = SITE_ROOT) -> str:
    video = item.get("video")
    if not video:
        return ""
    # 2026-11-23 사용자 "스레드에는 카드뉴스만 올려줘 / 릴스 올리지 말고 mp4 형식은 ㄴㄴ"
    return "스레드엔 영상(mp4)을 올리지 않음 — 카드뉴스(images)로 넣으세요"
    if not VIDEO_RE.fullmatch(video):
        return "영상 경로는 assets/pickharu/이름.mp4 여야 함"
    path = root / video
    if not path.is_file():
        return f"영상 파일이 저장소에 없음: {video}"
    if path.stat().st_size > VIDEO_MAX_BYTES:
        return "영상이 100MB 초과"
    return ""


def images_problem(item: dict, root: Path = SITE_ROOT) -> str:
    images = item.get("images") or []
    if not images:
        return ""
    if item.get("video"):
        return "영상과 사진은 함께 올릴 수 없음"
    if not isinstance(images, list) or len(images) > IMAGES_MAX:
        return f"사진은 목록으로 최대 {IMAGES_MAX}장"
    for image in images:
        if not isinstance(image, str) or not IMAGE_RE.fullmatch(image):
            return "사진 경로는 assets/pickharu/이름.jpg(.jpeg/.png) 여야 함"
        path = root / image
        if not path.is_file():
            return f"사진 파일이 저장소에 없음: {image}"
        if path.stat().st_size > IMAGE_MAX_BYTES:
            return f"사진이 8MB 초과: {image}"
    return ""


def gif_problem(item: dict) -> str:
    gif = item.get("gif")
    if not gif:
        return ""
    if item.get("video") or item.get("images"):
        return "GIF는 영상·사진 없는 글에만 붙일 수 있음"
    if not isinstance(gif, str) or not GIF_ID_RE.fullmatch(gif):
        return "GIF는 GIPHY id(영문·숫자)여야 함"
    return ""


def media_problem(item: dict) -> str:
    return video_problem(item) or images_problem(item) or gif_problem(item)


def is_general(item: dict) -> bool:
    return item.get("kind") == GENERAL


TOTAL_CAP = 4  # 2026-11-05 사용자 "발행 수를 조정": 종류(쿠팡·카카오·네이버·올영·일반·소식) 합쳐 하루 4개, 덧글 제외
TOTAL_CAP_DAY = {date(2026, 11, 17): 5}  # 2026-11-17 사용자 "하나 더 늘려": 그날만 5개(산리오×일리고 + 쿠팡 둘 다)
TOTAL_CAP_FROM = date(2026, 11, 8)  # 블프 올영 예약(~11/7)이 끝난 다음 날부터


def total_cap(now: datetime) -> int | None:
    """그날의 종류 합계 상한. 적용 전이면 None."""
    day = now.astimezone(KST).date()
    if day in TOTAL_CAP_DAY:
        return TOTAL_CAP_DAY[day]
    return TOTAL_CAP if day >= TOTAL_CAP_FROM else None


GIFT_CAP = 1  # 2026-11-05 사용자 "카카오·네이버는 주 3회·하루 1개" (11/8부터, 요일은 pickharu_enqueue.ALLOWED_WEEKDAYS)


def cap_of(kind: str, now: datetime) -> int:
    if kind == INFO:
        return INFO_CAP
    if kind in (KAKAO, NAVER) and now.astimezone(KST).date() >= TOTAL_CAP_FROM:
        return GIFT_CAP
    if kind == OLIVEYOUNG and now.astimezone(KST).date() <= OY_BF_END:
        return OY_BF_CAP
    return SHOPS[kind]["cap"]


def info_problem(item: dict) -> str:
    """소식 글: 첫 댓글엔 출처 링크 1~3개만, 본문 줄을 옮겨 적지 않는다."""
    reply = item.get("reply", "")
    if not 1 <= len(ANY_URL_RE.findall(reply)) <= INFO_MAX_LINKS:
        return f"소식 글 첫 댓글에 출처 링크가 1~{INFO_MAX_LINKS}개 있어야 함"
    if any(AFFILIATE_RE.search(u) for part in [reply, *(item.get("thread") or [])] for u in ANY_URL_RE.findall(part)):
        return "소식 글엔 제휴 링크(쿠팡파트너스·카카오·네이버·올영·애드릭스·링크프라이스)를 달지 않음"
    words = ANY_URL_RE.sub("", reply)
    if any(len(line.strip()) >= COPY_MIN and line.strip() in words for line in item["text"].splitlines()):
        return "첫 댓글이 본문을 옮겨 적음 — 첫 댓글엔 출처만"
    return thread_problem(item, ANY_URL_RE) or media_problem(item)


def expired(item: dict, now: datetime) -> bool:
    """expires_at(소식이 끝나는 때)이 지났는지. GitHub 실행이 밀려 쿠폰 시각이 지난 뒤 올라가지 않게 한다."""
    if not item.get("expires_at"):
        return False
    at = datetime.fromisoformat(item["expires_at"])
    return now >= (at if at.tzinfo else at.replace(tzinfo=KST))


def thread_problem(item: dict, link: re.Pattern) -> str:
    """타래(링크 댓글 아래로 이어 다는 답글들): 상품 여러 개를 한 글에 묶을 때 상품마다 답글 하나(2026-11-02 사용자)."""
    thread = item.get("thread", [])
    if not isinstance(thread, list) or not all(isinstance(t, str) and t.strip() for t in thread):
        return "타래(thread)는 비어 있지 않은 글 목록이어야 함"
    for n, text in enumerate(thread, 2):
        if len(text) > TEXT_LIMIT:
            return f"타래 {n}번째 답글이 500자 초과"
        if NEO_RE.search(text):
            return f"타래 {n}번째 답글에 '너' 호칭이 있음 — 독자는 '스치니들'로 부름"
        if not all(link.fullmatch(u) for u in ANY_URL_RE.findall(text)):
            return f"타래 {n}번째 답글의 링크가 이 종류 링크가 아님"
    return ""


def shop_of(item: dict) -> str:
    return item.get("kind") or COUPANG  # 종류가 없으면 쿠팡 글(기존 큐 호환)


# 2026-12-24 희야 「스레드 올릴때 줄바꾸기좀 잘해줘」(4910 글: 상품 3개·문장 2개가 한 줄에 붙어 있었음)
# 본문·댓글 줄마다: 문장은 한 줄에 하나, 가격 붙은 상품 나열은 줄마다 하나, 한 줄 50자 안.
# 예약(enqueue)에서만 막는다. 발행기는 이미 큐에 있는 옛 글을 막지 않는다.
LINE_MAX = 50
SENTENCE_RUN_RE = re.compile(r"(?<!\d)[.!?]\s+[가-힣A-Za-z0-9]")  # 문장 끝 뒤에 다음 문장이 이어짐 ("1. 이케아"는 제외)
PRICE_ITEM_RE = re.compile(r"\d[\d,]*\s*(?:원|엔|달러|\$)(?:\s*\([^)]*\))?\s*,")  # "185,920원(60%)," 꼴 나열 항목
PRICE_RE = re.compile(r"\d[\d,]*\s*(?:원|엔|달러)")


def layout_problem(item: dict) -> str:
    """줄바꿈 검사(2026-12-24). 주소 줄과 고지 문구 줄은 건너뛴다."""
    disclosures = [r["disclosure"] for r in SHOPS.values()]
    for field, label in (("text", "본문"), ("reply", "댓글")):
        for n, line in enumerate(str(item.get(field) or "").split("\n"), 1):
            s = line.strip()
            if not s or ANY_URL_RE.search(s) or any(d in s for d in disclosures):
                continue
            if SENTENCE_RUN_RE.search(s):
                return f"{label} {n}번째 줄에 문장이 2개 이상 — 문장마다 줄을 바꿔 주세요"
            if PRICE_ITEM_RE.search(s) and len(PRICE_RE.findall(s)) >= 2:
                return f"{label} {n}번째 줄에 가격 붙은 상품이 2개 이상 — 상품마다 한 줄씩"
            if len(s) > LINE_MAX:
                return f"{label} {n}번째 줄이 {len(s)}자 — {LINE_MAX}자 안으로 나눠 주세요"
    return ""


def problem_of(item: dict) -> str:
    text, reply = item.get("text", ""), item.get("reply", "")
    if not text.strip():
        return "본문이 비어 있음"
    if len(text) > TEXT_LIMIT or len(reply) > TEXT_LIMIT:
        return "본문이나 댓글이 500자 초과"
    if item.get("kind") == FOLLOWUP:
        if not str(item.get("reply_to_post", "")).isdigit():
            return "덧글을 달 글 번호(reply_to_post)가 없음"
        urls = ANY_URL_RE.findall(text)
        if len(urls) != 1 or not BLOG_LINK_RE.fullmatch(urls[0]):
            return "덧글에는 goghibli 블로그 주소가 정확히 1개 있어야 함"
        return ""
    if item.get("quote_of") and not str(item["quote_of"]).isdigit():
        return "인용할 글 번호(quote_of)는 숫자여야 함"
    if BLOCK_RE.search(text) or BARE_DOMAIN_RE.search(text):
        return "본문에 주소나 미완성 표시가 있음(링크는 reply에)"
    if NEO_RE.search(text):
        return "본문에 '너' 호칭이 있음 — 독자는 '스치니들'로 부름"
    if is_general(item):  # 링크·광고 없는 일반 글: 댓글·영상 없이 본문(+사진)만
        if reply or item.get("video"):
            return "일반 글에는 댓글·영상을 넣지 않음"
        return images_problem(item) or gif_problem(item)
    if item.get("kind") == INFO:
        return info_problem(item)
    kind = shop_of(item)
    if kind not in SHOPS:
        return f"알 수 없는 글 종류: {kind}"
    rule = SHOPS[kind]
    # 2026-11-24 사용자 "쿠팡과 네이버 링크를 한 글에 함께 허용하고, 고지 두 줄을 같이 넣기 / 고쳐":
    # also(함께 다는 종류 목록)가 있으면 그 종류들의 고지 문구도 모두 있어야 하고, 링크는 어느 종류 것이든 된다.
    also = item.get("also") or []
    if not isinstance(also, list) or any(a not in SHOPS or a == kind for a in also):
        return "함께 다는 종류(also)는 다른 쇼핑 종류 이름 목록이어야 함"
    rules = [(kind, rule)] + [(a, SHOPS[a]) for a in also]
    # 2026-11-10 사용자 "본문 끝 [광고]를 빼고 첫 댓글에만" (응 바꿔줘): 본문 마지막 줄 검사 없앰.
    # 광고 표시는 아래 '첫 댓글 첫 줄 [광고]' 검사가 맡는다. 본문에 남아 있어도(옛 큐) 막지 않는다.
    for name, r in rules:
        if r["disclosure"] not in reply:
            return f"댓글에 {name} 고지 문구가 없음"
    link = re.compile("|".join(f"(?:{r['link'].pattern})" for _, r in rules))
    urls = ANY_URL_RE.findall(reply)
    max_links = rule.get("max_links", 1) if not also else sum(r.get("max_links", 1) for _, r in rules)
    if not 1 <= len(urls) <= max_links or not all(link.fullmatch(u) for u in urls):
        return f"댓글에 {kind} 링크가 1~{max_links}개 있어야 함" if max_links > 1 else f"댓글에 {kind} 링크가 정확히 1개 있어야 함"
    # 2026-11-09 사용자 "[광고]를 첫 댓글에 처음에 넣어줘야징": 첫 댓글 첫 줄도 광고 표시로 시작
    if not reply.lstrip().startswith("[광고]"):
        return f"첫 댓글 첫 줄이 [광고]로 시작하지 않음(광고 표시 {rule['tag']})"
    return thread_problem(item, link) or media_problem(item)


def posted_today(items: list[dict], now: datetime, kind: str | None = COUPANG) -> int:
    """오늘(KST) 올렸거나 올라갔을 수 있는 kind 글 수(kind=None이면 덧글 뺀 전체). 게시 실패도 실제로는 올라갔을 수 있어 센다."""
    today = now.astimezone(KST).date()
    count = 0
    for it in items:
        maybe_posted = it.get("status") == FAILED and str(it.get("note", "")).startswith("게시 실패")
        same_kind = it.get("kind") != FOLLOWUP if kind is None else shop_of(it) == kind
        if not same_kind or (it.get("status") not in (DONE, IN_PROGRESS) and not maybe_posted):
            continue
        stamp = it.get("published_at") or it.get("publish_at")
        if not stamp:
            continue
        try:
            at = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if (at if at.tzinfo else at.replace(tzinfo=KST)).astimezone(KST).date() == today:
            count += 1
    return count


def wait_until_ready(container: str, token: str, http: Http, sleep) -> None:
    """영상 컨테이너는 Threads가 영상을 처리할 때까지 기다려야 게시할 수 있다."""
    for _ in range(VIDEO_POLL_TRIES):
        sleep(VIDEO_POLL_SECONDS)
        state = http("GET", f"{BASE}/{container}", {"fields": "status,error_message", "access_token": token})
        if state.get("status") == "FINISHED":
            return
        if state.get("status") in ("ERROR", "EXPIRED"):
            raise ThreadsError(f"영상 처리 실패: {state.get('error_message') or state.get('status')}")
    raise ThreadsError("영상 처리가 10분 안에 끝나지 않음")


def carousel_children(images: list[str], token: str, http: Http, sleep) -> str:
    """사진마다 캐러셀 항목 컨테이너를 만들고 쉼표로 이은 id를 돌려준다."""
    children = [http("POST", f"{BASE}/me/threads", {"media_type": "IMAGE", "image_url": SITE_URL + image,
                                                     "is_carousel_item": "true", "access_token": token})["id"]
                for image in images]
    sleep(CONTAINER_WAIT_SECONDS)
    return ",".join(children)


def publish(text: str, token: str, http: Http, sleep, reply_to: str = "", video: str = "",
            images: list[str] | None = None, gif: str = "", quote: str = "") -> str:
    params = {"media_type": "TEXT", "text": text, "access_token": token}
    if video:
        params.update(media_type="VIDEO", video_url=SITE_URL + video)
    elif images and len(images) == 1:
        params.update(media_type="IMAGE", image_url=SITE_URL + images[0])
    elif images:
        params.update(media_type="CAROUSEL", children=carousel_children(images, token, http, sleep))
    elif gif:
        params["gif_attachment"] = json.dumps({"gif_id": gif, "provider": "GIPHY"})
    if reply_to:
        params["reply_to_id"] = reply_to
    if quote:  # 내 예전 글을 인용(2026-11-02 사용자 "이 글이랑 엮어서")
        params["quote_post_id"] = quote
    container = http("POST", f"{BASE}/me/threads", params)["id"]
    if video or images:  # 사진도 Threads가 내려받아 처리할 때까지 기다린다
        wait_until_ready(container, token, http, sleep)
    else:
        sleep(CONTAINER_WAIT_SECONDS)
    return http("POST", f"{BASE}/me/threads_publish", {"creation_id": container, "access_token": token})["id"]


def publish_thread(thread: list[str], parent: str, token: str, http: Http, sleep) -> dict:
    """타래 답글을 앞 답글 아래로 차례로 단다. 중간에 실패하면 거기서 멈추고 남은 것을 기록한다."""
    ids = []
    for n, text in enumerate(thread, 2):
        try:
            parent = publish(text, token, http, sleep, reply_to=parent)
        except PUBLISH_ERRORS as error:
            return {"thread_ids": ids, "reply_error": f"타래 {n}번째 답글 실패: {error} — 본문·앞 답글은 올라감, 나머지만 직접 달기"}
        ids.append(parent)
    return {"thread_ids": ids} if ids else {}


def notify(result: str, path: Path = QUEUE_PATH, http: Http = http_json) -> str:
    """게시 결과를 텔레그램으로 알린다(2026-11-03 사용자). Secret이 없거나 '올릴 글 없음'이면 조용히 넘어간다.
    알림 실패는 게시를 막지 않는다. 토큰이 든 주소는 오류 메시지에 넣지 않는다."""
    bot = os.environ.get("PICKHARU_TELEGRAM_TOKEN", "").strip()
    chat = os.environ.get("PICKHARU_TELEGRAM_CHAT_ID", "").strip()
    if not bot or not chat or result.startswith("올릴 글 없음"):
        return ""
    icon = "✅" if result.startswith("올림") and "실패" not in result else "⚠️"
    text = f"{icon} pick.haru {result}"
    match = re.search(r"\(([\w-]+)\)|: ([\w-]+) →", result)
    item_id = next((g for g in match.groups() if g), "") if match else ""
    item = next((it for it in load_queue(path) if it.get("id") == item_id), None) if item_id else None
    if item:
        text += "\n" + item["text"].splitlines()[0]
        if item.get("reply_error"):
            text += "\n" + item["reply_error"]
    try:
        http("POST", f"https://api.telegram.org/bot{bot}/sendMessage", {"chat_id": chat, "text": text})
    except PUBLISH_ERRORS:
        print("::warning::텔레그램 알림 실패", flush=True)
    return text


def check_account(token: str, http: Http = http_json) -> str:
    me = http("GET", f"{BASE}/me", {"fields": "id,username", "access_token": token})
    if me.get("username") != EXPECTED_USERNAME:
        raise ThreadsError(f"토큰 계정이 {EXPECTED_USERNAME}이 아닙니다: {me.get('username')}")
    return me["username"]


def run_once(now: datetime, token: str, http: Http = http_json,
             commit: Callable[[str], bool] = lambda m: git_commit_push(m, QUEUE_PATH),
             sleep=time.sleep, path: Path = QUEUE_PATH) -> str:
    items = load_queue(path)
    due, items = pick_due(items, now)
    if due is None:
        save_queue(items, path)
        commit("chore: pick.haru 예약 목록 정리 (늦은 글 실패 처리)")
        return "올릴 글 없음"
    problem = approval_problem(due) or problem_of(due) or ("소식 시간이 지나 올리지 않음" if expired(due, now) else "")
    if not problem and due.get("kind") != FOLLOWUP:
        kind = shop_of(due)
        cap = GENERAL_CAP if is_general(due) else cap_of(kind, now)
        limit = total_cap(now)
        if posted_today(items, now, kind) >= cap:
            problem = f"오늘 {kind} 글을 이미 {cap}개 올려 하루 상한 초과"
        elif limit is not None and posted_today(items, now, None) >= limit:
            problem = f"오늘 글을 이미 {limit}개 올려 하루 전체 상한 초과"
    if problem:
        save_queue(with_status(items, due["id"], status=FAILED, note=problem), path)
        commit("chore: pick.haru 예약 글 검사 실패")
        return f"올리지 않음: {problem}"
    check_account(token, http)
    save_queue(with_status(items, due["id"], status=IN_PROGRESS), path)
    if not commit(f"chore: pick.haru 글 올리는 중 ({due['id']})"):
        # 로컬 파일은 이미 '올리는 중'이라 계속 돌면 이 글이 조용히 빠진다. 멈춰서 실패가 보이게 한다.
        raise SystemExit(f"올리는 중 표시를 저장하지 못해 올리지 않음 ({due['id']}) — 큐를 확인한 뒤 다시 push")
    try:
        post_id = publish(due["text"], token, http, sleep, video=due.get("video", ""), images=due.get("images"), quote=due.get("quote_of", ""),
                          gif=due.get("gif", ""), reply_to=str(due.get("reply_to_post", "")))
    except PUBLISH_ERRORS as error:
        note = f"게시 실패: {error} — Threads에 올라갔는지 먼저 확인한 뒤 다시 예약"
        save_queue(with_status(load_queue(path), due["id"], status=FAILED, note=note), path)
        commit("chore: pick.haru 글 게시 실패 기록")
        raise SystemExit(note)
    done = {"status": DONE, "post_id": post_id, "published_at": datetime.now(KST).isoformat(timespec="minutes")}
    if not is_general(due) and due.get("kind") != FOLLOWUP:
        try:
            done["reply_id"] = publish(due["reply"], token, http, sleep, reply_to=post_id)
        except PUBLISH_ERRORS as error:
            done["reply_error"] = f"링크 댓글 실패: {error} — 본문은 올라감, 댓글만 직접 달기"
        else:
            done.update(publish_thread(due.get("thread", []), done["reply_id"], token, http, sleep))
    save_queue(with_status(load_queue(path), due["id"], **done), path)
    commit(f"chore: pick.haru 글 게시 완료 ({due['id']})")
    return f"올림: {due['id']} → {post_id}" + (" (댓글 실패)" if "reply_error" in done else "")


def next_wait(items: list[dict], now: datetime, limit: timedelta) -> float | None:
    """가장 이른 '예약' 글까지 남은 초. 지났으면 0, 없거나 limit보다 멀면 None."""
    times = []
    for it in items:
        if it.get("status") != READY:
            continue
        try:
            at = datetime.fromisoformat(it["publish_at"])
        except (KeyError, ValueError):
            return 0
        times.append(at if at.tzinfo else at.replace(tzinfo=KST))
    if not times:
        return None
    wait = (min(times) - now).total_seconds()
    return None if wait > limit.total_seconds() else max(wait, 0.0)


def relay_delay(items: list[dict], now: datetime) -> float | None:
    """다음 --wait 실행을 부르기 전 기다릴 초. 남은 '예약' 글이 없으면 None."""
    times = []
    for it in items:
        if it.get("status") != READY:
            continue
        try:
            at = datetime.fromisoformat(it["publish_at"])
        except (KeyError, ValueError):
            continue
        at = at if at.tzinfo else at.replace(tzinfo=KST)
        if now - at <= LATE_LIMIT:  # 너무 늦은 글은 다음 실행이 '실패'로 정리하므로 기다릴 이유가 아님
            times.append(at)
    if not times:
        return None
    delay = min(times) - RELAY_LEAD - now
    return min(max(delay, RELAY_MIN), RELAY_MAX).total_seconds()


def session(token: str, clock: Callable[[], datetime] = lambda: datetime.now(KST), sleep=time.sleep,
            pull: Callable[[], bool] = lambda: git_pull(QUEUE_PATH), run=None,
            path: Path = QUEUE_PATH, restart: Callable[[datetime], None] | None = None) -> list[str]:
    """push 직후 실행: MAX_SESSION 안에 예약된 글을 시각마다 기다렸다가 하나씩 올린다.
    pull 할 때마다 발행기 코드가 바뀌었으면 새 코드로 다시 시작한다(ig-pickharu 도 이 함수를 쓴다)."""
    run = run or (lambda now: run_once(now, token, path=path))
    restart = restart or restart_if_code_changed
    end = session_end(clock(), MAX_SESSION)
    # checkout은 push 시점 커밋이라, 앞 실행을 기다리는 사이 큐가 바뀌었을 수 있다. 시작할 때 최신본부터 받는다.
    if not pull():
        raise SystemExit("최신 예약 목록을 받지 못해 올리지 않음")
    restart(end)
    results = []
    while True:
        wait = next_wait(load_queue(path), clock(), end - clock())
        if wait is None:
            return results or ["올릴 글 없음"]
        if wait > 0:
            # 한 번에 끝까지 자지 않고 POLL_EVERY마다 깨어 큐를 다시 본다. 자는 동안 더 이른 글이 승인되면
            # 그 글을 놓치고 원래 글 시각까지 늦어진다(11/12 18:55 스레드 글이 19:40까지 밀림).
            print(f"{int(wait // 60)}분 {int(wait % 60)}초 기다린 뒤 올립니다(그동안 {int(POLL_EVERY.total_seconds() // 60)}분마다 예약 목록 확인).", flush=True)
            left = wait
            while left > 0:
                nap = min(left, POLL_EVERY.total_seconds())
                sleep(nap)
                left -= nap
                # 기다리는 동안 큐가 바뀌었을 수 있다(취소·수정·새 글). 최신본을 못 받으면 올리지 않는다.
                if not pull():
                    raise SystemExit("기다린 뒤 최신 예약 목록을 받지 못해 올리지 않음")
                restart(end)
                fresh = next_wait(load_queue(path), clock(), end - clock())
                if left > 0 and (fresh is None or fresh < left):
                    break  # 글이 취소됐거나 더 이른 글이 생김 → 처음부터 다시 계산
            if left > 0:
                continue
        try:
            results.append(run(clock()))
        except SystemExit as stop:
            notify(str(stop.code), path)
            raise
        print(results[-1], flush=True)
        notify(results[-1], path)


def refresh(token: str, repo: str, pat: str, http: Http = http_json, gh=None, encrypt=None,
            mask: Callable[[str], None] = lambda s: None) -> str:
    from refresh_token import github_call, refresh_threads_token, sealed_box_encrypt, update_secret
    new_token, expires_in = refresh_threads_token(token, http)
    mask(new_token)
    check_account(new_token, http)  # 새 토큰이 같은 계정인지 확인한 뒤에만 바꾼다
    update_secret(repo, new_token, gh or github_call(pat), encrypt or sealed_box_encrypt, name=SECRET_NAME)
    return f"pick.haru 토큰 갱신 완료 — 앞으로 {expires_in // 86400}일 유효"


def main() -> int:
    if "--relay-delay" in sys.argv:  # 워크플로 이어달리기 단계용, 토큰 필요 없음
        delay = relay_delay(load_queue(QUEUE_PATH), datetime.now(KST))
        print("" if delay is None else int(delay))
        return 0
    token = os.environ.get("PICKHARU_THREADS_ACCESS_TOKEN", "").strip()
    if not token:
        print("PICKHARU_THREADS_ACCESS_TOKEN Secret이 없습니다.", file=sys.stderr)
        return 1
    if "--check" in sys.argv:
        print(f"토큰 정상: {check_account(token)}")
        return 0
    if "--refresh" in sys.argv:
        pat = os.environ.get("GH_SECRETS_PAT", "").strip()
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
        if not pat:
            print("::warning::GH_SECRETS_PAT Secret이 없어 토큰 자동 갱신을 건너뜁니다.")
            return 0
        print(refresh(token, repo, pat, mask=lambda s: print(f"::add-mask::{s}")))
        return 0
    if "--wait" in sys.argv:
        session(token)
        return 0
    try:
        result = run_once(datetime.now(KST), token)
    except SystemExit as stop:
        notify(str(stop.code))
        raise
    print(result)
    notify(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
