-- 停航候补登记与复航首班上船确认
-- 一组旅客（同行的人）与其全部车辆作为不可拆分的整体占用客位与各类车位。

CREATE SEQUENCE ferry_waitlist_seq START WITH 1 INCREMENT BY 1;

CREATE TABLE ferry_waitlist_groups (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    seq bigint NOT NULL DEFAULT nextval('ferry_waitlist_seq') UNIQUE,
    utterance text NOT NULL CHECK (char_length(utterance) BETWEEN 2 AND 200),
    service_day date NOT NULL,
    context_scope text CHECK (context_scope IN ('bay', 'island')),
    departure_dock text NOT NULL REFERENCES ferry_docks(code),
    arrival_dock text NOT NULL REFERENCES ferry_docks(code),
    people smallint NOT NULL CHECK (people BETWEEN 1 AND 200),
    bicycles smallint NOT NULL CHECK (bicycles BETWEEN 0 AND 200),
    cars smallint NOT NULL CHECK (cars BETWEEN 0 AND 200),
    parse jsonb NOT NULL DEFAULT '{}'::jsonb,
    state text NOT NULL DEFAULT 'waiting' CHECK (state IN ('waiting', 'confirmed')),
    registered_by bigint NOT NULL REFERENCES users(id),
    confirmed_sailing_code text REFERENCES ferry_sailings(code),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ferry_waitlist_route_order
    ON ferry_waitlist_groups(departure_dock, arrival_dock, seq);
CREATE INDEX ferry_waitlist_state ON ferry_waitlist_groups(state);

-- 一次确认回执对应一次提交；幂等键保证“回执没到重试”不重复扣位。
CREATE TABLE ferry_board_confirmations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    sailing_code text NOT NULL REFERENCES ferry_sailings(code),
    request_hash text NOT NULL,
    actor bigint NOT NULL REFERENCES users(id),
    people_total smallint NOT NULL CHECK (people_total >= 1),
    cycle_total smallint NOT NULL CHECK (cycle_total >= 0),
    car_total smallint NOT NULL CHECK (car_total >= 0),
    created_at timestamptz NOT NULL DEFAULT now()
);

-- 每个组别至多产生一条占用记录（同一组别不会占两遍）。
CREATE TABLE ferry_board_allocations (
    confirmation_id bigint NOT NULL REFERENCES ferry_board_confirmations(id) ON DELETE CASCADE,
    group_id bigint NOT NULL UNIQUE REFERENCES ferry_waitlist_groups(id),
    sailing_code text NOT NULL REFERENCES ferry_sailings(code),
    people smallint NOT NULL CHECK (people >= 1),
    bicycles smallint NOT NULL CHECK (bicycles >= 0),
    cars smallint NOT NULL CHECK (cars >= 0),
    PRIMARY KEY (confirmation_id, group_id)
);
CREATE INDEX ferry_board_allocations_sailing ON ferry_board_allocations(sailing_code);
