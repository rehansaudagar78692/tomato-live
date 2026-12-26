"""Initial schema. Each live offer occupies a physical slot on one rider."""

from alembic import op

revision = "001"
down_revision = None

DDL = """
CREATE TABLE users (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 role text NOT NULL CHECK(role IN ('customer','restaurant','rider','admin')),
 login text UNIQUE, password text, lat float8, lng float8,
 capacity int NOT NULL DEFAULT 1 CHECK(capacity BETWEEN 1 AND 10),
 UNIQUE(id,capacity)
);
CREATE TABLE refresh_tokens(
 digest text PRIMARY KEY, owner uuid REFERENCES users, expires timestamptz NOT NULL
);
CREATE TABLE orders (
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
 customer_id uuid NOT NULL REFERENCES users, restaurant_id uuid NOT NULL REFERENCES users,
 lat float8 NOT NULL,lng float8 NOT NULL, address text NOT NULL,
 items jsonb NOT NULL,total bigint NOT NULL CHECK(total>0),
 paid boolean DEFAULT false NOT NULL,
 status text NOT NULL DEFAULT 'PLACED' CHECK(status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
 rider_id uuid REFERENCES users, created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(), ready_at timestamptz,
 assigned_at timestamptz,
 CHECK(status IN ('PLACED','CANCELLED') OR paid),
 CHECK(status NOT IN ('PICKED_UP','DELIVERED') OR rider_id IS NOT NULL)
);
CREATE INDEX owner_orders ON orders(customer_id,created_at);
CREATE INDEX kitchen_orders ON orders(restaurant_id,status);
CREATE INDEX route_orders ON orders(rider_id,status);
CREATE INDEX ready_orders ON orders(status,ready_at);
CREATE TABLE idempotency_keys(
 owner uuid REFERENCES users, key text, digest text NOT NULL, response jsonb,
 PRIMARY KEY(owner,key)
);
CREATE TABLE payments(
 event_id text PRIMARY KEY, order_id uuid NOT NULL UNIQUE REFERENCES orders,
 amount bigint NOT NULL CHECK(amount>0), paid_at timestamptz DEFAULT now()
);
CREATE TABLE offers(
 id uuid PRIMARY KEY DEFAULT gen_random_uuid(), order_id uuid NOT NULL REFERENCES orders,
 rider_id uuid NOT NULL, capacity int NOT NULL, slot int NOT NULL CHECK(slot BETWEEN 1 AND capacity),
 FOREIGN KEY(rider_id,capacity) REFERENCES users(id,capacity),
 state text NOT NULL DEFAULT 'PENDING' CHECK(state IN ('PENDING','ACCEPTED','REJECTED','CANCELLED','EXPIRED','COMPLETED')),
 distance_m float8 NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 expires_at timestamptz NOT NULL, accepted_at timestamptz
);
CREATE UNIQUE INDEX one_live_offer ON offers(order_id) WHERE state IN ('PENDING','ACCEPTED');
CREATE UNIQUE INDEX one_live_slot ON offers(rider_id,slot) WHERE state IN ('PENDING','ACCEPTED');
CREATE INDEX inbox ON offers(rider_id,state,expires_at);
CREATE INDEX attempts ON offers(order_id,created_at);
CREATE TABLE jobs(
 order_id uuid PRIMARY KEY REFERENCES orders,
 due timestamptz NOT NULL DEFAULT now(),attempt int NOT NULL DEFAULT 0
);
CREATE INDEX scheduled ON jobs(due);
CREATE TABLE history(
 seq bigserial PRIMARY KEY, order_id uuid NOT NULL REFERENCES orders,
 kind text NOT NULL,status text NOT NULL, at timestamptz NOT NULL DEFAULT clock_timestamp(),
 sent boolean NOT NULL DEFAULT false
);
CREATE INDEX unpublished ON history(seq) WHERE NOT sent;
CREATE INDEX timeline ON history(order_id,seq);
CREATE TABLE locations(rider_id uuid PRIMARY KEY REFERENCES users, point jsonb NOT NULL);
CREATE TABLE delays(order_id uuid PRIMARY KEY REFERENCES orders,reason text NOT NULL, recorded_at timestamptz DEFAULT now());
"""


def upgrade():
    for statement in DDL.strip().rstrip(";").split(";"):
        op.execute(statement)


def downgrade():
    op.execute(
        "DROP TABLE delays,locations,history,jobs,offers,payments,idempotency_keys,orders,refresh_tokens,users"
    )
