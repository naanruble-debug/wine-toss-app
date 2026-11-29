-- ============================================================================
-- 앱인토스 '오늘 마트 와인 얼마?' Supabase 스키마 v2 (v1 교차검증 후 개정)
--
-- v1 대비 변경:
--  1. wines.name_ko에 UNIQUE 추가 → 시드 INSERT의 ON CONFLICT가 실제로 동작하게
--     (v1은 충돌 대상이 없어 재실행마다 시드가 중복 적재됐다)
--  2. wine_deals에 price_conflict 컬럼 추가 (가격 충돌 시 검증 보류 표시)
--  3. updated_at 자동 갱신 트리거 추가
--  4. wine_deal_snapshots 테이블 신설 — Upsert가 과거 가격을 덮어쓰는 문제 해결,
--     '역대 최저가' 판정과 가격 추이의 원본 데이터
--  5. 제보를 deal_reports(제보자 단위 중복 방지)로 분리하고 RPC를 교체 —
--     v1은 익명 누구나 RPC 3회 호출로 아무 행사나 내릴 수 있었다
--  6. user_alerts 구독 RPC 신설 — v1 정책(service_role 전용)만으로는
--     anon key 프론트에서 구독 자체가 불가능했다
--  7. vivino_rating은 라이선스 확인 전까지 '표시 금지' 주석 명시
--
-- 적용: 새 프로젝트면 이 파일 전체를 SQL Editor에서 실행.
--       기존 v1 적용 상태면 1·2·4·5·6 항목만 골라 실행해도 된다.
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. 와인 마스터 사전 (wines)
CREATE TABLE IF NOT EXISTS public.wines (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name_ko text NOT NULL,
  name_en text NOT NULL DEFAULT '',
  country text NOT NULL DEFAULT '',
  grape text NOT NULL DEFAULT '',
  wine_type text NOT NULL CHECK (wine_type IN ('red', 'white', 'sparkling', 'rose')),
  sweetness smallint NOT NULL DEFAULT 1 CHECK (sweetness BETWEEN 1 AND 5),
  body smallint NOT NULL DEFAULT 3 CHECK (body BETWEEN 1 AND 5),
  avg_retail_price integer NOT NULL CHECK (avg_retail_price > 0),
  -- 비비노 평점: LEE 결정(2026-11-29)으로 표시 사용. 라이선스 문제는 발생 시 대응한다.
  vivino_rating numeric(2,1),
  pairing_tags text[] NOT NULL DEFAULT '{}',
  alt_recommendation text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_wines_name_ko UNIQUE (name_ko)
);

CREATE INDEX IF NOT EXISTS idx_wines_name_ko ON public.wines (name_ko);

-- 2. 실시간/월간 마트 행사 정보 (wine_deals)
CREATE TABLE IF NOT EXISTS public.wine_deals (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  wine_id uuid REFERENCES public.wines(id) ON DELETE SET NULL,
  mart_name text NOT NULL CHECK (
    mart_name IN ('이마트', '트레이더스', '코스트코', '롯데마트', '홈플러스', 'CU', 'GS25', '세븐일레븐', '이마트24')
  ),
  wine_name_ko text NOT NULL,
  wine_name_en text NOT NULL DEFAULT '',
  sale_price integer NOT NULL CHECK (sale_price > 0),
  normal_price_est integer,
  discount_rate integer,
  deal_type text NOT NULL DEFAULT '정기할인',
  observed_date date NOT NULL DEFAULT CURRENT_DATE,
  valid_until date,
  is_verified boolean NOT NULL DEFAULT false,
  detection_count integer NOT NULL DEFAULT 1,
  price_conflict boolean NOT NULL DEFAULT false,
  report_count integer NOT NULL DEFAULT 0,
  is_active boolean NOT NULL DEFAULT true,
  updated_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_mart_wine UNIQUE (mart_name, wine_name_ko)
);

CREATE INDEX IF NOT EXISTS idx_wine_deals_active ON public.wine_deals (is_active, mart_name, sale_price);

-- updated_at 자동 갱신
CREATE OR REPLACE FUNCTION public.touch_updated_at()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
  NEW.updated_at = now();
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_wine_deals_touch ON public.wine_deals;
CREATE TRIGGER trg_wine_deals_touch
  BEFORE UPDATE ON public.wine_deals
  FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();

-- 3. 일별 가격 스냅샷 (이력 보존 — Upsert가 덮어쓰기 전에 남긴다)
CREATE TABLE IF NOT EXISTS public.wine_deal_snapshots (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  snapshot_date date NOT NULL,
  mart_name text NOT NULL,
  wine_name_ko text NOT NULL,
  wine_id uuid REFERENCES public.wines(id) ON DELETE SET NULL,
  sale_price integer NOT NULL CHECK (sale_price > 0),
  is_verified boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_snapshot UNIQUE (snapshot_date, mart_name, wine_name_ko)
);

CREATE INDEX IF NOT EXISTS idx_snapshots_wine ON public.wine_deal_snapshots (wine_name_ko, snapshot_date DESC);

-- 4. 기능성 알림 구독 (user_alerts)
CREATE TABLE IF NOT EXISTS public.user_alerts (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_key text NOT NULL,
  target_marts text[] NOT NULL DEFAULT '{}',
  max_price integer NOT NULL DEFAULT 30000 CHECK (max_price > 0),
  wine_type text NOT NULL DEFAULT 'all' CHECK (wine_type IN ('all', 'red', 'white', 'sparkling', 'rose')),
  is_enabled boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_user_alert UNIQUE (user_key)
);

-- 5. 제보 (제보자 단위 중복 방지)
CREATE TABLE IF NOT EXISTS public.deal_reports (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  deal_id uuid NOT NULL REFERENCES public.wine_deals(id) ON DELETE CASCADE,
  reporter_key text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  CONSTRAINT uq_deal_reporter UNIQUE (deal_id, reporter_key)
);

-- 제보 RPC v2: 같은 reporter_key는 1회만 셈. 서로 다른 3명이 제보하면 자동 숨김.
-- reporter_key는 프론트가 기기에 생성·보관하는 익명 UUID (개인정보 아님).
CREATE OR REPLACE FUNCTION public.report_wine_deal(p_deal_id uuid, p_reporter_key text)
RETURNS integer
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_count integer;
BEGIN
  IF p_reporter_key IS NULL OR length(p_reporter_key) < 8 THEN
    RAISE EXCEPTION 'reporter_key required';
  END IF;

  INSERT INTO public.deal_reports (deal_id, reporter_key)
  VALUES (p_deal_id, p_reporter_key)
  ON CONFLICT DO NOTHING;

  SELECT count(*) INTO v_count FROM public.deal_reports WHERE deal_id = p_deal_id;

  UPDATE public.wine_deals
  SET report_count = v_count,
      is_active = CASE WHEN v_count >= 3 THEN false ELSE is_active END
  WHERE id = p_deal_id;

  RETURN v_count;
END;
$$;

-- 알림 구독 RPC: 프론트(anon)는 테이블 직접 접근 없이 이 함수로만 구독/갱신한다.
CREATE OR REPLACE FUNCTION public.subscribe_alert(
  p_user_key text,
  p_target_marts text[],
  p_max_price integer,
  p_wine_type text DEFAULT 'all'
)
RETURNS uuid
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public
AS $$
DECLARE
  v_id uuid;
BEGIN
  IF p_user_key IS NULL OR length(p_user_key) < 8 THEN
    RAISE EXCEPTION 'user_key required';
  END IF;
  INSERT INTO public.user_alerts (user_key, target_marts, max_price, wine_type, is_enabled)
  VALUES (p_user_key, COALESCE(p_target_marts, '{}'), COALESCE(p_max_price, 30000), COALESCE(p_wine_type, 'all'), true)
  ON CONFLICT (user_key) DO UPDATE
    SET target_marts = EXCLUDED.target_marts,
        max_price = EXCLUDED.max_price,
        wine_type = EXCLUDED.wine_type,
        is_enabled = true
  RETURNING id INTO v_id;
  RETURN v_id;
END;
$$;

REVOKE ALL ON FUNCTION public.report_wine_deal(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.report_wine_deal(uuid, text) TO anon, authenticated;
REVOKE ALL ON FUNCTION public.subscribe_alert(text, text[], integer, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.subscribe_alert(text, text[], integer, text) TO anon, authenticated;

-- 6. Row-Level Security
ALTER TABLE public.wines ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.wine_deals ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.wine_deal_snapshots ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.user_alerts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.deal_reports ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "wines_public_read" ON public.wines;
CREATE POLICY "wines_public_read" ON public.wines
  FOR SELECT USING (true);

DROP POLICY IF EXISTS "wine_deals_public_read" ON public.wine_deals;
CREATE POLICY "wine_deals_public_read" ON public.wine_deals
  FOR SELECT USING (is_active = true);

-- 스냅샷·구독·제보 원본은 service_role(배치/운영)만 직접 접근. 프론트는 위 RPC로만 쓴다.
DROP POLICY IF EXISTS "snapshots_service_only" ON public.wine_deal_snapshots;
CREATE POLICY "snapshots_service_only" ON public.wine_deal_snapshots
  FOR ALL USING (auth.role() = 'service_role');

DROP POLICY IF EXISTS "user_alerts_service_only" ON public.user_alerts;
CREATE POLICY "user_alerts_service_only" ON public.user_alerts
  FOR ALL USING (auth.role() = 'service_role');

DROP POLICY IF EXISTS "deal_reports_service_only" ON public.deal_reports;
CREATE POLICY "deal_reports_service_only" ON public.deal_reports
  FOR ALL USING (auth.role() = 'service_role');

-- 7. 초기 시드 데이터 (name_ko UNIQUE 덕에 재실행해도 중복되지 않음)
INSERT INTO public.wines (name_ko, name_en, country, grape, wine_type, sweetness, body, avg_retail_price, vivino_rating, pairing_tags, alt_recommendation)
VALUES
  ('몬테스 알파 카베르네 소비뇽', 'Montes Alpha Cabernet Sauvignon', '칠레', 'Cabernet Sauvignon', 'red', 1, 4, 32000, 3.9, ARRAY['등심 스테이크', '양갈비 구이', '숙성 체다치즈'], '1865 셀렉티드 빈야드 카베르네 소비뇽 (24,900원대)'),
  ('1865 셀렉티드 빈야드 까베르네 소비뇽', '1865 Selected Vineyards Cabernet Sauvignon', '칠레', 'Cabernet Sauvignon', 'red', 1, 4, 35000, 4.0, ARRAY['삼겹살 구이', '불고기', '페퍼로니 피자'], '산타 리타 메달야 레알 (19,900원대)'),
  ('클라우디 베이 소비뇽 블랑', 'Cloudy Bay Sauvignon Blanc', '뉴질랜드', 'Sauvignon Blanc', 'white', 1, 2, 52000, 4.2, ARRAY['생굴·해산물 샐러드', '연어 회', '레몬 허브 치킨'], '오이스터 베이 소비뇽 블랑 (21,900원대)')
ON CONFLICT (name_ko) DO NOTHING;
