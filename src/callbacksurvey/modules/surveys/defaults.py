"""Starting content for new drafts, so that authors begin from something that works
(configuration-authoring.md §11.1 rule 3). All wording is neutral placeholder text; nothing here
is specific to any program, product or industry, and none of it is approved compliance wording.
"""

from __future__ import annotations

from typing import Any

OUTCOMES = ("PASS", "REVIEW", "ESCALATE", "UNVERIFIABLE")
# Platform rules shown read-only in the style editor; they are not part of any document.
PLATFORM_RULES = (
    "Never claims to be a person.",
    "Never asks for passwords, one-time codes or secret values.",
    "Never mentions tools, flags, scoring or internal systems.",
    "Asks one question at a time.",
    "Records the answer before moving on.",
    "Never reveals an answer that is checked privately.",
)


def empty_survey(title: str) -> dict[str, Any]:
    return {
        "definition_schema_version": 2,
        "metadata": {"title": title},
        "test_only": True,
        "sections": [],
        "variable_exposure": {},
        "evaluation": {
            "instructions": [],
            "indicator_tags": [],
            "outcome_definitions": dict.fromkeys(OUTCOMES, ""),
        },
    }


def empty_module(kind: str, title: str) -> dict[str, Any]:
    return {"kind": kind, "title": title, "steps": []}


def starter_profile(title: str) -> dict[str, Any]:
    def en(text: str) -> dict[str, str]:
        return {"en": text}

    return {
        "title": title,
        "persona": {
            "display_name": "Callback Assistant",
            "role": "An automated assistant calling on behalf of the organisation.",
            "organisation_spoken": en("the organisation"),
            "tone": "Warm, polite and calm. Short spoken sentences.",
        },
        "system_instructions": ["Ask one question at a time and wait for the answer."],
        "opening": {
            "greeting": en("Hello, this is the Callback Assistant calling from the organisation."),
            "purpose": en("[Placeholder] I am calling with a few short questions."),
            "availability_check": en("Is now a good time for a few minutes?"),
            "not_available": en("No problem. Thank you for your time."),
        },
        "disclosures": {
            "ai_disclosure": en("[Placeholder assistant disclosure wording]"),
            "recording_disclosure": en("[Placeholder recording disclosure wording]"),
            "consent_check": en("Are you happy to continue?"),
        },
        "identity_verification": "REQUIRED",
        "language": {
            "default": "en",
            "supported": ["en"],
            "unsupported_language_message": en(
                "I am sorry, I can only continue in English. A colleague will contact you."
            ),
        },
        "response_handling": {
            "default_max_clarifications": 1,
            "confirm_low_confidence": True,
            "filler_response": en("Take your time."),
            "unclear_response": en("Sorry, I did not catch that. Could you say it again?"),
        },
        "inactivity": [
            {"after_seconds": 6, "action": "PROMPT", "message": en("Are you still there?")},
            {
                "after_seconds": 14,
                "action": "PROMPT",
                "message": en("I can wait, or call back another time."),
            },
            {
                "after_seconds": 25,
                "action": "END",
                "message": en("I will end the call now. Thank you."),
            },
        ],
        "limits": {
            "max_duration_seconds": 900,
            "max_duration_message": en("We have reached the time limit for this call. Thank you."),
        },
        "handlers": {
            "wrong_number": {"message": en("I am sorry to have troubled you. Goodbye.")},
            "callback_request": {
                "message": en("Of course."),
                "capture_preferred_time": True,
                "capture_prompt": en("When would suit you better?"),
            },
            "refusal": {"message": en("I understand. Thank you for your time.")},
            "opt_out": {"message": en("I have noted that you do not wish to be called. Goodbye.")},
            "human_handoff": {"message": en("[Placeholder handover wording]")},
        },
        "conclusion": {
            "closing": en("Thank you for your time. Goodbye."),
            "closing_with_concerns": en("Thank you. A colleague may follow up with you. Goodbye."),
        },
    }
