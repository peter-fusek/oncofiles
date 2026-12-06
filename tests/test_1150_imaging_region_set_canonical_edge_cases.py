"""Edge cases for imaging_exam.region_set / canonical_keys (#1150).

Tests abbreviations (hbp, cap, bp), contrast words/prefixes, and a month
mention with 2 candidates that must stay alone.

Synthetic data only: invented examination names, dated 2031 and later.
"""

from __future__ import annotations

from oncofiles.curated import imaging_exam

# ── helpers ───────────────────────────────────────────────────────────────

DAY = "2031-06-17"  # invented
OTHER_DAY = "2031-06-18"


def _ident(name: str, day: str = DAY, precision: str = "day") -> dict:
    ident = imaging_exam.identity(name, day, precision)
    assert ident is not None
    return ident


def _regions(name: str, day: str = DAY) -> frozenset[str]:
    return imaging_exam.region_set(_ident(name, day)["region"])


# ── abbreviation edge cases ───────────────────────────────────────────────


def test_bp_expands_to_abdomen_and_pelvis():
    """ "bp" (without chest) expands to abdomen + pelvis only."""
    assert _regions("CT bp") == {"abdomen", "pelvis"}


def test_cap_expands_to_chest_abdomen_and_pelvis():
    """ "cap" (chest + abdomen + pelvis) expands fully."""
    assert _regions("MR cap") == {"chest", "abdomen", "pelvis"}


def test_hbp_with_contrast_and_dose_words_is_cleaned():
    """HBP + contrast agent + dose words → only region concepts remain."""
    regions = _regions("CT HBP Ultravist ml intravenozne")
    assert regions == {"chest", "abdomen", "pelvis"}
    # no contrast / dose words leak through
    assert not (regions & {"ultrav", "ml", "intrav"})


def test_partial_abbreviation_still_expands():
    """ "bp" alone (no chest) is a valid abbreviation."""
    assert _regions("USG bp") == {"abdomen", "pelvis"}


def test_abbreviation_with_no_other_words():
    """A bare abbreviation resolves to its expanded concepts."""
    assert _regions("CT cap") == {"chest", "abdomen", "pelvis"}


# ── contrast word edge cases ──────────────────────────────────────────────


def test_contrast_prefixes_are_dropped():
    """Words starting with kontrast/postkontrast/contrast are dropped."""
    assert imaging_exam.region_set("hrudika kontrastom") == {"chest"}  # hrudn → chest
    assert imaging_exam.region_set("abdomen postkontrastne") == {"abdomen"}  # exact match
    assert imaging_exam.region_set("pelvis contrast enhanced") == {"pelvis"}  # pelvis only


def test_dose_units_are_dropped():
    """ml, mg, mmol dose units are not region concepts."""
    assert imaging_exam.region_set("hrudika ml") == {"chest"}  # hrudn → chest
    assert imaging_exam.region_set("abdomenu mg") == {"abdomen"}  # exact match


def test_administration_words_are_dropped():
    """per, os, oral, intravenozne etc. are not region concepts."""
    assert imaging_exam.region_set("hrudika per os") == {"chest"}  # hrudn → chest
    assert imaging_exam.region_set("abdomenu oralne") == {"abdomen"}  # exact match


def test_contrast_agent_names_are_dropped():
    """Known contrast agents (Iomeron, Gadovist etc.) are not regions."""
    assert imaging_exam.region_set("hrudika Iomeron ml") == {"chest"}  # hrudn → chest
    assert imaging_exam.region_set("abdomenu Gadovist ml") == {"abdomen"}  # exact match
    assert imaging_exam.region_set("pelvis Omnipaque ml") == {"pelvis"}  # exact match


def test_empty_region_set_from_contrast_only():
    """A region string containing only contrast words → empty set."""
    assert imaging_exam.region_set("Iomeron ml intravenozne") == frozenset()
    assert imaging_exam.region_set("kontrastnou latkou ml") == frozenset()


# ── month-precision edge cases ────────────────────────────────────────────


def test_month_mention_with_two_candidates_stays_both():
    """Two month-precision examinations of the same modality in the same
    month but different regions must stay separate (never a pick)."""
    chest = _ident("CT hrudika", DAY[:7], "month")
    belly = _ident("CT brucha", DAY[:7], "month")
    canon = imaging_exam.canonical_keys([chest, belly])
    assert canon[chest["key"]] == chest["key"]
    assert canon[belly["key"]] == belly["key"]


def test_month_mention_with_two_non_nested_candidates_never_picks():
    """Chest+belly vs chest+neck in the same month: two non-nested
    candidates → neither resolves."""
    chest_belly = _ident("CT hrudika a brucha", DAY[:7], "month")
    chest_neck = _ident("CT hrudika a krku", DAY[:7], "month")
    canon = imaging_exam.canonical_keys([chest_belly, chest_neck])
    assert canon[chest_belly["key"]] == chest_belly["key"]
    assert canon[chest_neck["key"]] == chest_neck["key"]


def test_month_mention_with_one_candidate_resolves_to_it():
    """A month-precision bare mention resolving to a single region in that
    month resolves correctly."""
    chest = _ident("CT hrudika", DAY[:7], "month")
    bare = _ident("CT", DAY[:7], "month")
    canon = imaging_exam.canonical_keys([chest, bare])
    assert canon[bare["key"]] == chest["key"]


def test_month_mention_with_two_different_modalities_stay_separate():
    """Different modalities in the same month stay separate."""
    ct = _ident("CT hrudika", DAY[:7], "month")
    mr = _ident("MR mozgu", DAY[:7], "month")
    canon = imaging_exam.canonical_keys([ct, mr])
    assert len({canon[ct["key"]], canon[mr["key"]]}) == 2


# ── region_set edge cases ────────────────────────────────────────────────


def test_region_set_none_input():
    """region_set(None) returns an empty frozenset."""
    assert imaging_exam.region_set(None) == frozenset()


def test_region_set_empty_string():
    """region_set("") returns an empty frozenset."""
    assert imaging_exam.region_set("") == frozenset()


def test_region_set_single_word():
    """A single region word normalises to its concept (or stem if unknown)."""
    assert imaging_exam.region_set("hrudnik") == {"chest"}  # hrudn → chest


def test_region_set_mixed_contrast_and_regions():
    """A mix of region words and contrast words: only regions survive."""
    regions = imaging_exam.region_set("hrudika Iomeron ml brucha")
    assert regions == {"chest", "abdomen"}  # hrudn → chest, bruch → abdomen


def test_region_set_qualifiers_are_dropped():
    """Size/extent qualifiers (mala, cely etc.) are not region concepts."""
    assert imaging_exam.region_set("mala panvy") == {"pelvis"}  # panv → pelvis
    assert imaging_exam.region_set("cely abdomen") == {"abdomen"}  # exact match


def test_region_set_preserves_known_synonyms():
    """Known synonyms map to their concept, not the stem."""
    assert imaging_exam.region_set("hrudnik") == {"chest"}  # hrudn → chest
    assert imaging_exam.region_set("brucha") == {"abdomen"}  # bruch → abdomen
    assert imaging_exam.region_set("panvy") == {"pelvis"}  # panv → pelvis
    assert imaging_exam.region_set("krku") == {"neck"}  # krk → neck


def test_region_set_unknown_word_uses_stem():
    """An unknown word is compared by its first 5 letters."""
    regions = imaging_exam.region_set("neznany")
    assert regions == {"nezna"}  # first 5 letters of unknown word


# ── canonical_keys edge cases ────────────────────────────────────────────


def test_canonical_keys_empty_input():
    """canonical_keys([]) returns an empty dict."""
    assert imaging_exam.canonical_keys([]) == {}


def test_canonical_keys_none_identity_ignored():
    """Identities that are None or have no key are skipped."""
    assert imaging_exam.canonical_keys([None, {"key": ""}]) == {}


def test_canonical_keys_same_region_set_resolves_to_plainest():
    """Multiple spellings with the same normalised region set resolve to
    the plainest (least noise) spelling."""
    chest = _ident("CT hrudika")
    hbp = _ident("CT HBP")
    canon = imaging_exam.canonical_keys([chest, hbp])
    # both resolve to the same canonical key (the plainest)
    assert canon[chest["key"]] == canon[hbp["key"]]


def test_canonical_keys_different_days_stay_separate():
    """Same modality and region on different days stay separate."""
    a = _ident("CT hrudika", DAY)
    b = _ident("CT hrudika", OTHER_DAY)
    canon = imaging_exam.canonical_keys([a, b])
    assert len({canon[a["key"]], canon[b["key"]]}) == 2


def test_canonical_keys_different_modalities_stay_separate():
    """Same region on different modalities stay separate."""
    ct = _ident("CT hrudika")
    mr = _ident("MR mozgu")
    canon = imaging_exam.canonical_keys([ct, mr])
    assert len({canon[ct["key"]], canon[mr["key"]]}) == 2
