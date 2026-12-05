-- One shared roll of embossed placard stock and the per-batch requisitions
-- that draw from it.  Lengths are whole millimetres so two concurrent orders
-- can be added and refunded exactly.

CREATE TABLE material_rolls (
    code text PRIMARY KEY,
    pattern text NOT NULL,
    total_mm integer NOT NULL CHECK (total_mm > 0),
    remaining_mm integer NOT NULL CHECK (remaining_mm >= 0),
    state text NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'retired')),
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (remaining_mm <= total_mm)
);

CREATE TABLE material_requisitions (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    registration text NOT NULL UNIQUE,
    request_sha256 text NOT NULL,
    roll text NOT NULL REFERENCES material_rolls(code),
    requested_by text NOT NULL,
    state text NOT NULL DEFAULT 'issued' CHECK (state IN ('issued', 'cancelled')),
    issued_mm integer NOT NULL CHECK (issued_mm >= 0),
    cut_mm integer NOT NULL DEFAULT 0 CHECK (cut_mm >= 0),
    refunded_mm integer NOT NULL DEFAULT 0 CHECK (refunded_mm >= 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    cancelled_at timestamptz,
    CHECK (cut_mm <= issued_mm),
    CHECK (refunded_mm <= issued_mm)
);

-- One row per requested batch: either the one test piece that was issued
-- material, or why the batch has to wait.  UNIQUE(requisition, batch) is the
-- "at most one kind per batch" rule.
CREATE TABLE requisition_lines (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requisition bigint NOT NULL REFERENCES material_requisitions(id),
    batch text NOT NULL REFERENCES crops(batch),
    outcome text NOT NULL CHECK (outcome IN ('selected', 'waiting')),
    marker text REFERENCES marker_prints(code),
    length_mm integer,
    vote double precision,
    margin double precision,
    door_check boolean NOT NULL DEFAULT false,
    reason_code text NOT NULL,
    reason text NOT NULL,
    screening bigint REFERENCES marker_screenings(id),
    UNIQUE (requisition, batch),
    CHECK ((outcome = 'selected') = (marker IS NOT NULL)),
    CHECK ((outcome = 'selected') = (length_mm IS NOT NULL)),
    CHECK (length_mm IS NULL OR length_mm > 0)
);

-- Every candidate test piece supplied for a batch, with its measured print
-- vote and the reason it was or was not the source of the material.
CREATE TABLE requisition_candidates (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requisition bigint NOT NULL REFERENCES material_requisitions(id),
    batch text NOT NULL REFERENCES crops(batch),
    marker text NOT NULL REFERENCES marker_prints(code),
    length_mm integer NOT NULL CHECK (length_mm > 0),
    vote double precision NOT NULL,
    margin double precision NOT NULL,
    eligible boolean NOT NULL,
    chosen boolean NOT NULL DEFAULT false,
    reason_code text NOT NULL,
    reason text NOT NULL,
    screening bigint NOT NULL REFERENCES marker_screenings(id),
    UNIQUE (requisition, marker)
);

-- Material actually cut for placards.  Only uncut length is refundable.
CREATE TABLE requisition_cuts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    requisition bigint NOT NULL REFERENCES material_requisitions(id),
    length_mm integer NOT NULL CHECK (length_mm > 0),
    recorded_by text NOT NULL,
    recorded_at timestamptz NOT NULL DEFAULT now()
);

-- Exactly one cancellation (and therefore one refund) per requisition.  A
-- dropped connection can retry the cancel safely; the primary key makes a
-- second refund impossible.
CREATE TABLE requisition_cancellations (
    requisition bigint PRIMARY KEY REFERENCES material_requisitions(id),
    cut_mm integer NOT NULL CHECK (cut_mm >= 0),
    refunded_mm integer NOT NULL CHECK (refunded_mm >= 0),
    cancelled_by text NOT NULL,
    cancelled_at timestamptz NOT NULL DEFAULT now()
);

-- A crop batch can hold at most one live material allocation across all
-- orders and rolls.  The row is removed when its requisition is cancelled,
-- freeing the batch for another try.
CREATE TABLE batch_material_allocations (
    batch text PRIMARY KEY REFERENCES crops(batch),
    requisition bigint NOT NULL REFERENCES material_requisitions(id),
    marker text NOT NULL REFERENCES marker_prints(code),
    length_mm integer NOT NULL CHECK (length_mm > 0),
    allocated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX material_requisitions_roll ON material_requisitions(roll, id);
