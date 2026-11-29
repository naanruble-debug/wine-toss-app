"""
시드 시세 검증기 — seed_wines.csv의 avg_retail_price(초안 추정치)를
네이버 쇼핑 검색 API 실측 가격과 대조해 리포트를 만든다.

같은 네이버 Client ID/Secret을 쓴다 (검색 API 그룹 한도 공유, 일 25,000회).
블로그 파이프라인과 같은 키로 충분 — 추가 발급 불필요.

사용법:
  NAVER_CLIENT_ID=... NAVER_CLIENT_SECRET=... python3 seed_price_check.py
  → seed_price_report.csv 생성 (draft_price, market_median, diff_pct, 표본수)

판정 기준(리포트 flag 열):
  - diff ±15% 이내: ok
  - 그 밖: review (초안 수정 검토)
  - 표본 3개 미만: low_sample (중앙값 신뢰 불가 — 수동 확인)

주의: 쇼핑 검색에는 병행수입·세트·미니어처가 섞인다. 초안가의 0.5~2배 범위 밖
가격은 이상치로 제외하고 중앙값을 쓴다. 최종 확정은 사람이 리포트를 보고 한다 —
이 스크립트는 '검증 큐'를 만들 뿐, DB를 직접 고치지 않는다.
"""

from __future__ import annotations

import csv
import json
import os
import statistics
import sys
import time
import urllib.parse
import urllib.request

SHOP_API_URL = "https://openapi.naver.com/v1/search/shop.json"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def fetch_shop_prices(query: str, client_id: str, client_secret: str, display: int = 20) -> list[int]:
    params = urllib.parse.urlencode({"query": query, "display": display, "sort": "sim"})
    req = urllib.request.Request(
        f"{SHOP_API_URL}?{params}",
        headers={"X-Naver-Client-Id": client_id, "X-Naver-Client-Secret": client_secret},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    prices: list[int] = []
    for item in payload.get("items", []):
        # 세트/번들 상품은 단품 시세를 왜곡하므로 제외
        title = item.get("title", "")
        if any(k in title for k in ("세트", "SET", "+1", "미니어처", "200ml", "375ml")):
            continue
        try:
            price = int(item.get("lprice") or 0)
        except ValueError:
            continue
        if price > 0:
            prices.append(price)
    return prices


def main() -> None:
    client_id = os.environ["NAVER_CLIENT_ID"]
    client_secret = os.environ["NAVER_CLIENT_SECRET"]

    seed_path = os.path.join(BASE_DIR, "seed_wines.csv")
    with open(seed_path, encoding="utf-8-sig") as f:
        seed_rows = list(csv.DictReader(f))

    report: list[dict[str, object]] = []
    for i, row in enumerate(seed_rows, 1):
        draft = int(row["avg_retail_price"])
        try:
            raw = fetch_shop_prices(row["name_ko"], client_id, client_secret)
        except Exception as exc:  # noqa: BLE001
            print(f"[WARN] {row['name_ko']}: {exc}", file=sys.stderr)
            raw = []
        in_range = [p for p in raw if draft * 0.5 <= p <= draft * 2.0]
        median = int(statistics.median(in_range)) if in_range else 0
        diff_pct = round((median - draft) / draft * 100, 1) if median else None
        if len(in_range) < 3:
            flag = "low_sample"
        elif diff_pct is not None and abs(diff_pct) <= 15:
            flag = "ok"
        else:
            flag = "review"
        report.append({
            "name_ko": row["name_ko"],
            "draft_price": draft,
            "market_median": median or "",
            "diff_pct": diff_pct if diff_pct is not None else "",
            "samples": len(in_range),
            "flag": flag,
        })
        if i % 20 == 0:
            print(f"... {i}/{len(seed_rows)}")
        time.sleep(0.11)  # 검색 API 과호출 방지 (약 9req/s 이하)

    out_path = os.path.join(BASE_DIR, "seed_price_report.csv")
    with open(out_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=list(report[0].keys()))
        writer.writeheader()
        writer.writerows(report)

    counts: dict[str, int] = {}
    for r in report:
        counts[str(r["flag"])] = counts.get(str(r["flag"]), 0) + 1
    print(f"[DONE] {len(report)}종 → {out_path}  판정: {counts}")


if __name__ == "__main__":
    main()
