"""Visible-character limits shared by every write API; stored history is untouched."""
from typing import Annotated
import regex
from pydantic import AfterValidator

CODE_POINTS_PER_CHARACTER = 10  # enough for the longest emoji sequences

def limited(limit):
    def validate(value):
        # One visible character can hold many code points (combining marks, emoji
        # sequences); cap those too so a "30 character" text stays small.
        if len(value) > limit * CODE_POINTS_PER_CHARACTER or len(regex.findall(r"\X", value)) > limit:
            raise ValueError(f"Use at most {limit} characters")
        return value
    return validate

UserName = Annotated[str, AfterValidator(limited(12))]
HouseName = Annotated[str, AfterValidator(limited(20))]
Caption = Annotated[str, AfterValidator(limited(30))]
