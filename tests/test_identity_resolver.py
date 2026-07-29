from pathlib import Path

from gui_rewalk.src.core.visual_traversal.state.resolver import (
    IdentityResolver,
)


class _Registry:
    def __init__(self, paths, exact=()):
        self.paths = paths
        self.exact = tuple(exact)

    def exact_frame_state_ids(self, _shot):
        return self.exact

    def known_path(self, state_id):
        return self.paths.get(state_id)

    def variant_id_of(self, _state_id):
        return ""


class _Judge:
    def __init__(self, choice, reason="evidence"):
        self.choice = choice
        self.last_reason = reason
        self.calls = []

    def which_page(self, shot, candidates, transition=None,
                   current_observation=None):
        self.calls.append({
            "shot": shot,
            "candidates": [item["sid"] for item in candidates],
            "transition": transition,
            "current_observation": current_observation,
        })
        return self.choice


class _SequenceJudge(_Judge):
    def __init__(self, *choices):
        super().__init__("")
        self.choices = iter(choices)

    def which_page(self, shot, candidates, transition=None,
                   current_observation=None):
        self.choice = next(self.choices)
        return super().which_page(
            shot, candidates, transition=transition,
            current_observation=current_observation)


def _descriptor(state_id):
    return {"name": state_id, "targets": []}


def test_unique_exact_frame_resolves_without_vlm(tmp_path):
    judge = _Judge("s1")
    resolver = IdentityResolver(
        registry=_Registry({}, exact=("s1",)),
        state_data={"s1": {}},
        judge=judge,
        descriptor_fn=_descriptor,
    )

    result = resolver.resolve(b"frame")

    assert result.verdict == "known"
    assert result.state_id == "s1"
    assert result.exact is True
    assert judge.calls == []


def test_identity_first_uses_screenshots_without_semantic_observation(tmp_path):
    first = Path(tmp_path) / "s1.png"
    second = Path(tmp_path) / "s2.png"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    judge = _Judge("s2")
    resolver = IdentityResolver(
        registry=_Registry({"s1": str(first), "s2": str(second)}),
        state_data={"s1": {}, "s2": {}},
        judge=judge,
        descriptor_fn=_descriptor,
        local_candidates_fn=lambda _source, _label: ["s2"],
    )

    result = resolver.resolve(
        b"current", source_id="source", clicked_label="open")

    assert result.verdict == "known"
    assert result.state_id == "s2"
    assert judge.calls[0]["candidates"] == ["s2"]
    assert judge.calls[0]["current_observation"] is None


def test_all_valid_differences_are_new(tmp_path):
    screenshot = Path(tmp_path) / "s1.png"
    screenshot.write_bytes(b"first")
    resolver = IdentityResolver(
        registry=_Registry({"s1": str(screenshot)}),
        state_data={"s1": {}},
        judge=_Judge("NEW", "all screenshots differ"),
        descriptor_fn=_descriptor,
    )

    result = resolver.resolve(b"current")

    assert result.verdict == "new"


def test_same_page_persistent_change_resolves_as_new_variant(tmp_path):
    screenshot = Path(tmp_path) / "empty.png"
    screenshot.write_bytes(b"empty")
    resolver = IdentityResolver(
        registry=_Registry({"empty": str(screenshot)}),
        state_data={"empty": {}},
        judge=_Judge("VARIANT:empty", "a created item is now visible"),
        descriptor_fn=_descriptor,
    )

    result = resolver.resolve(b"populated", source_id="empty")

    assert result.verdict == "variant"
    assert result.state_id == "empty"
    assert result.variant is True


def test_local_variant_yields_to_existing_global_same_state(tmp_path):
    local = Path(tmp_path) / "local.png"
    existing = Path(tmp_path) / "existing.png"
    local.write_bytes(b"local")
    existing.write_bytes(b"existing")
    judge = _SequenceJudge("VARIANT:local", "existing")
    resolver = IdentityResolver(
        registry=_Registry({
            "local": str(local),
            "existing": str(existing),
        }),
        state_data={"existing": {}, "local": {}},
        judge=judge,
        descriptor_fn=_descriptor,
        local_candidates_fn=lambda _source, _label: ["local"],
    )

    result = resolver.resolve(
        b"current", source_id="source", clicked_label="return")

    assert result.verdict == "known"
    assert result.state_id == "existing"
    assert [call["candidates"] for call in judge.calls] == [
        ["local"], ["existing"],
    ]


def test_local_variant_is_used_after_other_states_are_ruled_out(tmp_path):
    local = Path(tmp_path) / "local.png"
    other = Path(tmp_path) / "other.png"
    local.write_bytes(b"local")
    other.write_bytes(b"other")
    judge = _SequenceJudge("VARIANT:local", "NEW")
    resolver = IdentityResolver(
        registry=_Registry({
            "local": str(local),
            "other": str(other),
        }),
        state_data={"other": {}, "local": {}},
        judge=judge,
        descriptor_fn=_descriptor,
        local_candidates_fn=lambda _source, _label: ["local"],
    )

    result = resolver.resolve(
        b"current", source_id="source", clicked_label="open")

    assert result.verdict == "variant"
    assert result.state_id == "local"


def test_local_and_global_variant_candidates_are_preserved_for_region_mapping(
        tmp_path):
    local = Path(tmp_path) / "local.png"
    canonical = Path(tmp_path) / "canonical.png"
    local.write_bytes(b"local")
    canonical.write_bytes(b"canonical")
    judge = _SequenceJudge("VARIANT:local", "VARIANT:canonical")
    resolver = IdentityResolver(
        registry=_Registry({
            "local": str(local),
            "canonical": str(canonical),
        }),
        state_data={"canonical": {}, "local": {}},
        judge=judge,
        descriptor_fn=_descriptor,
        local_candidates_fn=lambda _source, _label: ["local"],
    )

    result = resolver.resolve(
        b"current", source_id="source", clicked_label="return")

    assert result.verdict == "variant"
    assert result.state_id == "local"
    assert result.variant_candidates == ("local", "canonical")


def test_judge_failure_stays_unresolved(tmp_path):
    screenshot = Path(tmp_path) / "s1.png"
    screenshot.write_bytes(b"first")
    resolver = IdentityResolver(
        registry=_Registry({"s1": str(screenshot)}),
        state_data={"s1": {}},
        judge=_Judge("UNRESOLVED", "model unavailable"),
        descriptor_fn=_descriptor,
    )

    result = resolver.resolve(b"current")

    assert result.verdict == "unresolved"
    assert "unavailable" in result.reason
