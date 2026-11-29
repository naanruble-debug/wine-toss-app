"""
앱인토스 '오늘 마트 와인 얼마?' — 네이버 블로그 검색 API + LLM 구조화 파이프라인 (v2 개정)

v1 대비 교차검증 후 고친 것 (상세는 ../REVIEW.md):
  1. 스니펫 중복 제거: 같은 글이 여러 키워드에 걸려도 1건으로 처리하고,
     detection_count는 '행 수'가 아니라 '서로 다른 출처 지문(source_key) 수'로 센다.
     → 동일 글 중복이 '교차검증됨'으로 둔갑하던 가짜 검증 차단.
  2. LLM 앞단 프리필터: 가격(원) 표기가 없는 스니펫은 LLM을 호출하지 않는다 (비용·시간 절감).
  3. 가격 강제 변환: "19,800원" 문자열·19800.0 float도 정수로 변환. bool은 거부.
     (v1은 int가 아니면 조용히 버려서 실제 LLM 출력의 상당수가 누락될 수 있었다.)
  4. 정상가 추정 금지: normal_price_est는 스니펫에 명시된 경우에만 채우고, 없으면 null.
     할인율은 마스터 시세 또는 명시 정상가가 있을 때만 계산한다 (LLM 환각 할인율 차단).
  5. 가격 충돌 감지: 같은 마트·와인에서 가격이 10% 넘게 다르면 검증 실패(price_conflict)로 표시.
  6. valid_until 형식 검증, 와인명 공백 거부, deal_type 화이트리스트.
  7. valid_until이 없는 행사는 관측일 +14일이 지나면 자동 만료 처리.
  8. 호출 단위 오류 격리: 키워드/스니펫 하나가 실패해도 전체 배치가 죽지 않는다.
  9. SAMPLE_MASTERS의 id를 실제 uuid 형식으로 교체 (v1의 'w-001'은 uuid FK 컬럼에 넣으면 배치 전체 실패).

필수 환경변수 (실제 실행 시): NAVER_CLIENT_ID, NAVER_CLIENT_SECRET, OPENAI_API_KEY
로컬 테스트: python3 wine_deal_pipeline.py --demo
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Optional

NAVER_BLOG_API_URL = "https://naverapihub.apigw.ntruss.com/search/v1/blog"
DEFAULT_KEYWORDS = [
    "이마트 와인 할인",
    "이마트 와인장터",
    "트레이더스 와인 행사",
    "트레이더스 와인 할인",
    "코스트코 와인 가격",
    "코스트코 와인 할인",
    "롯데마트 와인 할인",
    "롯데마트 와인 행사",
    "홈플러스 와인 할인",
    "홈플러스 와인 행사",
    "CU 와인 특가",
    "GS25 와인 특가",
    "세븐일레븐 와인 특가",
    "이마트24 와인 특가",
    "편의점 와인 특가",
]
ALLOWED_MARTS = (
    "이마트", "트레이더스", "코스트코", "롯데마트", "홈플러스",
    "CU", "GS25", "세븐일레븐", "이마트24",
)
ALLOWED_DEAL_TYPES = ("정기할인", "와인장터", "번들", "상시특가", "월간행사")
STALE_DAYS_WITHOUT_VALID_UNTIL = 14
PRICE_CONFLICT_RATIO = 0.10
PRICE_PATTERN = re.compile(r"\d[\d,]*\s*원")


@dataclass
class WineMaster:
    id: str
    name_ko: str
    name_en: str
    wine_type: str
    avg_retail_price: int


@dataclass
class StructuredDeal:
    mart_name: str
    wine_name_ko: str
    wine_name_en: str
    sale_price: int
    normal_price_est: Optional[int]
    vintage: Optional[str]
    deal_type: str
    valid_until: Optional[str]
    source_type: str  # official | blog_api
    observed_date: str
    source_key: str  # 출처 지문(스니펫 해시 또는 공식 소스 식별자) — 검증 카운트 기준


@dataclass
class VerifiedWineDeal:
    wine_id: Optional[str]
    mart_name: str
    wine_name_ko: str
    wine_name_en: str
    sale_price: int
    normal_price_est: Optional[int]
    discount_rate: Optional[int]
    deal_type: str
    observed_date: str
    valid_until: Optional[str]
    is_verified: bool
    detection_count: int  # 서로 다른 source_key 수
    price_conflict: bool
    is_active: bool


# ---------------------------------------------------------------------------
# 유틸
# ---------------------------------------------------------------------------
def strip_html(text: str) -> str:
    cleaned = re.sub(r"<[^>]+>", "", text or "")
    return html.unescape(cleaned).strip()


def normalize_name(name: str) -> str:
    # 빈티지 연도(19xx/20xx)는 매칭에서 제외 — 같은 와인의 연도 표기 차이로 매칭이 깨지지 않게
    without_year = re.sub(r"(19|20)\d{2}", "", name or "")
    return re.sub(r"[^a-z0-9가-힣]", "", without_year.lower())


GENERIC_NAME_TOKENS = ("가성비", "추천", "베스트", "인기", "순위", "총정리", "모음집", "핫딜")
CATEGORY_ONLY_NAMES = {
    "와인", "화이트와인", "레드와인", "로제와인", "스파클링와인", "샴페인", "레드", "화이트", "로제",
}


def is_generic_wine_name(name_ko: str) -> bool:
    """'가성비 화이트와인'처럼 특정 상품명이 아닌 수식어·품목명을 걸러낸다.

    블로그 제목의 수식어구가 상품명으로 추출되는 사고 방지용 결정적 게이트.
    LLM 프롬프트 규칙만으로는 재발을 막을 수 없어 코드에서도 검사한다.
    """
    raw = (name_ko or "").strip()
    if not raw:
        return True
    if any(tok in raw for tok in GENERIC_NAME_TOKENS):
        return True
    return normalize_name(raw) in CATEGORY_ONLY_NAMES


def snippet_fingerprint(title: str, snippet: str, post_date: str) -> str:
    raw = f"{title.strip()}|{snippet.strip()}|{post_date}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def parse_price(value: Any) -> Optional[int]:
    """LLM이 문자열/실수로 돌려준 가격을 정수로 강제 변환. 변환 불가·bool이면 None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float):
        return int(value) if value > 0 and float(value).is_integer() else None
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        if digits:
            price = int(digits)
            return price if price > 0 else None
    return None


def parse_date_or_none(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def cheap_prefilter(item: dict[str, str]) -> bool:
    """LLM 호출 전 값싼 1차 필터: 가격 표기가 아예 없으면 추출할 행사도 없다."""
    text = f"{item.get('title', '')} {item.get('snippet', '')}"
    return bool(PRICE_PATTERN.search(text))


# ---------------------------------------------------------------------------
# 1단계: 네이버 블로그 검색 API 수집 (+ 중복 제거)
# ---------------------------------------------------------------------------
def fetch_naver_blog_deals(
    query: str,
    client_id: str,
    client_secret: str,
    display: int = 30,
    max_age_days: int = 30,
) -> list[dict[str, str]]:
    """제목·요약·작성일만 사용한다. 원문 URL/블로거명은 저장하지 않는다(가드레일)."""
    params = urllib.parse.urlencode({"query": query, "display": display, "sort": "date"})
    req = urllib.request.Request(
        f"{NAVER_BLOG_API_URL}?{params}",
        headers={
            "X-NCP-APIGW-API-KEY-ID": client_id,
            "X-NCP-APIGW-API-KEY": client_secret,
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    cutoff = date.today() - timedelta(days=max_age_days)
    results: list[dict[str, str]] = []
    for item in payload.get("items", []):
        raw_date = item.get("postdate", "")
        try:
            post_dt = datetime.strptime(raw_date, "%Y%m%d").date()
        except ValueError:
            continue
        if post_dt < cutoff:
            continue
        title = strip_html(item.get("title", ""))
        snippet = strip_html(item.get("description", ""))
        results.append(
            {
                "title": title,
                "snippet": snippet,
                "post_date": post_dt.isoformat(),
                "source_key": snippet_fingerprint(title, snippet, post_dt.isoformat()),
            }
        )
    return results


def dedup_snippets(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """키워드가 달라도 같은 글이면 1건으로. (LLM 비용 절감 + 가짜 교차검증 방지)"""
    seen: dict[str, dict[str, str]] = {}
    for item in items:
        seen.setdefault(item["source_key"], item)
    return list(seen.values())


# ---------------------------------------------------------------------------
# 2단계: LLM 필터링 및 구조화
# ---------------------------------------------------------------------------
LLM_SYSTEM_PROMPT = f"""
너는 한국 대형마트·편의점 와인 할인 정보 정제기다.
입력된 제목/요약 스니펫에서 실제 마트·편의점 와인 판매가와 행사 정보를 추출해 JSON으로 반환하라.

제외 조건 (하나라도 해당하면 deals 배열을 빈 배열 []로 반환):
1. 맛집/와인바/레스토랑 홍보, 협찬/체험단 리뷰
2. 구체적인 판매 가격(원)이 명시되지 않은 글
3. 허용 마트 목록({", ".join(ALLOWED_MARTS)})에 속하지 않는 일반 로드샵/온라인몰

엄수 사항:
- normal_price_est는 스니펫에 정상가/정가가 명시된 경우에만 그 값을 넣고, 없으면 반드시 null로 반환하라.
  정상가를 추정·계산·상상하지 마라.
- valid_until도 스니펫에 행사 종료일이 명시된 경우에만 넣고, 없으면 null로 반환하라.
- wine_name_ko는 실제로 구매할 수 있는 특정 상품명(생산자·브랜드 + 제품명)이어야 한다.
  '가성비', '추천', '인기', '베스트' 같은 수식어구나 '화이트와인', '레드와인', '샴페인' 같은
  품목·카테고리 표현은 상품명이 아니다. 글에서 특정 상품명을 확정할 수 없으면 그 항목은 deals에 넣지 마라.
- 정상가와 할인가가 함께 언급되면 sale_price에는 반드시 할인가(더 낮은 가격)를 넣어라.
- sale_price는 숫자만 반환하라 (콤마·'원' 표기 금지).

출력 JSON 스키마:
{{
  "deals": [
    {{
      "mart_name": "허용 마트 중 정확히 하나",
      "wine_name_ko": "와인 한글명",
      "wine_name_en": "와인 영문명(모르면 빈 문자열)",
      "sale_price": 19800,
      "normal_price_est": 35000,
      "vintage": "2022 또는 null",
      "deal_type": "정기할인 | 와인장터 | 번들 | 상시특가 | 월간행사",
      "valid_until": "YYYY-MM-DD 또는 null"
    }}
  ]
}}
""".strip()


def extract_deals_with_llm(
    snippet_item: dict[str, str],
    api_key: str,
    model: str = "gemini-3.5-flash-lite",
    base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/",
) -> list[StructuredDeal]:
    """실패하면 예외를 올린다 — 호출자가 건별로 격리 처리한다."""
    user_content = (
        f"작성일: {snippet_item['post_date']}\n"
        f"제목: {snippet_item['title']}\n"
        f"내용 요약: {snippet_item['snippet']}"
    )
    body = json.dumps(
        {
            "model": model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": LLM_SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
        }
    ).encode("utf-8")

    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    raw_json = data["choices"][0]["message"]["content"]
    parsed = json.loads(raw_json)
    deals: list[StructuredDeal] = []

    for row in parsed.get("deals", []):
        if not isinstance(row, dict):
            continue
        mart = row.get("mart_name", "")
        price = parse_price(row.get("sale_price"))
        wine_ko = str(row.get("wine_name_ko", "")).strip()
        if mart not in ALLOWED_MARTS or price is None or not wine_ko or is_generic_wine_name(wine_ko):
            continue
        deal_type = row.get("deal_type", "정기할인")
        if deal_type not in ALLOWED_DEAL_TYPES:
            deal_type = "정기할인"
        deals.append(
            StructuredDeal(
                mart_name=mart,
                wine_name_ko=wine_ko,
                wine_name_en=str(row.get("wine_name_en", "")).strip(),
                sale_price=price,
                normal_price_est=parse_price(row.get("normal_price_est")),
                vintage=str(row["vintage"]) if row.get("vintage") else None,
                deal_type=deal_type,
                valid_until=parse_date_or_none(row.get("valid_until")),
                source_type="blog_api",
                observed_date=snippet_item["post_date"],
                source_key=snippet_item["source_key"],
            )
        )
    return deals


# ---------------------------------------------------------------------------
# 3단계: 마스터 DB 퍼지 매칭 & 교차검증
# ---------------------------------------------------------------------------
def match_wine_master(
    wine_ko: str, wine_en: str, masters: list[WineMaster], threshold: float = 0.72
) -> Optional[WineMaster]:
    target_ko = normalize_name(wine_ko)
    target_en = normalize_name(wine_en)
    if not target_ko and not target_en:
        return None
    best_match: Optional[WineMaster] = None
    best_score = 0.0
    for m in masters:
        score_ko = SequenceMatcher(None, target_ko, normalize_name(m.name_ko)).ratio()
        score_en = (
            SequenceMatcher(None, target_en, normalize_name(m.name_en)).ratio()
            if target_en
            else 0.0
        )
        score = max(score_ko, score_en)
        if score > best_score:
            best_score = score
            best_match = m
    return best_match if best_score >= threshold else None


def normalize_and_cross_verify(
    raw_deals: list[StructuredDeal],
    masters: list[WineMaster],
    today_str: Optional[str] = None,
) -> list[VerifiedWineDeal]:
    today_dt = datetime.strptime(today_str or date.today().isoformat(), "%Y-%m-%d").date()
    grouped: dict[tuple[str, str], list[tuple[StructuredDeal, Optional[WineMaster]]]] = defaultdict(list)

    for d in raw_deals:
        if d.valid_until:
            if datetime.strptime(d.valid_until, "%Y-%m-%d").date() < today_dt:
                continue
        else:
            # 종료일 미상 행사는 관측일이 오래되면 자동 만료 (영구 노출 방지)
            try:
                observed = datetime.strptime(d.observed_date, "%Y-%m-%d").date()
            except ValueError:
                continue
            if (today_dt - observed).days > STALE_DAYS_WITHOUT_VALID_UNTIL:
                continue
        master = match_wine_master(d.wine_name_ko, d.wine_name_en, masters)
        dedup_key = master.id if master else normalize_name(d.wine_name_ko)
        grouped[(d.mart_name, dedup_key)].append((d, master))

    verified_list: list[VerifiedWineDeal] = []
    for (_, _), group in grouped.items():
        group.sort(key=lambda x: x[0].observed_date, reverse=True)
        rep, master = group[0]

        # 서로 다른 출처 수로만 검증한다 (같은 글 중복은 1로 셈)
        distinct_sources = {g.source_key for g, _ in group}
        has_official = any(g.source_type == "official" for g, _ in group)

        # 가격 충돌: 출처마다 가격이 10% 넘게 다르면 어느 쪽이 맞는지 모른다 → 검증 보류
        prices = {g.sale_price for g, _ in group}
        price_conflict = False
        if len(prices) > 1:
            lo, hi = min(prices), max(prices)
            price_conflict = lo > 0 and (hi - lo) / lo > PRICE_CONFLICT_RATIO

        base_price = master.avg_retail_price if master else rep.normal_price_est
        discount_rate = None
        if base_price and base_price > rep.sale_price:
            discount_rate = round((1 - rep.sale_price / base_price) * 100)
        elif base_price:
            # 판매가가 기준가(마스터 평균가 또는 스니펫 정상가) 이상이면 할인이 성립하지 않는다.
            # 기준가를 그대로 저장하면 앱에 판매가보다 낮은 '취소선 정상가'가 표시되는 사고가 난다.
            # → 정상가를 비워 가짜 할인이 표시되지 않게 하고, 가격 충돌로 표시해 검증을 보류한다.
            base_price = None
            price_conflict = True

        is_verified = (has_official or len(distinct_sources) >= 2) and not price_conflict

        verified_list.append(
            VerifiedWineDeal(
                wine_id=master.id if master else None,
                mart_name=rep.mart_name,
                wine_name_ko=master.name_ko if master else rep.wine_name_ko,
                wine_name_en=master.name_en if master else rep.wine_name_en,
                sale_price=rep.sale_price,
                normal_price_est=base_price,
                discount_rate=discount_rate,
                deal_type=rep.deal_type,
                observed_date=rep.observed_date,
                valid_until=rep.valid_until,
                is_verified=is_verified,
                detection_count=len(distinct_sources),
                price_conflict=price_conflict,
                is_active=True,
            )
        )

    verified_list.sort(key=lambda x: (not x.is_verified, -(x.discount_rate or 0)))
    return verified_list


# ---------------------------------------------------------------------------
# 실행 및 데모 모드
# ---------------------------------------------------------------------------
# 주의: 아래 id는 '형식만 맞춘' uuid다. 실제 운영에서는 DB의 wines.id를 그대로 써야 하며,
# 이 샘플은 데모 전용이다 (run_daily_sync는 운영 모드에서 샘플 폴백을 하지 않는다).
SAMPLE_MASTERS = [
    WineMaster("00000000-0000-4000-8000-000000000001", "몬테스 알파 카베르네 소비뇽", "Montes Alpha Cabernet Sauvignon", "red", 32000),
    WineMaster("00000000-0000-4000-8000-000000000002", "1865 셀렉티드 빈야드 까베르네 소비뇽", "1865 Selected Vineyards Cabernet Sauvignon", "red", 35000),
    WineMaster("00000000-0000-4000-8000-000000000003", "클라우디 베이 소비뇽 블랑", "Cloudy Bay Sauvignon Blanc", "white", 52000),
]


def run_demo() -> list[dict[str, Any]]:
    """API 키 없이 2·3단계 검증 로직을 테스트하는 데모.
    v2 케이스 추가: ① 동일 출처 중복은 검증으로 세지 않음 ② 가격 충돌 시 검증 보류."""
    mock_extracted = [
        # 서로 다른 출처 2건이 같은 가격 → 검증됨
        StructuredDeal("이마트", "몬테스 알파 까베르네 소비뇽", "Montes Alpha", 19800, 32000, "2022", "와인장터", "2026-12-05", "blog_api", "2026-11-28", "src-A"),
        StructuredDeal("이마트", "몬테스알파 카베르네 소비뇽", "", 19800, None, None, "와인장터", "2026-12-05", "blog_api", "2026-11-29", "src-B"),
        # 같은 출처(src-C)가 두 번 잡힌 경우 → detection 1, 검증 안 됨 (v1에서는 검증됨으로 오판)
        StructuredDeal("코스트코", "클라우디 베이 소비뇽 블랑", "Cloudy Bay", 38900, 52000, "2024", "정기할인", "2026-12-10", "blog_api", "2026-11-29", "src-C"),
        StructuredDeal("코스트코", "클라우디 베이 소비뇽 블랑", "Cloudy Bay", 38900, 52000, "2024", "정기할인", "2026-12-10", "blog_api", "2026-11-29", "src-C"),
        # 공식 소스 1건 → 검증됨
        StructuredDeal("GS25", "1865 셀렉티드 카베르네 소비뇽", "1865", 24900, 35000, None, "정기할인", "2026-11-30", "official", "2026-11-25", "src-official-gs25"),
        # 가격 충돌(19,800 vs 25,900) → 검증 보류 + price_conflict
        StructuredDeal("홈플러스", "몬테스 알파 카베르네 소비뇽", "", 19800, 32000, None, "정기할인", None, "blog_api", "2026-11-28", "src-D"),
        StructuredDeal("홈플러스", "몬테스 알파 카베르네 소비뇽", "", 25900, 32000, None, "정기할인", None, "blog_api", "2026-11-29", "src-E"),
        # 만료 행사 → 제외
        StructuredDeal("홈플러스", "만료된 특가 와인", "", 9900, 20000, None, "정기할인", "2026-11-01", "blog_api", "2026-10-28", "src-F"),
    ]
    verified = normalize_and_cross_verify(mock_extracted, SAMPLE_MASTERS, today_str="2026-11-29")
    return [asdict(v) for v in verified]


def main() -> None:
    parser = argparse.ArgumentParser(description="앱인토스 와인 할인 파이프라인")
    parser.add_argument("--demo", action="store_true", help="API 키 없이 데모 데이터로 검증 실행")
    args = parser.parse_args()

    if args.demo:
        print(json.dumps(run_demo(), ensure_ascii=False, indent=2))
        return

    print("운영 실행은 run_daily_sync.py를 사용하세요.", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
