-- 周末双炉交班：帮手只能提前跟一台炉，依据两炉各自校准记录的
-- 晚到温统计决定去向，并把估时与跟炉安排写回各自的交班单。
CREATE TABLE helper_dispatch_batches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    batch_ref text NOT NULL UNIQUE,
    work_day date NOT NULL,
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','decided')),
    first_handoff bigint NOT NULL UNIQUE REFERENCES shift_handoffs(id),
    second_handoff bigint NOT NULL UNIQUE REFERENCES shift_handoffs(id),
    chosen_oven text REFERENCES ovens(code),
    reason_code text,
    reason_detail jsonb,
    decided_by bigint REFERENCES users(id),
    decided_at timestamptz,
    sign_note text,
    created_by bigint NOT NULL REFERENCES users,
    created_at timestamptz NOT NULL DEFAULT now(),
    CHECK (first_handoff <> second_handoff),
    CHECK ((state = 'decided') = (chosen_oven IS NOT NULL AND reason_code IS NOT NULL
                                  AND reason_detail IS NOT NULL AND decided_by IS NOT NULL
                                  AND decided_at IS NOT NULL AND sign_note IS NOT NULL))
);

ALTER TABLE shift_handoffs
    ADD COLUMN IF NOT EXISTS estimate_min integer CHECK (estimate_min IS NULL OR estimate_min BETWEEN 1 AND 90),
    ADD COLUMN IF NOT EXISTS dispatch_batch bigint REFERENCES helper_dispatch_batches(id),
    ADD COLUMN IF NOT EXISTS helper_assigned_oven text REFERENCES ovens(code);

-- 同一炉同一天最多归入一个派单批次；批次内两台炉各一张单。
CREATE UNIQUE INDEX handoff_one_dispatch_per_oven_day
    ON shift_handoffs(oven_code, work_day) WHERE dispatch_batch IS NOT NULL;
CREATE UNIQUE INDEX one_pending_batch_per_day ON helper_dispatch_batches(work_day) WHERE state = 'pending';
