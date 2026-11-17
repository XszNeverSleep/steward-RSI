from pydantic import BaseModel, Field


class SuiteSpec(BaseModel):
    suite_id: str  # e.g. financial.dev, cross_agent.dev, heldout.v1
    kind: str  # pytest | benchmark | heldout
    case_paths: list[str] = Field(default_factory=list)
    replay_mode: str = "replay"  # replay (deterministic) | live (repeated, stats reported separately)
    repeats: int = 1


def load_suite(suite_id: str) -> SuiteSpec: ...
