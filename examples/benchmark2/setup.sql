-- One-time setup for the held-out benchmark, after examples/validation/setup.sql.
-- Run as the SNOWGATE_VAL role. Sorting 600M lineitem rows took a few minutes on SMALL.
use warehouse snowgate_val_s;
create schema if not exists snowgate_val.raw2;
create table if not exists snowgate_val.raw2.orders as
select * from snowflake_sample_data.tpch_sf100.orders order by o_orderdate;
create table if not exists snowgate_val.raw2.lineitem as
select * from snowflake_sample_data.tpch_sf100.lineitem order by l_shipdate;
