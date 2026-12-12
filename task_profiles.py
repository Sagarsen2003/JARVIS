"""Execution budgets chosen locally, without an extra AI routing request."""

from dataclasses import dataclass
import math
import os
import re


def setting(name: str, default: float, minimum: float, maximum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
        return min(maximum, max(minimum, value)) if math.isfinite(value) else default
    except ValueError:
        return default


@dataclass(frozen=True)
class TaskProfile:
    name: str
    timeout: float
    request_timeout: float
    max_rounds: int
    output_tokens: int
    max_tool_calls: int

    @property
    def major(self) -> bool:
        return self.name == "major"


MAJOR_PREFIX = re.compile(r"^\s*(?:major|complex|project)\s+task\s*:\s*", re.I)
_COMPLEX = re.compile(
    r"\b(?:build|create|develop|implement|debug|refactor|audit|inspect|analy[sz]e|research|compare|organize|automate)\b"
    r".*\b(?:project|codebase|application|website|report|files|folder|downloads|sources|blender|3d|scene|workflow)\b"
    r"|\b(?:blender|3d)\b.*\b(?:build|create|render|model|scene|animation)\b"
    r"|\b(?:in.depth|comprehensive|multi.step|end.to.end)\b", re.I | re.S,
)
_ACTION = re.compile(r"\b(?:open|read|write|create|build|test|run|save|move|copy|search|summarize|check|verify|send|analy[sz]e|organize)\b", re.I)


def select_task_profile(text: str, force_major: bool = False) -> TaskProfile:
    major = force_major or bool(MAJOR_PREFIX.search(text) or _COMPLEX.search(text))
    if not major:
        major = bool(re.search(r"\b(?:and then|then|after that|and)\b", text, re.I)) and len(_ACTION.findall(text)) >= 2
    if major:
        return TaskProfile(
            "major", setting("JARVIS_MAJOR_TIMEOUT_SECONDS", 300, 30, 1800),
            setting("JARVIS_MAJOR_LLM_TIMEOUT_SECONDS", 30, 5, 120),
            int(setting("JARVIS_MAJOR_MAX_ROUNDS", 16, 4, 40)),
            int(setting("JARVIS_MAJOR_OUTPUT_TOKENS", 4096, 1024, 16384)),
            int(setting("JARVIS_MAJOR_MAX_TOOL_CALLS", 48, 8, 100)),
        )
    return TaskProfile(
        "quick", setting("JARVIS_COMMAND_TIMEOUT_SECONDS", 20, 1, 300),
        setting("JARVIS_LLM_TIMEOUT_SECONDS", 8, 0.1, 60),
        int(setting("JARVIS_MAX_TOOL_ROUNDS", 4, 1, 12)), 220, 16,
    )
