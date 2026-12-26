# Exercise a delivery

Use an isolated evaluation stack with one rider. The following Bash example needs curl, jq and Docker Compose. Run it from the project directory. Every authorization header contains the token returned by the actor hook.

```bash
set -eu
api=http://localhost:8000/api
post() {
  curl -fsS -H 'Content-Type: application/json' -H "Authorization: Bearer $1" \
    -X POST "$api/$2" -d "$3"
}
actors=$(curl -fsS -H 'Content-Type: application/json' -X POST "$api/eval/actors" \
  -d '{"riders":1,"restaurants":1,"customers":1,"near":{"lat":28.6139,"lng":77.209},"rider_capacity":2}')
customer=$(jq -r '.customers[0].token' <<<"$actors")
restaurant=$(jq -r '.restaurants[0].token' <<<"$actors")
shop=$(jq -r '.restaurants[0].id' <<<"$actors")
rider=$(jq -r '.riders[0].token' <<<"$actors")
rid=$(jq -r '.riders[0].id' <<<"$actors")
body=$(jq -nc --arg r "$shop" '{restaurant_id:$r,items:[{name:"Lunch",quantity:1,unit_price:12900}],delivery_location:{lat:28.62,lng:77.22}}')
order=$(curl -fsS -H 'Content-Type: application/json' -H "Authorization: Bearer $customer" \
  -H "Idempotency-Key: lunch-$shop" -X POST "$api/orders" -d "$body")
oid=$(jq -r '.id' <<<"$order")
docker compose exec -T api python scripts/sign_webhook.py "$oid" 12900
post "$restaurant" "orders/$oid/status" '{"status":"ACCEPTED"}'
post "$rider" "riders/$rid/location" '{"lat":28.6139,"lng":77.209}'
post "$restaurant" "orders/$oid/status" '{"status":"READY"}'
for attempt in {1..15}; do
  offer=$(curl -fsS -H "Authorization: Bearer $rider" "$api/riders/$rid/offers" | jq -r '.offers[0].offer_id // empty')
  if [ -n "$offer" ]; then break; fi
  sleep 1
done
test -n "$offer"
post "$rider" "riders/$rid/offers/$offer/accept" '{}'
curl -NsS -H "Authorization: Bearer $customer" "$api/orders/$oid/track" &
stream=$!
sleep 1
post "$rider" "orders/$oid/status" '{"status":"PICKED_UP"}'
post "$rider" "riders/$rid/location" '{"lat":28.618,"lng":77.216,"speed":6}'
post "$customer" support/ask "$(jq -nc --arg id "$oid" '{order_id:$id,question:"Where is my order?"}')"
sleep 1
post "$rider" "orders/$oid/status" '{"status":"DELIVERED"}'
wait "$stream"
curl -fsS -H "Authorization: Bearer $customer" "$api/orders/$oid"
```

## Contract notes

- POST /api/auth/register and /api/auth/login accept login and password. Public registration creates customers. Refresh with POST /api/auth/refresh and the returned refresh_token. GET /api/auth/me checks the bearer.
- POST /api/orders requires restaurant_id, at least one item, delivery_location and a nonempty Idempotency-Key. delivery_address is optional. An identical retry returns the original 201 snapshot. GET /api/orders/{id} reads current state.
- POST /api/payments/webhook accepts the exact UTF-8 body used to compute the signature. Use the integer timestamp, a dot, and the unmodified bytes as HMAC-SHA256 input. Set X-Signature to t=seconds,v1=lowercase_hex. Timestamp tolerance is 300 seconds. Invalid signatures yield 401, replays 409 and amount mismatches 422.
- POST /api/riders/{id}/location accepts lat and lng, optional speed in m/s, heading in degrees and Unix timestamp in seconds. Out-of-order samples return updated=false. The initial synthetic ping expires after 60 seconds.
- GET /api/riders/{id}/offers lists pending offers with their UTC deadlines. Append /{offerId}/accept or /{offerId}/reject and POST with the same rider token. No body is needed.
- GET /api/orders/{id}/track uses a bearer header. Use fetch streaming or curl -N. The connected event contains the snapshot. Later events include payment_succeeded, order_status, rider_assigned, rider_location, eta_updated, delivered and cancelled. Clients may send Last-Event-ID with a previously received sequence. GPS resumes with the newest reading. Reauthenticate when the JWT expires.
- GET /api/admin/delay-analytics groups the latest support classification for each queried order. GET /api/admin/surge-zones returns zones with outstanding demand.
- Errors include error.code, error.message, error.details and error.request_id. Rate limits use fixed minute windows, return 429 and include Retry-After.
