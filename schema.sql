-- Supabase SQL Editor에서 한 번 실행
create table if not exists disclosures (
  rcept_no text primary key, rcept_dt text, corp_code text, corp_name text,
  stock_code text, corp_cls text, report_nm text, category text, saved_at text
);
create index if not exists disclosures_rcept_dt on disclosures (rcept_dt);
create table if not exists runs (
  id bigint generated always as identity primary key,
  started_at text, ok int, saved int, error text
);
create index if not exists runs_started_at on runs (started_at);
create table if not exists alerts (key text primary key, sent_at double precision);
-- 매매 기록 (trader.py). mode = mock(모의) / real(실전), 같은 공시를 두 계좌가 따로 삼
create table if not exists trades (
  mode text not null default 'mock', rcept_no text, stock_code text, corp_name text, qty int,
  buy_date text, buy_odno text, sell_date text, sell_odno text,
  buy_price double precision, sell_price double precision, sell_qty int,
  primary key (rcept_no, mode)
);
-- 화면용 계좌 잔고 (trader.save_cash). id 1 = 모의, 2 = 실전
create table if not exists account (
  id int primary key, cash bigint, total bigint, updated_at text
);

-- anon 키로는 못 읽게. 봇은 secret 키라 상관없음
alter table disclosures enable row level security;
alter table runs enable row level security;
alter table alerts enable row level security;
alter table trades enable row level security;
alter table account enable row level security;
