-- "When did this site first see this alert?" (the Live map's service alerts) scanned every
-- stored alert once per alert on show: LTD's alerts are stored whole with each fetch, so the
-- table grows by a few thousand rows a day. With this index the first fetch that carried an
-- alert is read straight off it.
CREATE INDEX IF NOT EXISTS alert_alert_id_idx ON rt.alert (alert_id, fetch_id);
