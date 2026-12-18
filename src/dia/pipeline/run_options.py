"""How much a stage run does: the options every stage that works through a backlog shares."""

from dataclasses import dataclass


@dataclass(frozen=True)
class RunOptions:
    """How much a run does.

    Attributes:
        limit: Attempt at most this many documents, newest first. None for all.
        retry_failed: Do documents that failed at their current version again.
        departments: Only documents of these departments (ALBs included, as the label has it), matched ignoring
            case, extra spaces and a leading "The". None for all. A document is attributed to its
            `department_name` metadata.
    """

    limit: int | None = None
    retry_failed: bool = False
    departments: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.limit is not None and self.limit < 1:
            raise ValueError("limit must be at least 1")
        if self.departments is not None and not self.departments:
            raise ValueError("departments must name at least one department")
