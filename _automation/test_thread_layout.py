"""2026-12-24 희야 「스레드 올릴때 줄바꾸기좀 잘해줘」 — 줄바꿈 검사."""
from pickharu_publish import layout_problem, DISCLOSURE


def test_products_on_one_line_rejected():
    item = {"text": "4910 지금 쿠폰 적용가가 꽤 내려가 있어 🖤\n눕시 온볼 자켓 185,920원(60%), 미스터제이슨 핀턱 와이드 27,930원(72%), 스웨이드 더비 24,430원(74%)."}
    assert "상품이 2개 이상" in layout_problem(item)


def test_two_sentences_on_one_line_rejected():
    item = {"text": "남성 플랫폼이라 실측표로 보고 고르면 돼. 12/21 기준이야."}
    assert "문장이 2개 이상" in layout_problem(item)
    item = {"text": "좋아", "reply": "쿠폰 조건은 결제 화면에서 최종가 확인! 가진 옷이랑 실측 비교하고 담아."}
    assert layout_problem(item).startswith("댓글 1번째 줄")


def test_long_line_rejected():
    assert "자 —" in layout_problem({"text": "가" * 51})


def test_ok_cases_pass():
    ok = {"text": "4910 지금 쿠폰 적용가가 꽤 내려가 있어 🖤\n눕시 온볼 자켓 185,920원(60%)\n핀턱 와이드 27,930원(72%)\n16,500원짜리가 지금 5,000원이야\n1. 이케아 겨울세일, 오늘까지\n스치니들은 머리띠파야, 가방파야? 🎈\n12/21 15:26 기준이야.",
          "reply": "[광고] 쿠팡파트너스\n" + DISCLOSURE + "\nhttps://link.coupang.com/a/abc 긴 설명이 붙어도 주소 줄은 건너뛴다 아주 길게 길게 길게 길게 길게"}
    assert layout_problem(ok) == ""
