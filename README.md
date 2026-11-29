# 오늘 마트 와인 얼마? — 데이터 수집 배치

앱인토스 미니앱 '오늘 마트 와인 얼마?'의 백엔드 배치 저장소.
네이버 블로그에서 마트·편의점 와인 행사 정보를 수집해 검증한 뒤 Supabase에 적재한다.
매일 07:00 KST에 GitHub Actions로 자동 실행된다.

## 구성

- `run_daily_sync.py` — 실행 진입점 (`--dry-run`: 키 없이 데모 파이프라인 검증)
- `wine_deal_pipeline.py` — 수집·검증 파이프라인
- `supabase_client.py` — Supabase 적재 클라이언트
- `seed_price_check.py` — 시드 가격 실측 대조 (네이버 쇼핑 API)
- `supabase/` — DB 스키마와 마스터 와인 시드 (121종, 비비노 평점 포함)
- `.github/workflows/daily_wine_sync.yml` — 매일 실행 워크플로

## 시작 순서

1. Supabase 새 프로젝트 생성 → SQL Editor에서 아래 순서로 실행
   1. `supabase/supabase_schema_v2.sql`
   2. `supabase/supabase_schema_v3_features.sql`
   3. `supabase/seed_wines.sql` (마스터 시드 — 비어 있으면 배치가 중단됨)
2. 이 저장소 Settings → Secrets and variables → Actions에 5개 등록
   - `NAVER_CLIENT_ID`, `NAVER_CLIENT_SECRET` (네이버 개발자센터)
   - `OPENAI_API_KEY`
   - `SUPABASE_URL`, `SUPABASE_SERVICE_KEY` (service key는 Secrets에만)
3. Actions 탭 → Daily Wine Deal Sync → Run workflow
   - `dry_run` 체크로 먼저 스모크 테스트 → 체크 해제하고 재실행해 실제 적재 확인
