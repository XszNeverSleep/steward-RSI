from pydantic import BaseModel, Field


class Policy(BaseModel):
    """Loaded from configs/budgets.yaml (+ per-agent overrides in configs/agents/)."""

    max_steps: int
    max_model_retries: int
    max_tool_retries: int
    default_timeout_s: float
    max_cost_usd_per_task: float
    max_image_pixels: int | None = None
    max_pdf_pages: int | None = None
    allowed_tools: list[str] | None = None
    extra: dict = Field(default_factory=dict)
