"""Offline contracts for the autonomous natural-language exploration tools."""

from __future__ import annotations

import io

from PIL import Image

from gui_rewalk.src.core.visual_traversal.runtime.autonomous_protocol import (
    ENTRY_REVIEW_SPECIALIST_PROMPT,
    EXPLORE_ENTRY_PROMPT,
    NaturalExplorationMap,
    PAGE_IDENTITY_RESPONSE_SCHEMA,
    PAGE_IDENTITY_SPECIALIST_PROMPT,
    PROTOCOL_PROMPT,
    SURVEY_PAGE_PROMPT,
    protocol_prompt_for,
)


def _png(color: str, size: tuple[int, int] = (100, 80)) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", size, color).save(stream, format="PNG")
    return stream.getvalue()


def _observe(
    natural_map: NaturalExplorationMap,
    name: str,
    *,
    regions=(),
    screenshot: bytes = b"",
) -> None:
    natural_map.observe(
        name=name,
        summary=f"Visible {name}",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=regions,
        screenshot=screenshot,
    )


def _revisit(natural_map: NaturalExplorationMap, name: str) -> None:
    natural_map.observe(
        name=name,
        summary=f"Visible {name}",
        identity="known",
        matched_page_name=name,
        surface_kind="page",
        regions=(),
        screenshot=b"",
    )


def test_prompts_keep_general_identity_and_function_entry_boundaries() -> None:
    assert "临时弹窗、Toast、横幅或局部遮挡不是独立身份结果" in (
        PAGE_IDENTITY_SPECIALIST_PROMPT)
    assert "recent_action" in PAGE_IDENTITY_SPECIALIST_PROMPT
    assert "exact_frame" not in PAGE_IDENTITY_SPECIALIST_PROMPT
    assert "粘性顶栏" in PAGE_IDENTITY_SPECIALIST_PROMPT
    assert "只作语义线索" in PROTOCOL_PROMPT
    assert "具体操作页" in SURVEY_PAGE_PROMPT
    assert "应用内全局或顶级导航" in SURVEY_PAGE_PROMPT
    assert "也必须作为候选登记" in SURVEY_PAGE_PROMPT
    assert "不要填写新 entry_id" in SURVEY_PAGE_PROMPT
    assert "未写入项及其可读原因" in SURVEY_PAGE_PROMPT
    assert "active interaction surface" in SURVEY_PAGE_PROMPT
    assert "始终排除桌面顶栏" in SURVEY_PAGE_PROMPT
    assert "Region 是否成立不取决于" in SURVEY_PAGE_PROMPT
    assert "Region 按共同功能角色的组件组划分" in SURVEY_PAGE_PROMPT
    assert "不是页面中的矩形范围" in SURVEY_PAGE_PROMPT
    assert "同一 Region 可以在多个 Page 上出现" in SURVEY_PAGE_PROMPT
    assert "不等于其下方 Region 已观察完整" in SURVEY_PAGE_PROMPT
    assert "不要求它是已登记 Region" in SURVEY_PAGE_PROMPT
    assert "last_scroll_result" in PROTOCOL_PROMPT
    assert "是否出现新内容、是否到达边界" in PROTOCOL_PROMPT
    assert "不得原样重试" in PROTOCOL_PROMPT
    assert "连续重复相同动作且没有可见变化时必须换方向" in PROTOCOL_PROMPT
    assert "coverage_complete=true" in PROTOCOL_PROMPT
    assert "普通阶段用 screen.name 报告稳定功能位置的 Page 规范名" in (
        PROTOCOL_PROMPT)
    assert "screen.variant" in PROTOCOL_PROMPT
    assert "material Variant" in PROTOCOL_PROMPT
    assert "每轮回复都必须填写一个非空的顶层 reason" in PROTOCOL_PROMPT
    assert "恢复策略交给独立 specialist" in PROTOCOL_PROMPT
    assert "不要直接猜测关闭控件、悬停位置或借用其他界面的" in PROTOCOL_PROMPT
    assert "也不要把干扰登记为应用功能" in PROTOCOL_PROMPT
    assert "没有遮挡、阻止或使当前阶段目标无法可靠判断" in PROTOCOL_PROMPT
    assert "不要为了清理界面而主动关闭" in PROTOCOL_PROMPT
    assert "仅位于不同 Page 不是重新点击的理由" in EXPLORE_ENTRY_PROMPT
    assert "本轮顶层 reason 中说清证据" in EXPLORE_ENTRY_PROMPT
    assert "RegionScan" not in SURVEY_PAGE_PROMPT
    assert "inspect_region" not in SURVEY_PAGE_PROMPT


def test_region_prompts_define_global_reuse_identity() -> None:
    assert "全局去重和入口身份复用" in SURVEY_PAGE_PROMPT
    assert "不是页面中的矩形范围" in SURVEY_PAGE_PROMPT
    assert "入口身份和已验证结果应用到当前 Region" in SURVEY_PAGE_PROMPT
    assert "必须越过外层容器比较内部功能组件" in SURVEY_PAGE_PROMPT
    assert "不要把这个外层槽位提议为共享 Region" in SURVEY_PAGE_PROMPT
    assert "理由必须点名候选签名" in SURVEY_PAGE_PROMPT

    equivalence = protocol_prompt_for(
        "survey_page", "review_region_equivalence")
    assert "全局去重和入口身份复用" in equivalence
    assert "已验证结果应用到当前 Region" in equivalence
    assert "应保留为不同 Region" in equivalence
    assert "必须越过外层容器" in equivalence


def test_protocol_prompt_exposes_only_the_current_stage_contract() -> None:
    survey = protocol_prompt_for("survey_page", "survey_region")
    route = protocol_prompt_for("explore_entry", "route_to_source")
    settlement = protocol_prompt_for(
        "explore_entry", "locate_entry", has_pending_action=True)

    assert "当前阶段是 survey_region" in survey
    assert "survey_memory" in survey
    assert "不要预设顶部/中部/底部或固定段数" in survey
    assert "其他小型 Region" in survey
    record = protocol_prompt_for("survey_page", "record_regions")
    assert "一次 page_update 批量登记" in record
    assert "不要把所有 Region 机械拆成逐个调查轮次" in record
    assert "为每个 Region 取一个" in record
    assert "只划分该 active surface" in record
    assert "提交前逐一删除应用外表面和窗口管理控件" in record
    assert "Region 按共同功能角色的组件组划分" in record
    assert "bbox_1000" not in record
    assert "当前阶段是 record_regions" not in survey

    equivalence = protocol_prompt_for(
        "survey_page", "review_region_equivalence")
    assert "只复核一条新的共享 Region 关系" in equivalence
    assert "全局去重和入口身份复用" in equivalence
    assert "当前阶段是 review_region_equivalence" in equivalence
    assert "当前任务是 survey_page" not in equivalence
    assert "当前阶段是 route_to_source" in route
    assert "当前阶段是 locate_entry" not in route
    assert "若目标当前不可见，留在来源页" in settlement
    assert "通过滚动或与目标 Region 直接相关的局部" in settlement
    assert "先结算 pending_action" in settlement
    assert "同轮附带的下一阶段动作不会执行" in settlement
    assert "容器边缘明显被截断或仍向外延续" in survey
    assert "action=null is not progress" in route
    assert "after screenshot must remain" in settlement
    assert "review_scroll_frontier" not in survey


def test_entry_reviewer_uses_primary_function_candidate_boundary() -> None:
    prompt = ENTRY_REVIEW_SPECIALIST_PROMPT

    assert "目标应用的主要功能" in SURVEY_PAGE_PROMPT
    assert "辅助内容不登记为入口" in SURVEY_PAGE_PROMPT
    assert "本身不执行或配置核心功能" in SURVEY_PAGE_PROMPT
    assert "尚未展开、可能包含未知" in SURVEY_PAGE_PROMPT
    assert "不代表所有" in SURVEY_PAGE_PROMPT
    assert "逐项检查" in SURVEY_PAGE_PROMPT
    assert "独立 Entry Reviewer" in prompt
    assert "主要功能" in prompt
    assert "必须进入" in prompt
    assert "“必须检查”不等于“必须保留”" in prompt
    assert "仅解释" in prompt
    assert "辅助内容，不进入功能图" in prompt
    assert "也属于参考信息" in prompt
    assert "最小化、最大化/还原和关闭" in prompt
    assert "deferred_regions" in prompt
    assert "不能只因现有候选清晰" in prompt
    assert "不要求已存在于 candidates" in prompt
    assert "missed_entries" not in prompt
    assert "不是可见控件的封闭清单" in prompt
    assert "不得声称没有其他入口或覆盖完整" in prompt
    assert "Help" not in prompt
    assert "Clock" not in prompt


def test_observe_registers_natural_page_and_merges_local_control_memory() -> None:
    natural_map = NaturalExplorationMap()
    canonical, issue = natural_map.observe(
        name="  Chats  ",
        summary="Recent conversations",
        identity="new",
        matched_page_name="",
        surface_kind="main",
        regions=[{
            "name": "Conversation list",
            "summary": "Visible recent chats",
            "controls": ["Alice", "New chat", " new CHAT "],
        }],
        screenshot=_png("navy"),
    )

    assert (canonical, issue) == ("Chats", "")

    canonical, issue = natural_map.observe(
        name="ignored known-page label",
        summary="",
        identity="known",
        matched_page_name=" chats ",
        surface_kind="main",
        regions=[
            {
                "name": " conversation LIST ",
                "summary": "",
                "controls": ["Alice", "Bob"],
            },
            {
                "name": "Header",
                "summary": "Page actions",
                "controls": ["Search"],
            },
        ],
        screenshot=_png("orange"),
    )

    assert (canonical, issue) == ("Chats", "")
    shown = natural_map.prompt_view()
    assert shown["current_page"] == "Chats"
    assert shown["pages"] == [{
        "name": "Chats",
        "summary": "Recent conversations",
        "surface_kind": "main",
        "identity_status": "known",
            "variants": [{
                "name": "default",
                "visible_predicates": [],
            }],
    }]
    assert "regions" not in shown["pages"][0]
    details = natural_map.serializable()["page_details"][0]
    assert details["name"] == "Chats"
    assert details["regions"] == [
        {
            "name": "Conversation list",
            "summary": "Visible recent chats",
            "controls": ["Alice", "New chat", "Bob"],
        },
        {
            "name": "Header",
            "summary": "Page actions",
            "controls": ["Search"],
        },
    ]


def test_known_revisit_keeps_private_page_id_stable_and_out_of_prompt() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Settings", screenshot=_png("navy"))
    first_page_id = natural_map.page_id("Settings")

    _revisit(natural_map, "Settings")

    assert first_page_id == "auto_page_1"
    assert natural_map.page_id("settings") == first_page_id
    assert "internal_page_id" not in natural_map.prompt_view()["pages"][0]


def test_internal_route_hint_returns_natural_control_steps_from_current_page() -> None:
    natural_map = NaturalExplorationMap()
    for page_name in ("Chats", "Contact picker", "New conversation"):
        _observe(natural_map, page_name)
    _revisit(natural_map, "Chats")
    natural_map.connect("Chats", "Contact picker", "CLICK", "New chat")
    natural_map.connect(
        "Contact picker", "New conversation", "CLICK", "Alice")

    assert natural_map.route_hint(" new CONVERSATION ") == [
        {
            "from": "Chats",
            "via": "New chat",
            "action": "CLICK",
            "to": "Contact picker",
            "provenance": "observed",
        },
        {
            "from": "Contact picker",
            "via": "Alice",
            "action": "CLICK",
            "to": "New conversation",
            "provenance": "observed",
        },
    ]


def test_route_is_internal_and_unknown_tools_report_public_map_tools() -> None:
    natural_map = NaturalExplorationMap()
    _revisit(natural_map, "Chats")
    _observe(natural_map, "Settings")
    _observe(natural_map, "Chats")

    assert natural_map.route_hint("Settings") == []
    route_tool = natural_map.call_tool("route_to", {}, b"")
    unknown = natural_map.call_tool("do_everything", {}, b"")

    assert route_tool.status == "unknown_tool"
    assert unknown.status == "unknown_tool"
    assert "do_everything" not in unknown.data["known_tools"]
    assert set(unknown.data["known_tools"]) == {
        "page_identity", "report_record_error", "finish_exploration",
    }


def test_unreachable_evidence_is_stored_under_its_registered_page() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Settings")

    issues = natural_map.record_unreachable_evidence([{
        "page_name": "Settings",
        "entry_id": "",
        "subject": "Developer options",
        "evidence": "Three distinct visible routes returned to Settings.",
    }])

    details = natural_map.serializable()["page_details"][0]
    assert issues == []
    assert details["unreachable_evidence"] == [{
        "page_name": "Settings",
        "entry_id": "",
        "subject": "Developer options",
        "evidence": "Three distinct visible routes returned to Settings.",
    }]


def test_report_record_error_marks_dispute_without_mutating_map() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Chats")

    evidence = natural_map.call_tool("report_record_error", {
        "kind": "page_identity",
        "subject": "Chats",
        "observed_problem": "The foreground dialog was merged into the page.",
        "proposed_correction": "Keep the dialog as a separate surface.",
    }, b"")

    assert evidence.status == "reported"
    assert "账本未修改" in evidence.data["feedback"]
    assert "继续决策时仍以当前账本为准" in evidence.data["feedback"]
    assert "Chats" in evidence.data["feedback"]
    assert "report_id" not in evidence.data
    assert natural_map.prompt_view()["pages"][0]["name"] == "Chats"
    assert natural_map.prompt_view()["record_errors"][0]["subject"] == "Chats"


def test_page_identity_receives_current_frame_map_and_returns_evidence() -> None:
    natural_map = NaturalExplorationMap()
    representative = _png("navy")
    _observe(natural_map, "Chats", screenshot=representative)
    current = _png("blue")
    requests = []

    def resolver(request):
        requests.append(request)
        return {
            "status": "known",
            "matched_page_name": "Chats",
            "surface_kind": "page",
            "summary": "The chat list is visible.",
            "supporting_evidence": ["same navigation and list layout"],
            "conflicting_evidence": ["different message preview"],
            "checked_candidates": ["Chats"],
            "reason": "Dynamic content changed but the operable page did not.",
        }

    evidence = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": ["chats"],
            "proposed_new_name": "Conversation list",
            "reason": "The visible rows changed.",
        },
        current,
        page_identity_resolver=resolver,
        identity_feedback={
            "decision": "reject", "reason": "wrong overlay",
            "correction": "compare the foreground dialog",
        },
        page_identity_context={
            "source_page": "Home",
            "via_control": "Open chats",
            "source_neighbors": [{"from": "Home", "to": "Chats"}],
        },
    )

    assert evidence.status == "known"
    assert evidence.data == {
        "page_name": "Chats",
        "matched_page_name": "Chats",
        "variant_name": "default",
        "variant_identity": "known",
        "visible_predicates": [],
        "surface_kind": "page",
        "summary": "The chat list is visible.",
        "supporting_evidence": ["same navigation and list layout"],
        "conflicting_evidence": ["different message preview"],
        "checked_candidates": ["Chats"],
        "reason": "Dynamic content changed but the operable page did not.",
    }
    assert requests[0]["current_screenshot"] == current
    assert requests[0]["registered_pages"][0]["variants"][0][
        "representative_screenshot"] == representative
    assert requests[0]["registered_page_count"] == 1
    assert requests[0]["arrival_context"]["source_page"] == "Home"
    assert requests[0]["arrival_context"]["via_control"] == "Open chats"
    assert "specialist_prompt" not in requests[0]
    assert requests[0]["previous_tool_feedback"]["correction"] == (
        "compare the foreground dialog")


def test_staged_page_identity_hides_variants_until_page_is_selected() -> None:
    natural_map = NaturalExplorationMap()
    natural_map.observe(
        name="Alarms",
        summary="Alarm list",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=_png("red"),
        variant_name="empty_state",
        variant_identity="new",
    )
    natural_map.observe(
        name="Timer",
        summary="Timer setup",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=_png("blue"),
        variant_name="initial_state",
        variant_identity="new",
    )
    requests = []

    def page_resolver(request):
        requests.append(request)
        return {
            "status": "known",
            "page_name": "Timer",
            "matched_page_name": "Timer",
            "surface_kind": "page",
            "summary": "Timer setup is visible.",
            "supporting_evidence": ["Timer navigation is selected."],
            "conflicting_evidence": [],
            "checked_candidates": ["Alarms", "Timer"],
            "reason": "The stable Timer page anchors match.",
        }

    page_result = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": ["Alarms", "Timer"],
            "proposed_new_name": "Timer",
            "reason": "Resolve the landing Page.",
        },
        _png("cyan"),
        page_identity_resolver=page_resolver,
        page_identity_context={"identity_stage": "page"},
    )

    assert page_result.status == "known"
    assert page_result.data["page_name"] == "Timer"
    assert page_result.data["variant_name"] == ""
    assert all("variants" not in page for page in requests[0]["registered_pages"])

    def variant_resolver(request):
        requests.append(request)
        return {
            "variant_name": "initial_state",
            "variant_identity": "known",
            "visible_predicates": ["Select Duration is visible."],
            "supporting_evidence": ["The duration picker matches."],
            "conflicting_evidence": [],
            "checked_candidates": ["initial_state"],
            "reason": "The registered Timer initial state matches.",
        }

    variant_result = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": [],
            "proposed_new_name": "",
            "reason": "Resolve the selected Page Variant.",
        },
        _png("cyan"),
        page_identity_resolver=variant_resolver,
        page_identity_context={
            "identity_stage": "variant",
            "selected_page": {
                "page_name": "Timer",
                "identity": "known",
            },
        },
    )

    assert variant_result.status == "known"
    assert variant_result.data["page_name"] == "Timer"
    assert variant_result.data["variant_name"] == "initial_state"
    assert [
        page["page_name"] for page in requests[1]["registered_pages"]
    ] == ["Timer"]
    assert [
        item["variant_name"]
        for item in requests[1]["registered_pages"][0]["variants"]
    ] == ["initial_state"]


def test_new_page_variant_stage_has_no_registered_variant_candidates() -> None:
    natural_map = NaturalExplorationMap()
    natural_map.observe(
        name="Alarms",
        summary="Alarm list",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=_png("red"),
        variant_name="empty_state",
        variant_identity="new",
    )
    requests = []

    def resolver(request):
        requests.append(request)
        return {
            "variant_name": "initial_state",
            "variant_identity": "new",
            "visible_predicates": ["The stopwatch controls are visible."],
            "supporting_evidence": ["No Variant exists on this new Page."],
            "conflicting_evidence": [],
            "checked_candidates": [],
            "reason": "This is the new Page's initial material Variant.",
        }

    result = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": [],
            "proposed_new_name": "",
            "reason": "Resolve the new Page's initial Variant.",
        },
        _png("green"),
        page_identity_resolver=resolver,
        page_identity_context={
            "identity_stage": "variant",
            "selected_page": {
                "page_name": "Stopwatch",
                "identity": "new",
            },
        },
    )

    assert requests[0]["registered_pages"] == []
    assert result.status == "new"
    assert result.data["page_name"] == "Stopwatch"
    assert result.data["variant_name"] == "initial_state"


def test_page_identity_has_no_interruption_identity_status() -> None:
    statuses = PAGE_IDENTITY_RESPONSE_SCHEMA["properties"]["status"]["enum"]

    assert statuses == ["known", "new", "uncertain"]
    assert PAGE_IDENTITY_RESPONSE_SCHEMA["properties"]["reason"][
        "minLength"
    ] == 1
    assert PAGE_IDENTITY_RESPONSE_SCHEMA["properties"]["variant_identity"][
        "enum"
    ] == ["known", "new", "uncertain"]
    assert "不负责识别、分类或关闭临时弹窗" in PAGE_IDENTITY_SPECIALIST_PROMPT


def test_page_identity_without_reason_is_returned_as_uncertain() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Chats", screenshot=_png("navy"))

    evidence = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": ["Chats"],
            "proposed_new_name": "",
            "reason": "Check whether the dynamic chat list is the known Page.",
        },
        _png("orange"),
        page_identity_resolver=lambda _request: {
            "status": "known", "page_name": "Chats", "reason": "",
        },
    )

    assert evidence.status == "uncertain"
    assert evidence.data["reason"] == (
        "独立 Page Identity specialist 没有说明判断依据，页面身份保持未决。"
    )


def test_page_identity_allows_clear_root_page_without_old_candidates() -> None:
    requests = []

    def resolver(request):
        requests.append(request)
        return {
            "status": "new",
            "page_name": "Chats",
            "matched_page_name": "",
            "surface_kind": "page",
            "summary": "The initial chat list is visible.",
            "supporting_evidence": ["Chats title and chat list are visible."],
            "conflicting_evidence": [],
            "checked_candidates": [],
            "reason": "No page is registered yet and the foreground is clear.",
        }

    evidence = NaturalExplorationMap().call_tool(
        "page_identity",
        {
            "suspected_pages": ["Chats"],
            "proposed_new_name": "Chats",
            "reason": "Register the initial page.",
        },
        _png("white"),
        page_identity_resolver=resolver,
    )

    assert evidence.status == "new"
    assert evidence.data["page_name"] == "Chats"
    assert requests[0]["registered_page_count"] == 0
    assert requests[0]["registered_pages"] == []
    assert "specialist_prompt" not in requests[0]


def test_unknown_suspected_names_fall_back_to_registered_pages() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Chats", screenshot=_png("navy"))
    requests = []

    def resolver(request):
        requests.append(request)
        return {
            "status": "known",
            "page_name": "Chats",
            "matched_page_name": "Chats",
            "surface_kind": "page",
            "summary": "The Chats page is visible.",
            "supporting_evidence": [],
            "conflicting_evidence": [],
            "checked_candidates": ["Chats"],
            "reason": "The registered Chats page matches.",
        }

    evidence = natural_map.call_tool(
        "page_identity",
        {
            "suspected_pages": ["unregistered alias"],
            "proposed_new_name": "Chats copy",
            "reason": "Resolve the landing.",
        },
        _png("blue"),
        page_identity_resolver=resolver,
    )

    assert evidence.status == "known"
    assert [item["page_name"] for item in requests[0]["registered_pages"]] == [
        "Chats"
    ]


def test_page_identity_without_resolver_is_honestly_uncertain() -> None:
    evidence = NaturalExplorationMap().call_tool(
        "page_identity",
        {
            "suspected_pages": [],
            "proposed_new_name": "Home",
            "reason": "No registered page appears to match.",
        },
        _png("white"),
    )

    assert evidence.status == "uncertain"
    assert evidence.data["page_name"] == ""
    assert "no model was called" in evidence.data["reason"]


def test_unresolved_identity_and_duplicate_new_name_do_not_pollute_map() -> None:
    natural_map = NaturalExplorationMap()
    _observe(natural_map, "Chats")

    _name, issue = natural_map.observe(
        name="Maybe Chats", summary="unclear", identity="uncertain",
        matched_page_name="Chats", surface_kind="page", regions=(),
        screenshot=_png("gray"))
    assert "uncertain" in issue
    assert natural_map.prompt_view()["current_page"] == ""
    assert len(natural_map.prompt_view()["pages"]) == 1

    _name, issue = natural_map.observe(
        name=" chats ", summary="different surface", identity="new",
        matched_page_name="", surface_kind="dialog", regions=(),
        screenshot=_png("black"))
    assert "existing natural name" in issue
    assert len(natural_map.prompt_view()["pages"]) == 1


def test_material_variants_are_page_scoped_and_fail_closed() -> None:
    natural_map = NaturalExplorationMap()
    page_name, issue = natural_map.observe(
        name="World",
        summary="World clock",
        identity="new",
        matched_page_name="",
        surface_kind="page",
        regions=(),
        screenshot=_png("white"),
        variant_name="world.empty",
        variant_identity="new",
        visible_predicates=["City list is empty"],
    )
    assert (page_name, issue) == ("World", "")
    first_id = natural_map.variant_id("World", "world.empty")

    page_name, issue = natural_map.observe(
        name="World",
        summary="World clock",
        identity="known",
        matched_page_name="World",
        surface_kind="dialog",
        regions=(),
        screenshot=_png("blue"),
        variant_name="world.add_dialog",
        variant_identity="new",
        visible_predicates=["City search input is visible"],
    )
    assert (page_name, issue) == ("World", "")
    second_id = natural_map.variant_id("World", "world.add_dialog")
    assert first_id and second_id and first_id != second_id
    assert len(natural_map.pages["World"]["variants"]) == 2
    assert "identity_status" not in natural_map.variant_facts(
        "World", "world.add_dialog")
    assert natural_map.variant_id("World", "world.unknown") == ""
    assert natural_map.variant_facts("World", "world.unknown") == {}


    _page_name, duplicate_issue = natural_map.observe(
        name="World",
        summary="World clock",
        identity="known",
        matched_page_name="World",
        surface_kind="dialog",
        regions=(),
        screenshot=_png("blue"),
        variant_name="world.add_dialog",
        variant_identity="new",
        visible_predicates=["City search input is visible"],
    )
    assert "reuses an existing natural name" in duplicate_issue
    assert len(natural_map.pages["World"]["variants"]) == 2

    _page_name, unknown_issue = natural_map.observe(
        name="World",
        summary="World clock",
        identity="known",
        matched_page_name="World",
        surface_kind="page",
        regions=(),
        screenshot=_png("green"),
        variant_name="world.unknown",
        variant_identity="known",
        visible_predicates=["Unknown state"],
    )
    assert "known variant is not registered" in unknown_issue
    assert len(natural_map.pages["World"]["variants"]) == 2


def test_page_map_does_not_bind_identity_by_screenshot_bytes() -> None:
    natural_map = NaturalExplorationMap()
    screenshot = _png("blue")
    _observe(natural_map, "Chats", screenshot=screenshot)

    assert not hasattr(natural_map, "exact_frame_page")
