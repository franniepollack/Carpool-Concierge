-- CarpoolSync PostgreSQL / Supabase Schema
-- Supports multi-driver households, per-member permissions,
-- SMS/Email reminder channels, 0-3 leg preferences, and route ETAs.

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

-- 1. Carpool Groups (e.g., U10 Eagles Soccer)
CREATE TABLE groups (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  name TEXT NOT NULL,
  season_label TEXT,
  invite_code TEXT UNIQUE NOT NULL DEFAULT upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 8)),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2. Households
CREATE TABLE households (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  address TEXT NOT NULL,
  lat DOUBLE PRECISION,
  lng DOUBLE PRECISION,
  kids TEXT[] NOT NULL DEFAULT '{}',
  passenger_seats SMALLINT NOT NULL DEFAULT 4 CHECK (passenger_seats BETWEEN 1 AND 12),
  drives_completed INTEGER NOT NULL DEFAULT 0 CHECK (drives_completed >= 0),
  rides_received INTEGER NOT NULL DEFAULT 0 CHECK (rides_received >= 0),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 3. Drivers & Household Members (Multiple per household with varying permissions)
CREATE TABLE members (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
  group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  auth_user_id UUID UNIQUE, -- Maps to auth provider user ID (e.g. Supabase Auth)
  full_name TEXT NOT NULL,
  role_label TEXT NOT NULL DEFAULT 'Parent', -- e.g. Mom, Dad, Caregiver
  phone TEXT,
  email TEXT,
  access_role TEXT NOT NULL DEFAULT 'set_availability'
    CHECK (access_role IN ('set_availability', 'view_only')),
  can_message BOOLEAN NOT NULL DEFAULT FALSE,
  reminder_channel TEXT NOT NULL DEFAULT 'sms'
    CHECK (reminder_channel IN ('sms', 'email', 'both', 'none')),
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 4. Customizable Activity Categories (Practice, Game, Tournament, etc.)
CREATE TABLE categories (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  name TEXT NOT NULL,
  color TEXT NOT NULL DEFAULT 'blue',
  arrival_buffer_min SMALLINT NOT NULL DEFAULT 15 CHECK (arrival_buffer_min BETWEEN 0 AND 120),
  pickup_buffer_min SMALLINT NOT NULL DEFAULT 10 CHECK (pickup_buffer_min BETWEEN 0 AND 120),
  UNIQUE (group_id, name)
);

-- 5. Scheduled Activity Events
CREATE TABLE events (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  category_id UUID NOT NULL REFERENCES categories(id) ON DELETE RESTRICT,
  title TEXT NOT NULL,
  event_date DATE NOT NULL,
  start_time TIME NOT NULL,
  end_time TIME NOT NULL,
  venue_name TEXT NOT NULL,
  venue_address TEXT,
  venue_lat DOUBLE PRECISION,
  venue_lng DOUBLE PRECISION,
  reminder_24h_sent BOOLEAN NOT NULL DEFAULT FALSE,
  reminder_2h_sent BOOLEAN NOT NULL DEFAULT FALSE,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CHECK (end_time > start_time)
);

-- 6. Household Attendance & 0-3 Leg Preferences
CREATE TABLE leg_preferences (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id UUID NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  household_id UUID NOT NULL REFERENCES households(id) ON DELETE CASCADE,
  attending BOOLEAN NOT NULL DEFAULT TRUE,
  drop_off_rank SMALLINT NOT NULL DEFAULT 2 CHECK (drop_off_rank BETWEEN 0 AND 3),
  pick_up_rank SMALLINT NOT NULL DEFAULT 2 CHECK (pick_up_rank BETWEEN 0 AND 3),
  updated_by_member_id UUID REFERENCES members(id) ON DELETE SET NULL,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (event_id, household_id)
);

-- 7. Driver Assignments (Per Event + Leg)
CREATE TABLE assignments (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  event_id UUID NOT NULL REFERENCES events(id) ON DELETE CASCADE,
  leg TEXT NOT NULL CHECK (leg IN ('drop_off', 'pick_up')),
  driver_household_id UUID REFERENCES households(id) ON DELETE SET NULL,
  driver_member_id UUID REFERENCES members(id) ON DELETE SET NULL,
  status TEXT NOT NULL DEFAULT 'assigned' CHECK (status IN ('assigned', 'gap', 'locked', 'cancelled')),
  total_kids SMALLINT NOT NULL DEFAULT 0,
  seats_covered SMALLINT NOT NULL DEFAULT 0,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  UNIQUE (event_id, leg, driver_household_id)
);

-- 8. Ordered Route Stops & Back-Calculated / Forward ETAs
CREATE TABLE route_stops (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  assignment_id UUID NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
  stop_order SMALLINT NOT NULL,
  household_id UUID REFERENCES households(id) ON DELETE SET NULL,
  label TEXT NOT NULL,
  address TEXT,
  estimated_time TIME NOT NULL,
  is_venue BOOLEAN NOT NULL DEFAULT FALSE
);

-- 9. Whole-Group Messages & Automated Reminders
CREATE TABLE group_messages (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
  sender_member_id UUID REFERENCES members(id) ON DELETE SET NULL,
  message_type TEXT NOT NULL DEFAULT 'broadcast' CHECK (message_type IN ('broadcast', 'reminder')),
  body TEXT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 10. Per-Member Delivery Log (SMS / Email)
CREATE TABLE message_deliveries (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  message_id UUID NOT NULL REFERENCES group_messages(id) ON DELETE CASCADE,
  recipient_member_id UUID NOT NULL REFERENCES members(id) ON DELETE CASCADE,
  channel TEXT NOT NULL CHECK (channel IN ('sms', 'email')),
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'sent', 'failed')),
  provider_message_id TEXT,
  sent_at TIMESTAMPTZ
);

-- Indexes for common queries
CREATE INDEX idx_households_group ON households(group_id);
CREATE INDEX idx_members_household ON members(household_id);
CREATE INDEX idx_members_group ON members(group_id);
CREATE INDEX idx_events_group_date ON events(group_id, event_date);
CREATE INDEX idx_prefs_event ON leg_preferences(event_id);
CREATE INDEX idx_assignments_event ON assignments(event_id);
CREATE INDEX idx_stops_assignment ON route_stops(assignment_id, stop_order);
CREATE INDEX idx_messages_group ON group_messages(group_id, created_at DESC);

-- Optional Row-Level Security (RLS) Examples for Supabase/Postgres:
-- ALTER TABLE leg_preferences ENABLE ROW LEVEL SECURITY;
-- CREATE POLICY "Only set_availability members can modify preferences"
--   ON leg_preferences FOR ALL
--   USING (
--     EXISTS (
--       SELECT 1 FROM members m
--       WHERE m.auth_user_id = auth.uid()
--         AND m.household_id = leg_preferences.household_id
--         AND m.access_role = 'set_availability'
--     )
--   );
--
-- ALTER TABLE group_messages ENABLE ROW LEVEL SECURITY;
-- CREATE POLICY "Only can_message members can broadcast"
--   ON group_messages FOR INSERT
--   WITH CHECK (
--     EXISTS (
--       SELECT 1 FROM members m
--       WHERE m.auth_user_id = auth.uid()
--         AND m.group_id = group_messages.group_id
--         AND m.can_message = TRUE
--     )
--   );
