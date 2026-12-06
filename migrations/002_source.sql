ALTER TABLE jobs ADD COLUMN source text NOT NULL DEFAULT 'catalog'
  CHECK (source IN ('catalog', 'kinescope'));
