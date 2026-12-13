-- One-time setup for the snowgate validation run. Run as ACCOUNTADMIN in a trial account.
-- Use "Run All" (Ctrl+Shift+Enter): Ctrl+Enter runs only the statement under the cursor.
-- Cost: building RAW.ORDERS reads 15M sample rows once on an XSMALL warehouse.
create database if not exists snowflake_sample_data from share sfc_samples.sample_data;

create warehouse if not exists snowgate_val_xs warehouse_size = xsmall
  auto_suspend = 60 auto_resume = true initially_suspended = true;
create warehouse if not exists snowgate_val_s warehouse_size = small
  auto_suspend = 60 auto_resume = true initially_suspended = true;

create database if not exists snowgate_val;
create schema if not exists snowgate_val.raw;
create schema if not exists snowgate_val.base;
create schema if not exists snowgate_val.pr;

-- Sorted by date so micro-partitions prune on order_date, like a real load-ordered table.
use warehouse snowgate_val_xs;
create table if not exists snowgate_val.raw.orders as
select * from snowflake_sample_data.tpch_sf10.orders order by o_orderdate;

create role if not exists snowgate_val;
grant usage on warehouse snowgate_val_xs to role snowgate_val;
grant usage on warehouse snowgate_val_s to role snowgate_val;
grant all on database snowgate_val to role snowgate_val;
grant all on all schemas in database snowgate_val to role snowgate_val;
grant select on all tables in schema snowgate_val.raw to role snowgate_val;
grant imported privileges on database snowflake to role snowgate_val;

-- A key-only service user for the validation script. Generate the key pair as in
-- docs/snowflake-setup.md and paste the public key without its header lines.
-- (Granting the role to your own login by looking up the current user name fails when
-- that name is stored in lowercase, as trial sign-ups do: it resolves to uppercase.)
create user if not exists snowgate_svc
  type = service
  default_role = snowgate_val
  default_warehouse = snowgate_val_xs
  rsa_public_key = '<public key>';
grant role snowgate_val to user snowgate_svc;
select count(*) as orders from snowgate_val.raw.orders;  -- expect 15000000
