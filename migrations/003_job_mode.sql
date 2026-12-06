ALTER TABLE jobs ADD COLUMN mode text NOT NULL DEFAULT 'download'
    CHECK (mode IN ('scan', 'download'));
