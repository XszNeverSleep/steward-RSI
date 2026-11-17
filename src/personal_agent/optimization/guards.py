"""Scope enforcement after the coding backend finishes; independent of what the backend claims."""


def scope_violations(changed_paths: list[str], editable: list[str], forbidden: list[str]) -> list[str]: ...
