-- Payer side of the 1,000-scenario simulation corpus (see provider/sql/45_corpus.sql for pathways).
-- Members MER-00501100..00502099 are ACTIVE; MER-00509000..00509999 are TERMED, so scenarios on the
-- INELIGIBLE pathway (provider assigns them a 509xxx member id) fail eligibility. No cross-account
-- data is needed: both sides derive ids from the scenario sequence.
USE ROLE <% PA_ADMIN_ROLE %>;
USE WAREHOUSE <% PA_WH %>;
USE SCHEMA <% PA_DB %>.UM;

DELETE FROM MEMBER WHERE MEMBER_ID BETWEEN 'MER-00501100' AND 'MER-00509999';
INSERT INTO MEMBER (MEMBER_ID, PLAN_NAME, LOB, COVERAGE_START, COVERAGE_END, STATUS)
WITH g AS (SELECT SEQ4() AS K FROM TABLE(GENERATOR(ROWCOUNT => 1000)))
SELECT 'MER-' || LPAD(TO_VARCHAR(501100 + K), 8, '0'), 'Meridian MA PPO',
       IFF(MOD(ABS(HASH(K,'lob')), 10) < 7, 'Medicare Advantage', 'Commercial'),
       '2026-01-01'::DATE, '2026-12-31'::DATE, 'ACTIVE' FROM g
UNION ALL
SELECT 'MER-' || LPAD(TO_VARCHAR(509000 + K), 8, '0'), 'Meridian MA PPO',
       IFF(MOD(ABS(HASH(K,'lob')), 10) < 7, 'Medicare Advantage', 'Commercial'),
       '2026-01-01'::DATE, DATEADD(day, -(10 + MOD(K, 60)), '2026-10-01'::DATE), 'TERMED' FROM g;

-- Non-gold-card ordering providers used by the corpus (standard nurse review)
MERGE INTO PROVIDER_CONTRACT t USING (SELECT * FROM VALUES
  ('1902837465','Dr. N. Okafor','Lakeside Health ACO',FALSE,0.81,'Upside only'),
  ('1356790284','Dr. S. Brandt','Lakeside Health ACO',FALSE,0.84,'Upside only'),
  ('1648203957','Dr. T. Vega','Lakeside Health ACO',FALSE,0.83,'Upside+Downside'))
  s (NPI, PROVIDER_NAME, CONTRACT, GOLD_CARD, APPROVAL_RATE_12M, VBC_TIER)
ON t.NPI = s.NPI WHEN NOT MATCHED THEN INSERT VALUES (s.NPI, s.PROVIDER_NAME, s.CONTRACT, s.GOLD_CARD, s.APPROVAL_RATE_12M, s.VBC_TIER);
