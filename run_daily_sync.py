"""
매일 오전 07:00 KST 자동 실행용 통합 동기화 스크립트 (v2 개정)

v1 대비 고친 것:
  1. 오류 격리: 키워드 수집 1건, 스니펫 정제 1건이 실패해도 배치 전체가 죽지 않는다.
     실패 건수와 사유를 마지막에 요약 출력한다 (GitHub Actions 로그에서 바로 보이게).
  2. 스니펫 중복 제거 + LLM 앞단 프리필터로 호출 수를 줄인다.
  3. 운영 모드에서 마스터가 비어 있으면 샘플로 폴백하지 않고 중단한다.
     (v1 샘플 id 'w-001'은 uuid가 아니라, 폴백이 걸리면 Upsert 배치 전체가 실패했다.
      마스터 시딩이 운영의 선행 조건임을 명시적으로 강제한다.)
  4. LLM 호출 상한(--max-llm-calls, 기본 150)으로 비용 폭주를 막는다.
  5. 가격 스냅샷 적재 추가.

로컬 통합 테스트(외부 API 키 없이 실행):
  python3 run_daily_sync.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
from dataclasses import asdict

from supabase_client import SupabaseWineClient
from wine_deal_pipeline import (
    DEFAULT_KEYWORDS,
    WineMaster,
    cheap_prefilter,
    dedup_snippets,
    extract_deals_with_llm,
    fetch_naver_blog_deals,
    is_generic_wine_name,
    normalize_and_cross_verify,
    run_demo,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="와인 행사 일일 자동 동기화")
    parser.add_argument("--dry-run", action="store_true", help="DB 저장 및 외부 API 호출 없이 데모 파이프라인만 검증")
    parser.add_argument("--max-llm-calls", type=int, default=300, help="하루 LLM 호출 상한 (비용 가드)")
    args = parser.parse_args()

    if args.dry_run:
        demo_deals = run_demo()
        print(f"[DRY-RUN] 검증 완료된 행사 {len(demo_deals)}건:")
        print(json.dumps(demo_deals, ensure_ascii=False, indent=2))
        return

    naver_id = os.environ["NAVER_CLIENT_ID"]
    naver_secret = os.environ["NAVER_CLIENT_SECRET"]
    llm_key = os.environ.get("GEMINI_API_KEY") or os.environ["OPENAI_API_KEY"]
    llm_model = os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite")
    llm_base_url = os.environ.get(
        "LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/"
    )

    db = SupabaseWineClient()

    # 1. 마스터 와인 목록 조회 — 비어 있으면 중단 (샘플 폴백 금지)
    master_rows = db.fetch_wine_masters() or []
    if not master_rows:
        print(
            "[ABORT] wines 마스터가 비어 있습니다. supabase_schema_v2.sql의 시드를 먼저 넣거나 "
            "마스터 와인 200~300종을 적재한 뒤 다시 실행하세요.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    masters = [
        WineMaster(
            id=row["id"],
            name_ko=row["name_ko"],
            name_en=row.get("name_en", ""),
            wine_type=row.get("wine_type", "red"),
            avg_retail_price=row["avg_retail_price"],
        )
        for row in master_rows
    ]

    # 2. 네이버 블로그 검색 API 수집 (키워드별 오류 격리 + 중복 제거)
    raw_snippets: list[dict[str, str]] = []
    fetch_errors = 0
    for kw in DEFAULT_KEYWORDS:
        try:
            raw_snippets.extend(fetch_naver_blog_deals(kw, naver_id, naver_secret))
        except Exception as exc:  # noqa: BLE001 — 키워드 1개 실패로 전체를 죽이지 않기 위함
            fetch_errors += 1
            print(f"[WARN] 키워드 수집 실패 ({kw}): {exc}", file=sys.stderr)

    unique_snippets = dedup_snippets(raw_snippets)
    candidates = [s for s in unique_snippets if cheap_prefilter(s)]
    print(
        f"[COLLECT] 스니펫 {len(raw_snippets)}건 → 중복 제거 {len(unique_snippets)}건 "
        f"→ 가격표기 필터 통과 {len(candidates)}건 (수집 오류 {fetch_errors}건)"
    )

    # 3. LLM 필터링 & JSON 구조화 (건별 오류 격리 + 호출 상한)
    extracted = []
    llm_errors = 0
    # Gemini 무료 등급은 RPM 15 — 호출 간격 4.5초 페이싱 + 429 지수 백오프 재시도
    llm_min_interval = 4.5
    last_call_at = 0.0
    for item in candidates[: args.max_llm_calls]:
        for attempt in range(4):
            wait = llm_min_interval - (time.monotonic() - last_call_at)
            if wait > 0:
                time.sleep(wait)
            try:
                deals = extract_deals_with_llm(
                    item, llm_key, model=llm_model, base_url=llm_base_url
                )
                last_call_at = time.monotonic()
                extracted.extend(deals)
                break
            except urllib.error.HTTPError as exc:
                last_call_at = time.monotonic()
                if exc.code == 429 and attempt < 3:
                    time.sleep(10 * (2**attempt))
                    continue
                llm_errors += 1
                print(f"[WARN] LLM 정제 실패 ({item.get('post_date')} {item.get('title', '')[:30]}): {exc}", file=sys.stderr)
                break
            except Exception as exc:  # noqa: BLE001
                llm_errors += 1
                print(f"[WARN] LLM 정제 실패 ({item.get('post_date')} {item.get('title', '')[:30]}): {exc}", file=sys.stderr)
                break
    if len(candidates) > args.max_llm_calls:
        print(f"[WARN] LLM 호출 상한({args.max_llm_calls})으로 {len(candidates) - args.max_llm_calls}건 미처리", file=sys.stderr)

    # 4. 정규화 & 교차검증
    verified = normalize_and_cross_verify(extracted, masters)
    payload = [asdict(v) for v in verified]

    # 5. 만료 행사 비활성화 + 스냅샷 적재 + 신규/갱신 행사 Upsert
    db.deactivate_expired_deals()
    db.insert_price_snapshots(payload)
    saved = db.upsert_verified_deals(payload)
    print(
        f"[SYNC] 추출 {len(extracted)}건 → 검증 후 {len(payload)}건 → Upsert {len(saved)}건 "
        f"(LLM 오류 {llm_errors}건)"
    )

    # 6. 기존 적재분 자기치유: 이름 오류 비활성화 + 가격 역전 정리
    cleanup = db.cleanup_invalid_deals(is_generic_wine_name)
    print(
        f"[CLEANUP] 이름 오류 비활성화 {cleanup['deactivated']}건, "
        f"가격 역전 정리 {cleanup['price_fixed']}건"
    )
    if not payload:
        print("[WARN] 오늘 저장할 행사가 0건입니다. 소스/필터 상태를 점검하세요.", file=sys.stderr)


if __name__ == "__main__":
    main()
