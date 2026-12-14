# Raw Market Data Partitions

Before starting a recorded market-data feed, provision the current UTC month
and the next UTC month. Repeat before each month boundary. Use an administrative
database connection, not the feed writer's role.

In an administrative transaction, call
`pmrp.storage.raw_partitions.provision_raw_exchange_month(connection, month=...)`
with a `datetime.date` for the first day of each month. Commit before starting
the feed. The helper is safe to run repeatedly for the same provisioned month.
Verify that the monthly children are attached to `pmrp_raw.exchange_records`
and that the writer can insert into the parent.

The feed commits each raw frame before parsing it. If capture fails, do not
reuse that connection or its order book. Start a new connection and subscription
and wait for the new book snapshot before resuming paper decisions. Keep
partition creation out of the ingestion transaction.
