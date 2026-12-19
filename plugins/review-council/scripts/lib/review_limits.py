import re

READ_LINES = 240
CODEX_READ_LINES = 160
CODEX_SOURCE_READ_LINES = 200
AGY_SOURCE_READ_LINES = 100
REPOSITORY_EXPANSION_CALL_LIMIT = 16
REPOSITORY_REFUTATION_CALL_RESERVE = 4
MANDATORY_REPOSITORY_READ_LIMIT = (
    REPOSITORY_EXPANSION_CALL_LIMIT - REPOSITORY_REFUTATION_CALL_RESERVE
)
LUNA_REPOSITORY_READ_BUDGET_MULTIPLIER = 6
AGY_MODEL_RE = re.compile(r'^gemini-(?:\d+(?:\.\d+)?-)?(?:helium|hydrogen|neon)-(?:low|medium|high|xhigh|max)$')
# Antigravity reads are capped at 100 lines per call (half of Codex's 200-line source reads),
# so scale its repository read budget by 12x to match Luna's line coverage on a 1M window.
AGY_REPOSITORY_READ_BUDGET_MULTIPLIER = (
    LUNA_REPOSITORY_READ_BUDGET_MULTIPLIER * (CODEX_SOURCE_READ_LINES // AGY_SOURCE_READ_LINES)
)
CODEX_REVIEW_TURN_CALL_LIMIT = 2
LUNA_CODEX_REVIEW_TURN_CALL_LIMIT = 6
NO_TARGET_REPOSITORY_EXPANSION_CALL_LIMIT = (
    REPOSITORY_EXPANSION_CALL_LIMIT + REPOSITORY_REFUTATION_CALL_RESERVE
)
CLAUDE_MAX_TURNS = 160
# The evidence manifest prepare may publish and every seat reader accepts.
MANIFEST_MAX_BYTES = 16 * 1024 * 1024
PROVIDER_TURN_RESERVE = 2


def _normalized_model_name(model):
    return model.rsplit('/', 1)[-1].lower() if isinstance(model, str) else ''


def is_luna_model(model):
    name = _normalized_model_name(model)
    return name == 'luna' or name.endswith('-luna')


def is_agy_model(model):
    return bool(AGY_MODEL_RE.fullmatch(_normalized_model_name(model)))


def repository_read_budget_multiplier_for_model(model):
    if is_luna_model(model):
        return LUNA_REPOSITORY_READ_BUDGET_MULTIPLIER
    if is_agy_model(model):
        return AGY_REPOSITORY_READ_BUDGET_MULTIPLIER
    return 1


def codex_review_turn_call_limit_for_model(model):
    return LUNA_CODEX_REVIEW_TURN_CALL_LIMIT if is_luna_model(model) else CODEX_REVIEW_TURN_CALL_LIMIT


def repository_refutation_call_reserve_for_model(model=None):
    return REPOSITORY_REFUTATION_CALL_RESERVE * repository_read_budget_multiplier_for_model(model)


def repository_expansion_call_limit_for_seat(source_read_required, repository_source_target,
                                             model=None):
    multiplier = repository_read_budget_multiplier_for_model(model)
    limit = REPOSITORY_EXPANSION_CALL_LIMIT * multiplier
    if source_read_required and repository_source_target is None:
        return limit + REPOSITORY_REFUTATION_CALL_RESERVE * multiplier
    return limit


def mandatory_repository_read_limit_for_seat(source_read_required, repository_source_target,
                                             model=None):
    return (repository_expansion_call_limit_for_seat(
        source_read_required, repository_source_target, model)
        - repository_refutation_call_reserve_for_model(model))
