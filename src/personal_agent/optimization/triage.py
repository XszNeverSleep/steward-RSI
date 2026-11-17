from personal_agent.contracts.verification import VerificationReport


def select_targets(reports: list[VerificationReport]) -> list[VerificationReport]:
    """Pick actionable, well-evidenced failures; route inconclusive ones to human analysis."""
    raise NotImplementedError
