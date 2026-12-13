"""Pytest log parsing shared by rdispatch.py and node-check.py: the FAILURES and ERRORS sections and their traceback ends."""
import re
from typing import Iterable, List, Optional, Tuple

SECTION_RE = re.compile(r"^_+ (.*[^_ ].*?) _+$")
LOCATION_RE = re.compile(r"^(\S+):\d+: (\w+)$")
BLOCK_RE = re.compile(r"^=+ (FAILURES|ERRORS) =+$")


def failure_sections(lines: Iterable[str]) -> List[List[str]]:
    """Body lines of each test section under a FAILURES or ERRORS heading, in log order; lines carry no newline."""
    sections: List[List[str]] = []
    inside = False
    for x in lines:
        if BLOCK_RE.match(x):
            inside = True
        elif x.startswith("=") and inside:
            inside = False
        elif inside and SECTION_RE.match(x):
            sections.append([])
        elif inside and sections:
            sections[-1].append(x)
    return sections


def section_end(section: List[str]) -> Optional[Tuple[str, str]]:
    """(file, exception) of a section's last traceback location line, or None."""
    locs = [m.groups() for m in map(LOCATION_RE.match, section) if m]
    return locs[-1] if locs else None
