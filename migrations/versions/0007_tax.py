"""Sales tax rates with non-overlapping effective ranges, and a lookup cache.

Revision ID: 0007
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE tax_rates (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        country      char(2) NOT NULL,
        region       text NOT NULL,           -- state, e.g. CA
        jurisdiction text NOT NULL,           -- e.g. a city or district
        postal_code  text,                    -- fallback lookup by ZIP
        rate_bps     int NOT NULL CHECK (rate_bps BETWEEN 0 AND 3000),
        effective    daterange NOT NULL CHECK (NOT isempty(effective)),
        created_at   timestamptz NOT NULL DEFAULT now(),
        -- C10: no two rates for the same jurisdiction may overlap in time.
        EXCLUDE USING gist (country WITH =, region WITH =, jurisdiction WITH =, effective WITH &&)
    );
    CREATE INDEX tax_rates_postal_idx ON tax_rates (country, postal_code);

    CREATE TABLE tax_lookups (
        id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        address_hash bytea NOT NULL UNIQUE,
        jurisdiction text NOT NULL,
        rate_bps     int NOT NULL CHECK (rate_bps BETWEEN 0 AND 3000),
        source       text NOT NULL CHECK (source IN ('service', 'postal_fallback', 'table')),
        fetched_at   timestamptz NOT NULL DEFAULT now()
    );
    """)


def downgrade() -> None:
    op.execute("DROP TABLE tax_lookups, tax_rates")
