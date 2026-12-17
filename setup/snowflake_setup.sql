-- One-time Snowflake setup for the RT / Kalshi project.
--
-- Paste this whole script into a Snowsight worksheet (Projects > Worksheets > +)
-- and run it with "Run All" (the double-triangle button, or Cmd+Shift+Enter).
--
-- Before running, replace the two placeholders:
--   <PUBLIC_KEY>   the body of .keys/snowflake_rsa_key.pub, without the
--                  BEGIN/END lines. Copy it on your Mac with:
--                    grep -v "PUBLIC KEY" .keys/snowflake_rsa_key.pub | tr -d '\n' | pbcopy
--   <YOUR_USER>    the username you log in to Snowflake with
--
-- What it creates:
--   RT_WH        the smallest warehouse; sleeps after 60 idle seconds
--   RT_MONTHLY   a cap: emails at 4 credits, stops the warehouse at 5 (about $10)
--   RT_KALSHI    the database (the jobs create RAW / STAGING / MARTS inside it)
--   RT_ROLE      what the jobs are allowed to do; you get it too
--   RT_BOT       a login for the scheduled jobs, by key file only (no password)

USE ROLE ACCOUNTADMIN;

CREATE WAREHOUSE IF NOT EXISTS RT_WH
  WAREHOUSE_SIZE = XSMALL
  AUTO_SUSPEND = 60
  AUTO_RESUME = TRUE
  INITIALLY_SUSPENDED = TRUE
  COMMENT = 'RT/Kalshi project: daily load + dbt';

CREATE RESOURCE MONITOR IF NOT EXISTS RT_MONTHLY
  WITH CREDIT_QUOTA = 5
  FREQUENCY = MONTHLY
  START_TIMESTAMP = IMMEDIATELY
  TRIGGERS ON 80 PERCENT DO NOTIFY
           ON 100 PERCENT DO SUSPEND;
ALTER WAREHOUSE RT_WH SET RESOURCE_MONITOR = RT_MONTHLY;

CREATE ROLE IF NOT EXISTS RT_ROLE;
GRANT USAGE, OPERATE ON WAREHOUSE RT_WH TO ROLE RT_ROLE;

CREATE DATABASE IF NOT EXISTS RT_KALSHI COMMENT = 'Rotten Tomatoes x Kalshi project';
GRANT OWNERSHIP ON DATABASE RT_KALSHI TO ROLE RT_ROLE COPY CURRENT GRANTS;

CREATE USER IF NOT EXISTS RT_BOT
  TYPE = SERVICE
  DEFAULT_ROLE = RT_ROLE
  DEFAULT_WAREHOUSE = RT_WH
  DEFAULT_NAMESPACE = RT_KALSHI.RAW
  RSA_PUBLIC_KEY = 'MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAxlH4jFtgH7fhu2lo20CqW0RkbjZya8TpfuOZEoLaCId7M1WDKX79D/gLN2rmBYz2zMWDxFVB/3lpLLOy99VQLi5om5KHss/kit9q//9AXQTUZhDNHUalQixs9cYsnyXDdECEH+lkh/Fz/djdUfNwJ1YUJD5+3+ajLsq2mYh7KtNDaQTqkHnpiDOwJkf6d0vMwobXuHKFZQLJxh2BuZYkDs+8AOBIAwKkH3JdT7PYCW6rqqQlEpr+zXDmesLX9TIfUR/iTvjehMXF+abR1LgT1GfqpqWPKjK753uSdguoqeWdIfLHBcCmH1rIEXegdKjorCLpbmkMwAB2bZQlymBc2wIDAQAB'
  COMMENT = 'GitHub Actions jobs for the RT/Kalshi project';
GRANT ROLE RT_ROLE TO USER RT_BOT;

-- so you can query everything from Snowsight
GRANT ROLE RT_ROLE TO USER pbakkark;

-- the account identifier the jobs need (copy the value into GitHub as SNOWFLAKE_ACCOUNT)
SELECT CURRENT_ORGANIZATION_NAME() || '-' || CURRENT_ACCOUNT_NAME() AS snowflake_account;
