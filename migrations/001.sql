CREATE TABLE roles (name text PRIMARY KEY);
INSERT INTO roles VALUES ('viewer'), ('operator'), ('administrator');
CREATE TABLE users (
 id uuid PRIMARY KEY, username text UNIQUE NOT NULL, password_hash text NOT NULL
);
CREATE TABLE user_roles (
 user_id uuid PRIMARY KEY REFERENCES users, role text REFERENCES roles NOT NULL
);
CREATE TABLE sessions (
 token_hash text PRIMARY KEY, user_id uuid REFERENCES users NOT NULL,
 expires_at timestamptz NOT NULL
);
CREATE TABLE workers (
 id uuid PRIMARY KEY, owner uuid REFERENCES users NOT NULL, name text NOT NULL,
 host inet, ssh_port int, ssh_user text, host_key text,
 storage_path text NOT NULL, min_disk_bytes bigint NOT NULL, min_ram_bytes bigint NOT NULL,
 threads int, request_rps int NOT NULL, enabled boolean NOT NULL DEFAULT true,
 token_hash text NOT NULL, provision_state text NOT NULL DEFAULT 'waiting',
 heartbeat timestamptz, metrics jsonb NOT NULL DEFAULT '{}', version text,
 last_grant timestamptz, last_seen_request timestamptz, UNIQUE(owner,name)
);
CREATE TABLE worker_metrics (
 worker_id uuid REFERENCES workers, recorded_at timestamptz DEFAULT clock_timestamp(),
 data jsonb NOT NULL, PRIMARY KEY(worker_id,recorded_at)
);
CREATE TABLE jobs (
 id uuid PRIMARY KEY, owner uuid REFERENCES users NOT NULL, name text NOT NULL,
 range_start bigint NOT NULL, range_end bigint, cursor_id bigint NOT NULL,
 missing_cursor bigint NOT NULL, missing_count bigint NOT NULL DEFAULT 0,
 block_size int NOT NULL, threads int NOT NULL, timeout int NOT NULL, retries int NOT NULL,
 scan_rps int NOT NULL, download_rps int NOT NULL, max_downloads int NOT NULL,
 stop_missing int, max_seconds int, stop_reason text, state text NOT NULL DEFAULT 'created',
 created_at timestamptz NOT NULL DEFAULT now(), started_at timestamptz, ended_at timestamptz,
 last_progress timestamptz, backoff_until timestamptz, load_penalty int NOT NULL DEFAULT 0
);
CREATE TABLE job_workers (
 job_id uuid REFERENCES jobs, worker_id uuid REFERENCES workers, PRIMARY KEY(job_id,worker_id)
);
CREATE TABLE range_chunks (
 id uuid PRIMARY KEY, job_id uuid REFERENCES jobs NOT NULL, range_start bigint NOT NULL,
 range_end bigint NOT NULL, next_id bigint NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
 updated_at timestamptz NOT NULL DEFAULT now(), recheck boolean NOT NULL DEFAULT false
);
CREATE UNIQUE INDEX unique_range ON range_chunks(job_id,range_start,range_end) WHERE NOT recheck;
CREATE TABLE items (
 job_id uuid REFERENCES jobs, external_id bigint, status text NOT NULL, check_status text,
 http_status int, check_ms int, checked_at timestamptz, retry_count int NOT NULL DEFAULT 0, updated_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(job_id,external_id)
);
CREATE TABLE media_metadata (
 job_id uuid, external_id bigint, data jsonb NOT NULL, discovered_at timestamptz NOT NULL DEFAULT now(),
 PRIMARY KEY(job_id,external_id), FOREIGN KEY(job_id,external_id) REFERENCES items
);
CREATE TABLE downloads (
 id uuid PRIMARY KEY, job_id uuid NOT NULL, external_id bigint NOT NULL,
 UNIQUE(job_id,external_id), FOREIGN KEY(job_id,external_id) REFERENCES items
);
CREATE TABLE download_attempts (
 download_id uuid REFERENCES downloads, epoch int, worker_id uuid REFERENCES workers NOT NULL,
 started_at timestamptz NOT NULL DEFAULT now(), ended_at timestamptz, outcome text,
 downloaded_bytes bigint NOT NULL DEFAULT 0, PRIMARY KEY(download_id,epoch)
);
CREATE TABLE files (
 download_id uuid PRIMARY KEY REFERENCES downloads, worker_id uuid REFERENCES workers NOT NULL,
 storage_path text NOT NULL, mime text NOT NULL, bytes bigint NOT NULL, sha256 text NOT NULL,
 downloaded_at timestamptz NOT NULL DEFAULT now()
);
CREATE SEQUENCE ticket_front_order;
CREATE TABLE tickets (
 id uuid PRIMARY KEY, sequence bigint GENERATED ALWAYS AS IDENTITY UNIQUE, job_id uuid REFERENCES jobs NOT NULL,
 kind text NOT NULL CHECK(kind IN ('scan','download')),
 state text NOT NULL CHECK(state IN ('publishing','ready','leased','done','cancelled')),
 generation int NOT NULL DEFAULT 1, epoch int NOT NULL DEFAULT 0, retries int NOT NULL DEFAULT 0,
 priority int NOT NULL DEFAULT 0, front_order bigint NOT NULL DEFAULT 0, excluded_workers jsonb NOT NULL DEFAULT '{}',
 worker_id uuid REFERENCES workers, leased_at timestamptz, lease_expires_at timestamptz,
 preferred_worker uuid REFERENCES workers, prefer_until timestamptz,
 available_at timestamptz NOT NULL DEFAULT now(), payload jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tickets_ready ON tickets(job_id,state,priority DESC,front_order DESC,sequence);
CREATE INDEX tickets_worker ON tickets(worker_id,state);
CREATE INDEX items_scan_order ON items(job_id,external_id) INCLUDE(check_status);
CREATE TABLE outbox (
 ticket_id uuid REFERENCES tickets, generation int, available_at timestamptz NOT NULL DEFAULT now(),
 payload jsonb NOT NULL, priority int NOT NULL, published_at timestamptz, PRIMARY KEY(ticket_id,generation)
);
CREATE INDEX pending_outbox ON outbox(available_at) WHERE published_at IS NULL;
CREATE TABLE request_metrics (
 job_id uuid REFERENCES jobs NOT NULL, recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 stage text NOT NULL, http_status int, duration_ms int
);
CREATE INDEX request_metrics_recent ON request_metrics(job_id,recorded_at);
CREATE TABLE rate_clock (key text PRIMARY KEY, next_at timestamptz NOT NULL);
CREATE TABLE events (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, time timestamptz NOT NULL DEFAULT now(),
 level text NOT NULL, component text NOT NULL, job_id uuid REFERENCES jobs,
 worker_id uuid REFERENCES workers, block_id uuid, external_id bigint, operation text NOT NULL,
 result text NOT NULL, code text, message text NOT NULL
);
CREATE INDEX events_for_job ON events(job_id,time DESC);
CREATE TABLE audit_log (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, time timestamptz NOT NULL DEFAULT now(),
 user_id uuid REFERENCES users, job_id uuid REFERENCES jobs, worker_id uuid REFERENCES workers,
 operation text NOT NULL, result text NOT NULL
);
