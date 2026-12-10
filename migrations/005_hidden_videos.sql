CREATE TABLE hidden_videos (
    owner uuid NOT NULL REFERENCES users(id),
    source text NOT NULL,
    external_id bigint NOT NULL,
    hidden_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner, source, external_id)
);
