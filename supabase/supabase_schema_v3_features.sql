-- ============================================================================
-- 기능 애드온 v3 — supabase_schema_v2.sql 적용 뒤에 이어서 실행
--  ① wine_deal_stats_90d 뷰: '90일 최저가' 배지 판정 (FEATURES_v3.md ②)
--  ② receipt_evidence 테이블 + 비공개 버킷: 영수증 제보 인증 (FEATURES_v3.md ③)
-- ============================================================================

-- ---------------------------------------------------------------------------
-- ① 90일 가격 통계 뷰 (마트+와인 단위)
--    배지 규칙: 스냅샷 14일 이상 + 현재가가 윈도우 최저가 + 검증된 행사
--    (판정은 프론트/판독기가 이 뷰와 wine_deals를 조인해 수행)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE VIEW public.wine_deal_stats_90d AS
SELECT
  mart_name,
  wine_name_ko,
  min(sale_price)                                   AS min_price_90d,
  count(DISTINCT snapshot_date)                     AS snapshot_days_90d,
  min(snapshot_date)                                AS window_start,
  max(snapshot_date)                                AS last_snapshot_date
FROM public.wine_deal_snapshots
WHERE snapshot_date >= CURRENT_DATE - INTERVAL '90 days'
GROUP BY mart_name, wine_name_ko;

COMMENT ON VIEW public.wine_deal_stats_90d IS
  '배지 규칙: snapshot_days_90d >= 14 AND wine_deals.sale_price = min_price_90d AND is_verified';

-- 뷰는 베이스 테이블의 RLS를 따르지 않으므로, 공개 읽기가 필요하면
-- snapshots에 공개 SELECT 정책을 추가하는 대신 이 뷰 소유자 권한으로 동작함을 확인하고
-- anon에는 뷰 SELECT만 허용한다. (스냅샷 원본 자체는 계속 service 전용)
GRANT SELECT ON public.wine_deal_stats_90d TO anon, authenticated;

-- ---------------------------------------------------------------------------
-- ② 영수증 제보 증거 (receipt_evidence)
--    원본 이미지는 비공개 버킷에 두고, OCR 후 7일 내 삭제하는 전제의 설계.
--    테이블에는 추출 필드 + 이미지 해시만 장기 보관한다.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.receipt_evidence (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  deal_id uuid REFERENCES public.wine_deals(id) ON DELETE SET NULL,
  reporter_key text NOT NULL,
  mart_name text NOT NULL,
  wine_name_ko text NOT NULL DEFAULT '',
  claimed_price integer NOT NULL CHECK (claimed_price > 0),
  ocr_price integer,
  ocr_mart_name text,
  ocr_receipt_date date,
  image_hash text NOT NULL,
  image_path text,              -- 삭제 후에는 NULL로 비운다
  status text NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'verified', 'rejected')),
  created_at timestamptz NOT NULL DEFAULT now(),
  image_deleted_at timestamptz,
  CONSTRAINT uq_receipt_image_hash UNIQUE (image_hash)
);

CREATE INDEX IF NOT EXISTS idx_receipt_status ON public.receipt_evidence (status, created_at);

ALTER TABLE public.receipt_evidence ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "receipt_evidence_service_only" ON public.receipt_evidence;
CREATE POLICY "receipt_evidence_service_only" ON public.receipt_evidence
  FOR ALL USING (auth.role() = 'service_role');

-- 비공개 버킷 (프론트 직접 접근 없음 — Edge Function의 service role만 업로드/조회)
INSERT INTO storage.buckets (id, name, public)
VALUES ('receipt-evidence', 'receipt-evidence', false)
ON CONFLICT (id) DO NOTHING;

-- 보관 만료 확인용 조회 (삭제 작업은 Edge Function/크론에서 수행):
--   SELECT id, image_path FROM public.receipt_evidence
--   WHERE image_path IS NOT NULL AND created_at < now() - INTERVAL '7 days';
