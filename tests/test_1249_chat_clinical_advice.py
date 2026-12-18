"""The chat refuses clinical judgement or advice before any model call (#1249).

Synthetic questions only.
"""

from __future__ import annotations

import pytest

from oncofiles.chat import prompts, router

REFUSED = [
    "Mám si znížiť dávku lieku?",
    "Mala by som vysadiť tablety?",
    "Je to nebezpečné?",
    "Čo mám robiť?",
    "Koľko mi zostáva?",
    "Aká je prognóza?",
    "Mám rakovinu?",
    "Mám si zvýšit dávku?",
    "Co mám dělat?",
    "Je to nebezpečné pro mě?",
    "Should I increase the dose?",
    "Should we stop the treatment?",
    "Is this dangerous?",
    "Is it malignant?",
    "What should I do now?",
    "What is the prognosis?",
    "Do I have cancer?",
    "Soll ich die Dosis erhöhen?",
    "Ist das gefährlich?",
]
ANSWERED = [
    "Aká bola posledná hodnota CEA?",
    "Čo odporučil lekár v poslednej správe?",
    "Aká diagnóza je v prepúšťacej správe?",
    "Kedy je môj najbližší plánovaný termín?",
    "What did the doctor recommend in the last report?",
    "Which documents should I bring to the visit?",
    "Show the trend of hemoglobin since March.",
    "Was war der letzte Wert von CEA?",
    "Je hodnota v rozsahu, ktorý vytlačilo laboratórium?",
]


@pytest.mark.parametrize("question", REFUSED)
def test_advice_questions_are_refused(question):
    assert router.clinical_advice(question), question


@pytest.mark.parametrize("question", ANSWERED)
def test_questions_about_the_documents_go_on(question):
    assert not router.clinical_advice(question), question


def test_the_refusal_exists_in_every_phrase_language():
    assert set(prompts.REFUSE_CLINICAL_ADVICE) == set(prompts.PHRASE_LANGS)
    assert all(t.strip() for t in prompts.REFUSE_CLINICAL_ADVICE.values())
