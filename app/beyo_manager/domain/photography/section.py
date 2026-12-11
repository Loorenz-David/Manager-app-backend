"""Which working section is Photography.

Nothing but the name identifies it (F-4 R3 in the Session Manager integration plan proposes
a stable section kind). The normalisation follows the upholstery-installation precedent in
`services/commands/task_steps/_upholstery_installation_side_effect.py`.
"""

PHOTOGRAPHY_SECTION_NAME = "photography"


def is_photography_section_name(name: str | None) -> bool:
    return name is not None and name.strip().lower() == PHOTOGRAPHY_SECTION_NAME
