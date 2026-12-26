-- A live slot is reserved by a pending offer and retained through acceptance.
SELECT count(*) AS duplicate_accepted_orders FROM (
 SELECT order_id FROM offers WHERE accepted_at IS NOT NULL GROUP BY order_id HAVING count(*)>1
) d;
SELECT count(*) AS capacity_violations FROM (
 SELECT rider_id FROM offers WHERE state IN ('ACCEPTED','PENDING')
 GROUP BY rider_id HAVING count(*)>max(capacity)
) d;
SELECT count(*) AS assignment_mismatches FROM orders o
 WHERE rider_id IS NOT NULL AND NOT EXISTS(
  SELECT 1 FROM offers f WHERE f.order_id=o.id AND f.rider_id=o.rider_id AND f.accepted_at IS NOT NULL
 );
SELECT count(*) AS pending_without_job FROM offers f WHERE state='PENDING'
 AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.order_id=f.order_id);
SELECT count(*) AS late_acceptances FROM offers WHERE accepted_at>expires_at;
SELECT state,count(*) FROM offers GROUP BY state;
SELECT status,count(*) FROM orders GROUP BY status;
WITH deliveries AS (SELECT id, rider_id, assigned_at, updated_at FROM orders WHERE status='DELIVERED'),
events AS (SELECT rider_id,assigned_at t,1 n FROM deliveries UNION ALL SELECT rider_id,updated_at,-1 FROM deliveries),
levels AS (SELECT rider_id,sum(n) OVER (PARTITION BY rider_id ORDER BY t,n) AS active FROM events)
SELECT max(active) AS peak_orders_per_rider,count(*) FILTER (WHERE active>capacity) AS historical_violations FROM levels JOIN users ON users.id=rider_id;
WITH latency AS (select o.id,extract(epoch from min(f.created_at)-o.ready_at) delay from orders o join offers f on f.order_id=o.id where o.status='DELIVERED' group by o.id)
select count(*),round(avg(delay),3) avg_first_offer_seconds,percentile_cont(.95) within group(order by delay) p95_first_offer_seconds,max(delay) max_first_offer_seconds from latency;
