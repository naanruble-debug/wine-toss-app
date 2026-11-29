"""
Supabase REST API(PostgREST) 연동 모듈 (v2 개정)

v1 대비 고친 것:
  1. Upsert 페이로드에서 is_active를 뺐다.
     → v1은 매일 동기화 때마다 is_active=true를 덮어써서, 유저 신고 3회로 숨긴 행사를
       다음 날 자동으로 되살렸다. 이제 신규 insert는 DB 기본값(true), 갱신은 기존 값을 유지한다.
  2. updated_at을 갱신 시에도 명시적으로 찍는다 (v1은 insert 때만 기본값이 들어갔다).
  3. 배치 검증 + 청크 전송: 한 행의 타입 오류로 배치 전체가 죽지 않게,
     보내기 전에 행을 검증하고 100건씩 나눠 보낸다. 잘못된 행은 사유와 함께 건너뛴다.
  4. 가격 스냅샷(wine_deal_snapshots) 적재: v1의 Upsert는 과거 가격을 덮어써서
     '역대 최저가' 판정 근거가 사라졌다. 일별 스냅샷을 남겨 가격 이력을 보존한다.
  5. 만료 처리에 '종료일 미상 + 관측 14일 경과' 케이스 추가.

필수 환경변수: SUPABASE_URL, SUPABASE_SERVICE_KEY (Service Role — 서버/배치 전용.
프론트엔드에는 절대 넣지 말 것. 프론트는 anon key + RLS로만 읽는다.)
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

ALLOWED_MARTS = {
    "이마트", "트레이더스", "코스트코", "롯데마트", "홈플러스",
    "CU", "GS25", "세븐일레븐", "이마트24",
}
CHUNK_SIZE = 100


def _is_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


class SupabaseWineClient:
    def __init__(self, url: str | None = None, service_key: str | None = None) -> None:
        self.base_url = (url or os.environ["SUPABASE_URL"]).rstrip("/")
        self.service_key = service_key or os.environ["SUPABASE_SERVICE_KEY"]

    def _request(
        self,
        path: str,
        method: str = "GET",
        payload: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        headers = {
            "apikey": self.service_key,
            "Authorization": f"Bearer {self.service_key}",
            "Content-Type": "application/json",
        }
        if extra_headers:
            headers.update(extra_headers)

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{self.base_url}/rest/v1/{path.lstrip('/')}",
            data=data,
            headers=headers,
            method=method,
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None

    # ------------------------------------------------------------------
    def fetch_wine_masters(self) -> list[dict[str, Any]]:
        """wines 마스터 전체 조회 (PostgREST 기본 상한 1,000행까지 페이지네이션)."""
        rows: list[dict[str, Any]] = []
        offset = 0
        page = 1000
        while True:
            batch = self._request(
                "wines?select=id,name_ko,name_en,wine_type,avg_retail_price"
                f"&order=name_ko&limit={page}&offset={offset}"
            ) or []
            rows.extend(batch)
            if len(batch) < page:
                return rows
            offset += page

    # ------------------------------------------------------------------
    @staticmethod
    def validate_deal_row(row: dict[str, Any]) -> str | None:
        """전송 전 행 검증. 문제 있으면 사유 문자열, 없으면 None."""
        if row.get("mart_name") not in ALLOWED_MARTS:
            return f"mart_name 허용 외: {row.get('mart_name')!r}"
        if not str(row.get("wine_name_ko", "")).strip():
            return "wine_name_ko 비어 있음"
        price = row.get("sale_price")
        if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
            return f"sale_price 형식 오류: {price!r}"
        wine_id = row.get("wine_id")
        if wine_id is not None and not _is_uuid(wine_id):
            return f"wine_id가 uuid가 아님: {wine_id!r} (샘플 마스터 id가 섞였는지 확인)"
        return None

    def upsert_verified_deals(self, deals: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """(mart_name, wine_name_ko) 기준 Upsert. is_active는 보내지 않는다(위 1번 참조)."""
        now_iso = datetime.now(timezone.utc).isoformat()
        clean: list[dict[str, Any]] = []
        for row in deals:
            reason = self.validate_deal_row(row)
            if reason:
                print(f"[SKIP] {reason} :: {row.get('wine_name_ko')}")
                continue
            payload_row = {k: v for k, v in row.items() if k != "is_active"}
            payload_row["updated_at"] = now_iso
            clean.append(payload_row)

        saved: list[dict[str, Any]] = []
        for i in range(0, len(clean), CHUNK_SIZE):
            chunk = clean[i : i + CHUNK_SIZE]
            result = self._request(
                "wine_deals?on_conflict=mart_name,wine_name_ko",
                method="POST",
                payload=chunk,
                extra_headers={"Prefer": "resolution=merge-duplicates,return=representation"},
            )
            if result:
                saved.extend(result)
        return saved

    # ------------------------------------------------------------------
    def insert_price_snapshots(self, deals: list[dict[str, Any]], snapshot_date: str | None = None) -> Any:
        """일별 가격 스냅샷 적재 (같은 날짜·중복은 무시). '역대 최저가' 판정의 원본 데이터."""
        day = snapshot_date or date.today().isoformat()
        rows = [
            {
                "snapshot_date": day,
                "mart_name": d["mart_name"],
                "wine_name_ko": d["wine_name_ko"],
                "wine_id": d.get("wine_id") if _is_uuid(d.get("wine_id")) else None,
                "sale_price": d["sale_price"],
                "is_verified": bool(d.get("is_verified")),
            }
            for d in deals
            if d.get("mart_name") in ALLOWED_MARTS and isinstance(d.get("sale_price"), int)
        ]
        if not rows:
            return []
        return self._request(
            "wine_deal_snapshots?on_conflict=snapshot_date,mart_name,wine_name_ko",
            method="POST",
            payload=rows,
            extra_headers={"Prefer": "resolution=ignore-duplicates"},
        )

    # ------------------------------------------------------------------
    def deactivate_expired_deals(self, today_str: str | None = None) -> None:
        """① valid_until 경과 ② 종료일 미상인데 관측일이 14일 지난 행사 비활성화."""
        today = datetime.strptime(today_str, "%Y-%m-%d").date() if today_str else date.today()

        query = urllib.parse.urlencode({"valid_until": f"lt.{today.isoformat()}", "is_active": "eq.true"})
        self._request(f"wine_deals?{query}", method="PATCH", payload={"is_active": False})

        stale_cutoff = (today - timedelta(days=14)).isoformat()
        query2 = urllib.parse.urlencode(
            {"valid_until": "is.null", "observed_date": f"lt.{stale_cutoff}", "is_active": "eq.true"}
        )
        self._request(f"wine_deals?{query2}", method="PATCH", payload={"is_active": False})

    # ------------------------------------------------------------------
    def cleanup_invalid_deals(self, is_generic_name) -> dict[str, int]:
        """이미 적재된 활성 행사 중 표시 규칙을 어긴 행을 정리한다 (자기치유 스윕).

        ① 특정 상품명이 아닌 이름(수식어·품목명, 예: '가성비 화이트와인') → 비활성화
        ② 정상가가 저장돼 있는데 판매가 >= 정상가 → 정상가·할인율을 비우고
           가격 충돌 + 검증 보류로 표시 (앱에 역전된 취소선 가격이 뜨는 것 방지)
        is_generic_name: wine_deal_pipeline.is_generic_wine_name 주입.
        """
        rows = self._request(
            "wine_deals?select=id,wine_name_ko,sale_price,normal_price_est&is_active=eq.true"
        ) or []
        deactivated = 0
        price_fixed = 0
        for row in rows:
            if is_generic_name(str(row.get("wine_name_ko", ""))):
                self._request(
                    f"wine_deals?id=eq.{row['id']}", method="PATCH", payload={"is_active": False}
                )
                deactivated += 1
                continue
            normal = row.get("normal_price_est")
            sale = row.get("sale_price")
            if isinstance(normal, int) and isinstance(sale, int) and sale >= normal:
                self._request(
                    f"wine_deals?id=eq.{row['id']}",
                    method="PATCH",
                    payload={
                        "normal_price_est": None,
                        "discount_rate": None,
                        "price_conflict": True,
                        "is_verified": False,
                    },
                )
                price_fixed += 1
        return {"deactivated": deactivated, "price_fixed": price_fixed}
