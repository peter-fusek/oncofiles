-- Migration 135: more generic spellings of two seeded exercise codes (#1353).
-- A production extraction (2026-12-15) proposed "banded lateral steps" and
-- "lateral bridge hold" for exercises nobody named; neither matched a code, so
-- a second row of an already verified exercise appeared. Data only: the
-- aliases of the same generic exercises, never a patient's words.
UPDATE exercise_codes SET aliases_json =
  '["monster walk","banded side step","banded side steps","band walk","lateral band walk","banded lateral step","banded lateral steps","lateral band steps","banded lateral walk","krok do strany s gumou","kroky do strany s gumou","úkroky s gumou"]'
WHERE code = 'banded_side_step';
UPDATE exercise_codes SET aliases_json =
  '["side plank","side plank hold","side bridge","side bridge hold","lateral bridge","lateral bridge hold","bočný plank","bočná doska","bočný podpor"]'
WHERE code = 'side_plank';
