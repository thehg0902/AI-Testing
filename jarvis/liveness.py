"""liveness.py — spoken 4-digit challenge for destructive operations (spec T7).

Defeats replays and pre-rendered voice clones: the code is random per
operation, the reply must HARD-verify as Tim, must not be a replayed clip,
and must contain the code digits in order.
"""

import re
import secrets

DIGIT_WORDS = ["zero", "one", "two", "three", "four", "five",
               "six", "seven", "eight", "nine"]
# Spoken variants Whisper commonly produces for digits.
WORD_TO_DIGIT = {w: str(i) for i, w in enumerate(DIGIT_WORDS)}
WORD_TO_DIGIT.update({"oh": "0", "o": "0", "for": "4", "to": "2", "too": "2"})


def generate_code(n: int = 4) -> str:
    return "".join(secrets.choice("0123456789") for _ in range(n))


def code_to_words(code: str) -> str:
    return " ".join(DIGIT_WORDS[int(c)] for c in code)


def extract_digits(transcript: str) -> str:
    """'four one 8 2' / '41 82' / 'Four, one, eight... two!' -> '4182'."""
    out = []
    for tok in re.split(r"[^\w]+", transcript.lower()):
        if not tok:
            continue
        if tok.isdigit():
            out.append(tok)
        elif tok in WORD_TO_DIGIT:
            out.append(WORD_TO_DIGIT[tok])
    return "".join(out)


def transcript_matches_code(transcript: str, code: str) -> bool:
    """The code must appear as a contiguous digit run, in order."""
    return code in extract_digits(transcript)
