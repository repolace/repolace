"""The words the UI renders are the words in the enums, and the stylesheet knows every one of them."""

import re
from pathlib import Path

import pytest
from repolace_api.ui import STATIC_DIR
from repolace_api.ui.format import MODEL_NAMES, STATUS_LABELS, STOP_REASON_GLOSS, model_name
from repolace_api.ui.pipeline import NODE_LABELS, NODE_STAGES, STAGE_DOING, STAGE_TO_NODE, STATES, STOP_SHORT
from repolace_api.ui.router import env
from repolace_api.ui.views import OUTCOME_FILTERS, UNSCORED
from repolace_shared.db.models import AGENT_STOP_REASONS, TASK_STAGE_STATUSES, TaskOutcome, TaskStatus

CSS = (STATIC_DIR / "app.css").read_text()
TEMPLATES = Path(__file__).resolve().parents[1] / "repolace_api" / "ui" / "templates"


def macro(call: str, **ctx) -> str:
    source = '{% from "_macros.html" import badge, chip %}' + "{{ " + call + " }}"
    return env.from_string(source).render(**ctx)


def text_of(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<svg.*?</svg>", "", html, flags=re.DOTALL)).strip()


class TestBadge:
    @pytest.mark.parametrize("status", list(TaskStatus), ids=lambda s: s.value)
    def test_each_status_renders_its_label_with_an_icon_and_a_class_of_its_value(self, status):
        html = macro("badge(s)", s=status.value)
        assert text_of(re.sub(r"<[^>]+>", "", text_of(html))) == STATUS_LABELS[status.value]
        assert f'class="badge b-{status.value}"' in html
        assert "<svg" in html and 'aria-hidden="true"' in html  # never colour-only

    def test_there_is_a_style_and_an_icon_for_every_status(self):
        for status in TaskStatus:
            assert f".b-{status.value} " in CSS, status
            html = macro("badge(s)", s=status.value)
            assert re.search(r"<svg[^>]*>\s*<[a-z]", html), status  # a non-empty icon

    def test_every_status_has_a_label_of_its_own_that_is_words_not_the_enum_value(self):
        assert set(STATUS_LABELS) == {s.value for s in TaskStatus}
        assert STATUS_LABELS == {
            "queued": "Queued", "running": "Running", "pr_opened": "PR opened",
            "completed": "Completed", "conflicting": "Conflicting", "failed": "Failed",
        }  # fmt: skip

    def test_the_status_filter_vocabulary_is_the_enum(self):
        assert env.globals["statuses"] == [s.value for s in TaskStatus]
        assert len(TaskStatus) == 6


class TestChip:
    @pytest.mark.parametrize("outcome", list(TaskOutcome), ids=lambda o: o.value)
    def test_each_outcome_renders_its_exact_value(self, outcome):
        html = macro("chip(o)", o=outcome.value, unscored=UNSCORED)
        assert outcome.value in text_of(re.sub(r"<[^>]+>", "", html))
        assert "<svg" in html

    def test_null_is_labelled_unscored_and_unscored_is_not_an_enum_value(self):
        html = macro("chip(o)", o=None, unscored=UNSCORED)
        assert 'class="chip c-unscored"' in html and "unscored" in html
        assert UNSCORED not in {o.value for o in TaskOutcome}
        assert ("all", *(o.value for o in TaskOutcome), UNSCORED) == OUTCOME_FILTERS

    def test_badge_and_chip_are_different_shapes_in_the_stylesheet(self):
        badge_rule = re.search(r"\.badge \{[^}]*\}", CSS).group(0)
        chip_rule = re.search(r"\.chip \{[^}]*\}", CSS).group(0)
        assert "border-radius: var(--radius-pill)" in badge_rule
        assert "border-radius: var(--radius-chip)" in chip_rule

    def test_every_chip_class_is_styled(self):
        for cls in ("c-passed", "c-failed", "c-edit", "c-unscored"):
            assert f".{cls}" in CSS

    def test_the_test_edit_chip_shows_the_approval_state_and_has_no_pass_colour(self):
        pending = macro("chip(o)", o="passed_with_test_edit", unscored=UNSCORED)
        assert "awaiting sign-off" in pending and "c-passed" not in pending
        approved = macro("chip(o, 'someone', when)", o="passed_with_test_edit", unscored=UNSCORED, when="2026-01-01")
        assert "approved" in approved and 'title="Approved by someone"' in approved


class TestStrip:
    def test_stage_states_are_the_stored_three_plus_two_derived_and_never_passed(self):
        assert set(STATES) == {*TASK_STAGE_STATUSES, "pending", "skipped"}
        assert "passed" not in STATES

    @pytest.mark.parametrize("state", STATES)
    def test_every_state_has_a_style(self, state):
        assert f".st-{state}" in CSS

    def test_every_stage_the_pipeline_writes_maps_to_a_step(self):
        """Read from the pipeline's source, not retyped: a retyped list is how `merge_target` went unmapped."""
        source = (Path(__file__).resolve().parents[2] / "pipeline" / "repolace_pipeline" / "run.py").read_text()
        written = set(re.findall(r'async with _stage\("([a-z_]+)"\)', source))
        assert {"clone", "agent", "merge_target", "finalize"} <= written  # the pattern still finds them
        assert set(STAGE_TO_NODE) == written
        assert set(STAGE_DOING) == written
        assert sum(len(v) for v in NODE_STAGES.values()) == len(STAGE_TO_NODE)  # none is in two steps
        assert list(NODE_STAGES) == list(NODE_LABELS)

    def test_merge_target_failures_show_on_the_pull_request_step(self):
        assert STAGE_TO_NODE["merge_target"] == "pr"


class TestModelNames:
    def test_every_model_in_the_gateway_config_has_a_readable_name(self):
        config = (Path(__file__).resolve().parents[2] / "gateway" / "models.toml").read_text()
        ids = re.findall(r'^litellm_model = "([^"]+)"', config, flags=re.MULTILINE)
        real = [i for i in ids if "CHANGE-ME" not in i and not i.startswith("claude_cli")]
        assert len(real) >= 8
        for model_id in real:
            tail = model_id.rsplit("/", 1)[-1]
            assert tail in MODEL_NAMES, model_id

    def test_an_unknown_model_is_shown_by_its_own_id(self):
        assert model_name("anthropic/claude-sonnet-5-5") == "Claude Sonnet 5.5"
        assert model_name("openai/some-new-model") == "some-new-model"


class TestStopReasons:
    def test_every_stop_reason_has_a_gloss(self):
        assert set(STOP_SHORT) == set(AGENT_STOP_REASONS)
        assert set(STOP_REASON_GLOSS) == set(AGENT_STOP_REASONS)
        assert all(STOP_REASON_GLOSS.values())


class TestTokens:
    def test_the_dark_theme_defines_exactly_the_tokens_the_light_theme_does(self):
        def names(block: str) -> set[str]:
            return set(re.findall(r"(--[a-z0-9-]+):", block))

        root = re.search(r"^:root \{(.*?)\n\}", CSS, flags=re.DOTALL | re.MULTILINE).group(1)
        manual = re.search(r':root\[data-theme="dark"\] \{(.*?)\n\}', CSS, flags=re.DOTALL).group(1)
        auto = re.search(r"prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme=\"light\"\]\) \{(.*?)\n  \}", CSS, flags=re.DOTALL)
        # The public site's shared tokens that no theme redefines (test_site_design.py holds them equal).
        unthemed = {"--muted", "--serif", "--sans", "--mono", "--gutter", "--container", "--ease"}
        colour = {n for n in names(root) if not n.startswith(("--space", "--radius"))} - unthemed
        assert names(manual) == colour
        assert names(auto.group(1)) == colour

    def test_no_template_marks_stored_text_safe_and_none_carries_an_inline_handler_or_style(self):
        for path in TEMPLATES.glob("*.html"):
            text = path.read_text()
            assert "|safe" not in text and "| safe" not in text and "autoescape false" not in text, path.name
            assert not re.search(r'\sstyle="', text), path.name
            assert not re.search(r"\son[a-z]+=", text), path.name
            assert "<script>" not in text, path.name
            assert not re.search(r"https?://(?!www\.w3\.org)", re.sub(r"\{#.*?#\}", "", text, flags=re.DOTALL)), path.name
