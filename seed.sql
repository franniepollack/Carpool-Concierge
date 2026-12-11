-- CarpoolSync Seed Data (U10 Eagles Soccer)
-- Run after schema.sql to create a sample group, households, drivers, categories, and events.

WITH new_group AS (
  INSERT INTO groups (id, name, season_label, invite_code)
  VALUES ('11111111-1111-1111-1111-111111111111', 'U10 Eagles Soccer', 'Fall/Winter', 'EAGLES-U10')
  ON CONFLICT (id) DO NOTHING
  RETURNING id
),
hh_chen AS (
  INSERT INTO households (id, group_id, name, address, kids, passenger_seats, drives_completed, rides_received)
  VALUES ('22222222-2222-2222-2222-222222222201', '11111111-1111-1111-1111-111111111111', 'Chen Family', '142 Oakridge Dr', ARRAY['Leo'], 4, 3, 4)
  ON CONFLICT (id) DO NOTHING
),
hh_patel AS (
  INSERT INTO households (id, group_id, name, address, kids, passenger_seats, drives_completed, rides_received)
  VALUES ('22222222-2222-2222-2222-222222222202', '11111111-1111-1111-1111-111111111111', 'Patel Family', '88 Birchwood Ln', ARRAY['Aarav'], 3, 4, 3)
  ON CONFLICT (id) DO NOTHING
)
INSERT INTO members (id, household_id, group_id, full_name, role_label, phone, email, access_role, can_message, reminder_channel)
VALUES
  ('33333333-3333-3333-3333-333333333301', '22222222-2222-2222-2222-222222222201', '11111111-1111-1111-1111-111111111111', 'Sarah Chen', 'Mom', '+15550101', 'sarah.chen@example.com', 'set_availability', TRUE, 'sms'),
  ('33333333-3333-3333-3333-333333333302', '22222222-2222-2222-2222-222222222201', '11111111-1111-1111-1111-111111111111', 'David Chen', 'Dad', '+15550102', 'david.chen@example.com', 'view_only', TRUE, 'email'),
  ('33333333-3333-3333-3333-333333333303', '22222222-2222-2222-2222-222222222202', '11111111-1111-1111-1111-111111111111', 'Maya Patel', 'Mom', '+15550114', 'maya.patel@example.com', 'set_availability', TRUE, 'both'),
  ('33333333-3333-3333-3333-333333333304', '22222222-2222-2222-2222-222222222202', '11111111-1111-1111-1111-111111111111', 'Priya Patel', 'Grandma', '+15550115', 'priya.patel@example.com', 'view_only', FALSE, 'sms')
ON CONFLICT (id) DO NOTHING;

INSERT INTO categories (id, group_id, name, color, arrival_buffer_min, pickup_buffer_min)
VALUES
  ('44444444-4444-4444-4444-444444444401', '11111111-1111-1111-1111-111111111111', 'Practice', 'blue', 10, 5),
  ('44444444-4444-4444-4444-444444444402', '11111111-1111-1111-1111-111111111111', 'Game', 'emerald', 25, 10)
ON CONFLICT (id) DO NOTHING;

INSERT INTO events (id, group_id, category_id, title, event_date, start_time, end_time, venue_name, venue_address)
VALUES
  ('55555555-5555-5555-5555-555555555501', '11111111-1111-1111-1111-111111111111', '44444444-4444-4444-4444-444444444401', 'Tuesday Practice', '2026-12-15', '17:00', '18:30', 'Riverside Fields #2', 'Riverside Park, Mamaroneck, NY'),
  ('55555555-5555-5555-5555-555555555502', '11111111-1111-1111-1111-111111111111', '44444444-4444-4444-4444-444444444402', 'Saturday League Game', '2026-12-19', '09:30', '11:00', 'Westside Turf Complex', 'Westside Ave, Mamaroneck, NY')
ON CONFLICT (id) DO NOTHING;
