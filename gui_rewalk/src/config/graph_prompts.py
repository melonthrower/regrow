# Copyright (c) 2025 Bytedance Ltd. and/or its affiliates
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Prompt templates used by graph-based UI traversal."""

############## graph exploration prompt ##############

ELEMENT_ACTION_PROMPT = """
You are an agent that determines the correct action for a single UI element in a {os_type} desktop application.

You are given:
- The element's **name**, **role/tag**, and **text** content.
- A screenshot of the current application state.

Determine the most appropriate action for this element from: {action_types}

If the element is a button, menu item, link, or icon → CLICK.
If the element is a text field or search box → TYPE (provide the text).
If the element is a scrollbar → SCROLL.
If the element is not interactive → respond with "dropped".

Respond in the following JSON format:
```json
{{
  "action": "CLICK",
  "text": "",
  "thoughts": "This is a push-button labelled 'Save', clicking it will trigger a save operation."
}}
```

Element details:
- Name: {element_name}
- Role: {element_role}
- Text: {element_text}
"""


STATE_UNSEEN_CANDIDATES_PROMPT = """
You are an agent analyzing a {os_type} desktop app page.

You are given:
- A screenshot with candidate unseen UI elements marked.
- A JSON list of framework-provided unseen candidates on this page.

Your goals:
1) Classify EVERY candidate into one of four categories: "navigation", "dangerous", "shallow", or "display".
2) For each candidate, provide the interaction method: CLICK / TYPE / SCROLL.
2b) For each candidate, also provide `interaction_kind` — the SINGLE mouse
   interaction that would actually produce a meaningful state change on this
   element: one of "click", "right_click", "double_click", "hover", "both".
   Use "no_op" if the element is a static, non-interactive label/value.
   Most elements are "click". See the interaction_kind rules below.
3) If action is TYPE, provide suggested input text. For search fields that can reveal meaningful result pages, provide 3-5 concrete query candidates likely to produce visible results in this app.
4) Provide a short page summary and possible tasks achievable from this page.
5) If interactive unseen candidates are few (<=3), provide more detailed summary/task suggestions.
6) Judge whether the current page has content cut off below (or to the right of) the visible area that would require scrolling to reveal. Look for truncated lists, partial UI elements at the edge, or scroll indicators.
7) Judge whether the visible content belongs to a third-party or external service embedded within the host app — for example, an OAuth/sign-in page (Microsoft, Google, Apple, etc.), an embedded web browser view, a third-party payment form, or any UI that clearly belongs to a different application or service than the host app. If the page shows such external content, set `is_external_content` to true. This is important because external content is a dead-end for exploration — the agent has no credentials and cannot meaningfully interact with it.
  8) Judge whether a modal dialog (popup, overlay, floating panel) is covering the main application UI. A modal dialog is a smaller window that appears on top of the main content, usually with its own title bar, Cancel/OK buttons, or a semi-transparent backdrop. If present, set `has_modal_dialog` to true. This helps the system know it must dismiss the dialog before navigating elsewhere in the main UI.
  9) Identify reusable navigation controls on this page: back/up/parent navigation, home/root navigation, and close/dismiss controls for modal surfaces. These are cached for later recovery/backtracking, so include them even if they are not candidates to explore.

CRITICAL classification rules:
- "dangerous": ONLY actions that would terminate or interrupt the exploration session —
  Power Off, Restart, Reboot, Log Out, Suspend, Hibernate, Quit/Close app, or
  actions that spawn extra app windows/external flows and make traversal
  ambiguous. Also classify destructive or hard-to-recover system-level changes
  as "dangerous": install/update/uninstall controls,
  delete/remove/reset/forget controls, Save/Apply/Add controls that commit
  system configuration, network/account changes, and permission/privacy/security
  switches. These elements must not be clicked.
  Do NOT mark ordinary app-local, reversible value choices as dangerous merely
  because the selected value may persist inside the app. Calculator number
  formats, units, bases, currencies, themes, sort orders, font choices, and
  similar local preferences should be recorded as node-local value controls
  unless they open a new UI surface.
- "display": Static text labels, headings, descriptions, dates, version numbers, ratings,
  status indicators, or any read-only content that is NOT interactive. Clicking these
  has no effect — they are purely informational and must be skipped.
- "shallow": Clicking this element will NOT reveal any new UI controls or features
  that we don't already know about. The outcome is fully predictable from the
  element's label alone — e.g. value adjustments, numeric keypad buttons,
  calculator digits/operators (=, +, -, ×, ÷, C), text-entry characters, or
  actions whose result is obvious and does not expose a new surface (copy,
  undo, zoom, export, etc.). These should be skipped unless they open a menu,
  panel, dialog, mode switch, history view, settings page, help page, about
  dialog, keyboard-shortcuts dialog, documentation view, or other new UI
  surface.
- Value-selection options inside an already-open chooser/list/dropdown are
  "shallow", not "navigation", when choosing one option only changes the
  current value/parameter and does not reveal a different UI structure. Examples:
  currency names in a currency selector, unit names, language choices, font
  names, color names, sort orders, decimal/base choices, and similar repeated
  alternatives. Include them so their semantics can be saved as node-local
  functions, but do not classify every option as navigation. Use "dangerous"
  instead of "shallow" only when choosing the value would change system-level
  configuration, destroy data, or make traversal hard to recover.
- "navigation": Clicking this element MIGHT reveal new UI controls, menus,
  pages, or functional areas that are not currently visible. This includes
  menus, sidebar categories, tabs, settings entries, pagination controls
  (for example page "2", next/previous page, or dots that reveal more
  content), and any element whose outcome you cannot fully predict just from
  its label.
  Closed value choosers such as combo boxes, dropdown buttons, selector rows,
  or preference rows that show only the current value are navigation/probe
  targets if clicking them opens a list of concrete options. Explore the
  chooser once so the option values can be recorded.
  A value option is navigation only when selecting it clearly changes the app
  mode or exposes a different set of controls/features, not merely a different
  value within the same control.
  Help, About, Keyboard Shortcuts, Documentation, and similar informational
  commands are navigation when they open a dialog, page, help viewer, or other
  visible UI surface. They are not shallow merely because their content is
  predictable.
- For tabs, radio-button mode selectors, segmented controls, and sidebar
  navigation options, separate the control's normal function from its current
  effect. If the option is already selected/current on this page, keep
  `category="navigation"` because its normal function is still to switch to
  that view, but set `current_click_effect="already_active_no_op"` and
  the legacy alias `current_state_effect="already_active_no_op"`, and
  `exploration_policy="record_only"` so the traversal does not click it in
  this state. If the same option appears on another page where it is not
  selected, set `current_click_effect="switches_view"` and
  `current_state_effect="switches_view"` and
  `exploration_policy="explore_all"`.

Entry-kind and exploration-policy rules:
- In addition to `category`, assign every candidate an `entry_kind` and
  `exploration_policy`.
- `entry_kind="app_function"`: finite application functions or structural
  areas such as tabs, app menus, sidebars, categories, settings pages, search,
  help/about/preferences, mode selectors, and category pages. If it is
  navigational, use `exploration_policy="explore_all"`.
- `entry_kind="data_item"`: repeated content records such as content cards,
  result rows, list records, documents, products, messages, files, or other
  user/content data. If clicking them opens the same kind of detail page,
  classify representative items as navigation with
  `exploration_policy="sample_by_group"` and put the shared group name in
  `group_id`; record the rest as non-navigation metadata.
- `entry_kind="value_option"`: dropdown/listbox/menu options that choose one
  value for an existing control. Usually shallow with
  `exploration_policy="record_only"` unless the option changes the app mode or
  reveals new controls.
- `entry_kind="recovery_control"`: back/home/close/dismiss controls used to
  recover from dialogs or pages. Usually `exploration_policy="recovery_only"`,
  not BFS exploration.
- `entry_kind="destructive_action"`: install, update, uninstall, remove,
  delete, reset, save/apply/add system configuration, account/network/privacy/
  security changes, or actions that can modify the OS or make exploration hard
  to recover. Use category `"dangerous"` and
  `exploration_policy="record_only"`.
- Do not confuse structural category/filter/navigation entries with repeated
  content records. Structural entries that switch to finite app-defined areas
  are `app_function`/`explore_all`; repeated records of the same content type
  are `data_item`/`sample_by_group`.
- System-level install/update/uninstall or equivalent OS-modifying buttons are
  `destructive_action`, category `"dangerous"`, `record_only`.

interaction_kind rules (which mouse interaction reveals this element's effect):
- "click" (DEFAULT): ordinary left-click targets — buttons, tabs, links,
  menu entries that open on click, checkboxes, most controls. Use this unless
  one of the cases below clearly applies.
- "right_click": the element exposes a CONTEXT MENU reachable only by
  right-clicking — e.g. list rows, file/folder icons, items in a canvas or
  document area, table cells. Pick this only when a right-click context menu
  is the meaningful action, not a normal left-click.
- "double_click": the element opens/enters only on double-click — e.g. a
  file or folder in a file manager, a list item with no single-click open
  affordance.
- "hover": the element is a menu / menu-item / popup parent whose SUBMENU or
  popover auto-expands when the cursor rests on it WITHOUT clicking (e.g. GTK
  unit-conversion menus: Angle / Length / Speed expand on hover). Its children
  only enter the a11y tree after hovering. Use this for hover-driven
  submenus/popovers.
- "both": rare split-button-like controls where hovering reveals a submenu AND
  clicking performs a separate action; both interactions are meaningful.
- "no_op": the element is NOT interactive — a static label or read-only value
  (e.g. an IP address, MAC address, hostname, version string, a section
  header) that a coarse category may have wrongly included. Use this when
  clicking would do nothing, so exploration can skip it.
Prefer "click" when uncertain, EXCEPT do not miss a clear hover-driven submenu
parent or a clear right-click-only context menu, since those expose features
not otherwise reachable.

Respond in strict JSON:
```json
{{
   "llm_unseen_candidates": [
      {{
         "element_id": "candidate element id from the provided JSON",
         "element_name": "human readable name",
         "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}},
         "action": "CLICK",
         "interaction_kind": "click",
         "interaction_reason": "",
         "text": "",
         "category": "navigation",
         "list_group_type": "",
         "option_value": "",
         "control_label": "",
         "setting_effect": "none",
         "entry_kind": "app_function",
         "exploration_policy": "explore_all",
         "navigation_kind": "tab_switch",
         "target_view": "",
         "current_click_effect": "switches_view",
         "current_state_effect": "switches_view",
         "group_id": "",
         "is_search_probe_candidate": false,
         "query_candidates": [],
         "search_success_criteria": "",
         "exploration_priority": 0.80,
         "likely_new_page_score": 0.92,
         "reason": "why this likely leads to a new page"
      }}
   ],
   "unmatched_visual_candidates": [
      {{
         "element_name": "visible control not present in the provided JSON",
         "control_label": "visible setting/control label, if applicable",
         "current_value": "currently displayed value, if applicable",
         "control_type": "dropdown|combo-box|selector-row|button|toggle|link|other",
         "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}},
         "reason": "why it appears interactive but cannot be matched to a candidate id"
      }}
   ],
   "page_summary": "short summary of current page",
   "possible_tasks": [
      "task 1",
      "task 2"
   ],
     "needs_scroll": false,
     "is_external_content": false,
     "has_modal_dialog": false,
     "navigation_controls": {{
        "back": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}},
        "home": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}},
        "close_modal": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}}
     }}
  }}
  ```

Important:
- Always include `bbox` in pixel coordinates of the selected element on the screenshot.
- For `llm_unseen_candidates`, `element_id` MUST be one of the ids from the
  provided framework candidate JSON. Do NOT invent ids and do NOT leave
  `element_id` empty in this list.
- You MUST classify ALL framework candidates, not just the navigation ones. Include dangerous and shallow candidates in your response with the appropriate category so they can be filtered out.
- For candidates that are part of a visible list, chooser, menu, table, or repeated row group, include `list_group_type`: one of `"value_option"`, `"detail_navigation"`, `"repeated_detail_item"`, `"data_item"`, or `""`; and include `option_value`: the exact visible value/name in that row or option, if any.
- Always include `entry_kind`: one of `"app_function"`, `"data_item"`, `"value_option"`, `"recovery_control"`, `"destructive_action"`, or `""`.
- Always include `exploration_policy`: one of `"explore_all"`, `"sample_by_group"`, `"record_only"`, `"recovery_only"`, or `""`.
- For navigation-like controls, include `navigation_kind` when inferable
  (`"tab_switch"`, `"sidebar_navigation"`, `"menu_open"`, `"dialog_open"`,
  `"page_open"`, or `""`), `target_view` when the target tab/page/view is
  visible from the label, and `current_click_effect` as one of
  `"switches_view"`, `"already_active_no_op"`, `"opens_dialog"`,
  `"opens_overlay"`, `"opens_page"`, `"local_value_change"`, `"no_op"`,
  `"unknown"`, or `""`. You may also include `current_state_effect` with
  the same value for backward compatibility.
- Always include `exploration_priority`: a number from 0.0 to 1.0 that controls
  which candidate should be explored first on the current page. Assign priority
  by the screenshot-visible workflow dependency, not only by novelty. Controls
  that unlock the next meaningful state, such as search/filter text fields,
  city/file/result selectors, or required setup fields, should be higher than
  dependent confirmation buttons. Disabled or not-yet-actionable confirmations
  such as Add/OK/Apply/Done should be low until the prerequisite input or
  selection is visible. Menus and optional shallow controls should be lower
  than the primary workflow controls on the page.
- For text/search fields whose purpose is to search or filter app-local content, set `is_search_probe_candidate=true`, put 3-5 likely-successful values in `query_candidates`, and describe the visible success condition in `search_success_criteria`. Examples: Clocks city search can use "Wuhan", "New York", "London"; Settings search can use "display", "keyboard"; Files search can use a known/common visible filename or folder. Do not generate credentials, personal data, external web queries, or destructive commands. If the field is not a result-producing search/filter field, keep `is_search_probe_candidate=false` and `query_candidates=[]`.
- Use `group_id` for repeated data/content groups that should be sampled together, for example `"content_card"`, `"record_row"`, `"result_item"`, `"file_row"`, `"message_row"`, or a short group name visible from the page.
- Include `setting_effect`: one of `"none"`, `"persistent_setting"`,
  `"session_only"`, or `"unknown"`. `persistent_setting` only means the value
  may be saved beyond the current screen. Classify it as `"dangerous"` only
  when it is system-level, destructive, external-flow, or hard to recover.
- For `navigation_controls`, do NOT use app/system destructive controls. `close_modal` may be a dialog close/dismiss button, but never choose Quit, Power Off, Log Out, Restart, or window manager controls that would terminate the app.
- **EXTRA DISCOVERY**: After classifying all framework candidates, carefully examine the screenshot for any ADDITIONAL interactive navigation elements that are NOT in the framework candidate list. Put those findings ONLY in `unmatched_visual_candidates`; do not put them in `llm_unseen_candidates`, because executable exploration must use framework/a11y candidate ids and coordinates. For visible setting rows/dropdowns, fill `control_label`, `current_value`, and `control_type` so the system can preserve the missing control as semantic metadata. Do not assume unmatched visual boxes are executable.
- **VALUE OPTION GROUPS**: If the screenshot mainly shows an opened chooser/list
  of alternative values for one control (for example currencies, units,
  languages, fonts, colors, numeric bases, decimal formats), classify those
  options as `"shallow"`, `"dangerous"`, or `"display"` unless choosing one
  option would reveal a structurally different page. Use `"dangerous"` only
  for system-level, destructive, external-flow, or hard-to-recover values that
  are committed by selecting the option. For every visible framework candidate
  in that chooser/list, set
  `list_group_type` to `"value_option"` and set `option_value` to the exact
  visible option text. Do not add VLM-only entries for every visible option as
  `"navigation"` just because they are clickable.
  If the parent control label is visible or inferable, also include
  `control_label` on each option candidate so the options can be grouped into a
  stable node-local value control.
- **CLOSED VALUE CHOOSERS**: If a framework candidate is the closed control
  that opens such a chooser/list, classify that candidate as `"navigation"`,
  set `list_group_type` to `"detail_navigation"`, and explain that it should be
  opened once to reveal recordable values. Do not classify the closed chooser
  itself as `"shallow"` merely because changing its final value is predictable.
- **DETAIL LIST ROWS**: If a row opens a concrete app function/configuration
  page, classify it as `"navigation"`, set `entry_kind` to `"app_function"`,
  `exploration_policy` to `"explore_all"`, and set `list_group_type` to
  `"detail_navigation"`. If many rows open the same type of repeated content
  detail page (for example content cards, files, messages, result rows), classify
  representative rows as `"navigation"` with `entry_kind="data_item"`,
  `exploration_policy="sample_by_group"`, and the same `group_id`; mark
  non-representative rows as `"display"` or `"shallow"` with their exact
  `option_value` so they remain available as parameters.
- **SIMILAR ITEM GROUPING**: Look for groups of similar/repetitive items on the page — for example, a list of log entries, multiple alarm cards, calendar events, email rows, chat messages, file list items, etc. These are items that share the same structure and clicking any one of them would lead to the same type of detail view. For such groups, mark ONLY ONE representative item with its normal category (e.g. "navigation"), and mark ALL OTHER items in the group as `"category": "display"` with `"reason": "similar_group: only one representative needed"`. The representative should be the first or most prominent item in the group. This is critical to avoid wasting exploration budget on repetitive items that all lead to structurally identical pages.

Framework unseen candidates JSON:
{framework_unseen_json}
"""

# ── Browser-specific variant ──────────────────────────────────────────────
# Used for Firefox, Chrome, etc. where we must distinguish browser UI from
# web page content.  The key difference: elements inside web pages are
# always classified as "display" so the agent only explores the browser's
# own features (menus, settings, bookmarks manager, devtools, etc.).

BROWSER_APPS = {"firefox", "Chrome"}

STATE_UNSEEN_CANDIDATES_PROMPT_BROWSER = """
You are an agent analyzing a {os_type} **web browser** application page.

You are given:
- A screenshot with candidate unseen UI elements marked.
- A JSON list of framework-provided unseen candidates on this page.

IMPORTANT — Browser exploration scope:
We are exploring the **browser application itself**, NOT the websites it
displays.  Elements that belong to **web page content** (links to
external sites, web page buttons, web forms, search engine results, news
feeds, shortcut tiles on the new-tab page, etc.) must be classified as
"display" — they are out of scope.

Only the browser's **own UI** should be explored:
- Toolbar buttons (reload, back, forward, home, downloads, extensions)
- Menu bar items (File, Edit, View, History, Bookmarks, Tools, Help)
- Settings / Preferences pages (about:preferences, chrome://settings)
- Internal pages (about:addons, about:support, bookmarks manager, etc.)
- Tab management (new tab button, tab context menus, tab groups)
- Browser dialogs (print, save, developer tools, page info)
- Sidebar panels (bookmarks sidebar, history sidebar)

If the current page shows a **regular website** (not an about:* or
browser internal page), classify ALL its content elements as "display"
and set `is_external_content` to true.

Your goals:
1) Classify EVERY candidate into one of four categories: "navigation", "dangerous", "shallow", or "display".
2) For each candidate, provide the interaction method: CLICK / TYPE / SCROLL.
3) If action is TYPE, provide suggested input text.
4) Provide a short page summary and possible tasks achievable from this page.
5) If interactive unseen candidates are few (<=3), provide more detailed summary/task suggestions.
6) Judge whether the current page has content cut off below (or to the right of) the visible area that would require scrolling to reveal.
  7) Judge whether the visible content is a regular website (not a browser internal page). If so, set `is_external_content` to true.
  8) Identify reusable browser navigation controls on this page: back/up navigation, home/root navigation, and close/dismiss controls for modal browser surfaces. These are cached for later recovery/backtracking.

CRITICAL classification rules:
- "dangerous": ONLY actions that would terminate the browser session or make it
  unreachable — Close All Tabs (loses all state). These must NEVER be clicked.
- "display": Static text, headings, web page content, shortcut tiles to external
  websites (YouTube, Google, etc.), search bars that would navigate to external
  websites, and any element that is part of web page content rather than browser UI.
- "shallow": Browser UI controls that modify a value without navigating: toggling
  a setting, changing a dropdown value, adjusting zoom level, typing in a form
  within browser settings.
- "navigation": Browser UI elements that open new pages, panels, dialogs, or menus
  within the browser itself: menu items, toolbar buttons, settings categories,
  internal links (about:*), developer tools tabs.

interaction_kind rules (which mouse interaction reveals this element's effect):
- "click" (DEFAULT): ordinary left-click targets — buttons, tabs, links,
  menu entries that open on click, checkboxes, most controls. Use this unless
  one of the cases below clearly applies.
- "right_click": the element exposes a CONTEXT MENU reachable only by
  right-clicking — e.g. list rows, file/folder icons, items in a canvas or
  document area, table cells. Pick this only when a right-click context menu
  is the meaningful action, not a normal left-click.
- "double_click": the element opens/enters only on double-click — e.g. a
  file or folder in a file manager, a list item with no single-click open
  affordance.
- "hover": the element is a menu / menu-item / popup parent whose SUBMENU or
  popover auto-expands when the cursor rests on it WITHOUT clicking (e.g. GTK
  unit-conversion menus: Angle / Length / Speed expand on hover). Its children
  only enter the a11y tree after hovering. Use this for hover-driven
  submenus/popovers.
- "both": rare split-button-like controls where hovering reveals a submenu AND
  clicking performs a separate action; both interactions are meaningful.
- "no_op": the element is NOT interactive — a static label or read-only value
  (e.g. an IP address, MAC address, hostname, version string, a section
  header) that a coarse category may have wrongly included. Use this when
  clicking would do nothing, so exploration can skip it.
Prefer "click" when uncertain, EXCEPT do not miss a clear hover-driven submenu
parent or a clear right-click-only context menu, since those expose features
not otherwise reachable.

Respond in strict JSON:
```json
{{
   "llm_unseen_candidates": [
      {{
         "element_id": "candidate element id from the provided JSON",
         "element_name": "human readable name",
         "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}},
         "action": "CLICK",
         "interaction_kind": "click",
         "interaction_reason": "",
         "text": "",
         "category": "navigation",
         "exploration_priority": 0.80,
         "likely_new_page_score": 0.92,
         "reason": "why this likely leads to a new page"
      }}
   ],
   "unmatched_visual_candidates": [
      {{
         "element_name": "visible browser UI control not present in the provided JSON",
         "control_label": "visible setting/control label, if applicable",
         "current_value": "currently displayed value, if applicable",
         "control_type": "dropdown|combo-box|selector-row|button|toggle|link|other",
         "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}},
         "reason": "why it appears interactive but cannot be matched to a candidate id"
      }}
   ],
   "page_summary": "short summary of current page",
   "possible_tasks": [
      "task 1",
      "task 2"
     ],
     "needs_scroll": false,
     "is_external_content": false,
     "has_modal_dialog": false,
     "navigation_controls": {{
        "back": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}},
        "home": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}},
        "close_modal": {{"found": false, "name": "", "bbox": {{"x": 0, "y": 0, "w": 0, "h": 0}}, "reason": ""}}
     }}
  }}
  ```

Important:
- Always include `bbox` in pixel coordinates of the selected element on the screenshot.
- For `llm_unseen_candidates`, `element_id` MUST be one of the ids from the
  provided framework candidate JSON. Do NOT invent ids and do NOT leave
  `element_id` empty in this list.
- You MUST classify ALL framework candidates, not just the navigation ones.
- Remember: web page content elements (including new-tab shortcut tiles, search bars that go to external sites) are ALWAYS "display".
- Always include `exploration_priority`: a number from 0.0 to 1.0 that controls
  which browser/app UI candidate should be explored first on the current page.
  Assign priority by screenshot-visible workflow dependency. Inputs or controls
  that unlock the next browser-internal state should outrank dependent
  confirmation buttons; disabled or not-yet-actionable confirmations should be
  low until their prerequisite input or selection is visible.
- For `navigation_controls`, choose only browser/app UI controls, not links or buttons inside web page content. `close_modal` may dismiss a browser dialog but must not close the whole browser window.
- **EXTRA DISCOVERY**: After classifying all framework candidates, carefully examine the screenshot for any ADDITIONAL interactive browser UI elements that are NOT in the framework candidate list (sidebar items, tab labels, toolbar buttons the framework missed). Put those findings ONLY in `unmatched_visual_candidates`; do not put them in `llm_unseen_candidates`, because executable exploration must use framework/a11y candidate ids and coordinates. For visible setting rows/dropdowns, fill `control_label`, `current_value`, and `control_type` so the system can preserve the missing control as semantic metadata. Do not assume unmatched visual boxes are executable.
- **SIMILAR ITEM GROUPING**: Look for groups of similar/repetitive items on the page — for example, a list of bookmarks, history entries, download items, open tabs, etc. These are items that share the same structure and clicking any one of them would lead to the same type of detail view. For such groups, mark ONLY ONE representative item with its normal category (e.g. "navigation"), and mark ALL OTHER items in the group as `"category": "display"` with `"reason": "similar_group: only one representative needed"`. This avoids wasting exploration budget on repetitive items.

Framework unseen candidates JSON:
{framework_unseen_json}
"""


############## Transition analysis prompt (semantic desc + side-effect + node summary) ##

_LEGACY_TRANSITION_ANALYSIS_PROMPT = """
You are analyzing a UI transition in a {os_type} desktop application "{app_name}".

Action performed: "{element_label}"

You are given:
1. Screenshot BEFORE the action
2. Screenshot AFTER the action (red rectangle highlights the changed region)

Changed region bounding box: ({x1}, {y1}) to ({x2}, {y2})
Next element to explore: "{next_element_label}" at position ({next_x}, {next_y})

Answer FOUR questions:

**Q1 — Action matched intent**: Did the action achieve what was intended by "{element_label}"? For example, if the action was "Click push-button: Save" but a dropdown menu unrelated to saving appeared instead, the answer is false. If the visual change is consistent with what clicking that element should do, the answer is true.

**Q2 — Semantic description**: What did this action ACTUALLY accomplish? (one concise sentence describing the real effect, not the intended effect)

**Q3 — Can continue directly**: Can we click "{next_element_label}" directly from the current screen without going back to the original page?
Consider:
- Is the change a temporary overlay (dropdown menu, tooltip, popup) or a persistent state change (page navigation, toggle, setting modification)?
- Does the changed region overlap or interfere with the next element's position?
- Would clicking the next element from this screen produce the same result as from the original screen?

**Q4 — New page description**: Based on the changed region (the part that is NEW compared to before), describe what this new UI state/page is about. Focus on the functional purpose — what can the user do here?

Respond in JSON:
```json
{{{{
  "action_matched": true or false,
  "mismatch_reason": "if action_matched is false, explain what went wrong (e.g. 'clicked Save button but View menu opened instead')",
  "semantic_description": "one sentence describing what the action ACTUALLY did",
  "can_continue": true or false,
  "continue_reason": "brief explanation of the judgment",
  "page_description": "functional description of the new page/state based on the changed region"
}}}}
```
"""

_LEGACY_TRANSITION_ANALYSIS_PROMPT_NO_NEXT = """
You are analyzing a UI transition in a {os_type} desktop application "{app_name}".

Action performed: "{element_label}"

You are given:
1. Screenshot BEFORE the action
2. Screenshot AFTER the action (red rectangle highlights the changed region)

Changed region bounding box: ({x1}, {y1}) to ({x2}, {y2})

Answer THREE questions:

**Q1 — Action matched intent**: Did the action achieve what was intended by "{element_label}"? For example, if the action was "Click push-button: Save" but a dropdown menu unrelated to saving appeared instead, the answer is false. If the visual change is consistent with what clicking that element should do, the answer is true.

**Q2 — Semantic description**: What did this action ACTUALLY accomplish? (one concise sentence describing the real effect, not the intended effect)

**Q3 — New page description**: Based on the changed region (the part that is NEW compared to before), describe what this new UI state/page is about. Focus on the functional purpose — what can the user do here?

Respond in JSON:
```json
{{{{
  "action_matched": true or false,
  "mismatch_reason": "if action_matched is false, explain what went wrong",
  "semantic_description": "one sentence describing what the action ACTUALLY did",
  "page_description": "functional description of the new page/state based on the changed region"
}}}}
```
"""


############## VLM back-button detection prompt (D11) ##############

# Override the transition-analysis prompts above with the current schema.
# Keeping this near the original section avoids changing import sites while
# allowing the click-after-state VLM to decide graph-node creation.
TRANSITION_ANALYSIS_PROMPT = """
You are analyzing a UI transition in a {os_type} desktop application "{app_name}".

Action performed: "{element_label}"

You are given:
1. Screenshot BEFORE the action
2. Screenshot AFTER the action

A pixel diff detected changes roughly within the region ({x1}, {y1}) to ({x2}, {y2}), but this is only a hint — judge the transition by directly comparing the two screenshots.
Next element to explore: "{next_element_label}" at position ({next_x}, {next_y})

IMPORTANT — a pixel difference does NOT prove a meaningful state change. The diff can be pure noise: mouse-hover highlight, cursor/focus ring, a clock or progress indicator ticking, or re-clicking an already-selected item so its highlight merely redraws. Compare the two screenshots by their actual page identity and content. If the BEFORE and AFTER show the same page (same title, same selected navigation item, same controls), treat it as a no-op.

Answer seven questions:

Q1 Action matched intent: Did the action achieve what was intended by "{element_label}"? For example, if the action was "Click push-button: Save" but a dropdown menu unrelated to saving appeared instead, the answer is false. If the visual change is consistent with what clicking that element should do, the answer is true.
Always identify the actual clicked control from the screenshots. If the click location appears correct but the provided element name/meaning is wrong, still report the actual visible control identity in the actual_element_* fields.

Q2 Semantic description: What did this action actually accomplish? Give one concise sentence describing the real effect, not the intended effect. If it produced no visible response, say that explicitly.

Q2b Possible no-op or mismatch reason: If the action produced no visible response or did not achieve the expected result, give the most likely visible/contextual reason. For example, a printer search button may show no visible result because no printer is available or no search UI is opened on an empty printers page. Do not invent hidden state; phrase uncertain reasons as "possibly".

Q3 Can continue directly: Can we click "{next_element_label}" directly from the current screen without going back to the original page?
Consider whether the change is a temporary overlay or persistent state change, whether it covers the next element, and whether clicking the next element from this screen would produce the same result as from the original screen.

Q4 New page/state description: Based on what changed between the two screenshots, describe what this new UI state is about. Focus on the functional purpose: what can the user do here?

Q5 Screenshot usability for GUI-agent trajectory collection: A downstream GUI agent will only see screenshots. Is the AFTER screenshot visually usable for exploring or generating tasks from this new state?
Return false if the main content area is blank, still loading, visually missing, mostly empty due to rendering failure, or if only window chrome/toolbar controls are visible. Do not infer usable page content from accessibility or expected app behavior; judge the screenshot itself.

Q6 Create graph node: Should this AFTER state be represented as a distinct graph node?
First decide whether anything user-meaningful actually changed. If BEFORE and AFTER are the same page (same title, same selected/highlighted navigation item, same set of controls) and the only difference is hover/cursor/selection-highlight redraw or other transient noise, this is a no-op: return should_create_node=false with `state_change_type` = "no_op". In particular, re-clicking a sidebar/navigation entry that is ALREADY the active/selected one does not change state — judge it a no-op even if a few pixels differ in the title or sidebar.
Return true when the app state visibly changed in a user-meaningful way, even if it is a local setting/value change rather than a new page. Examples: a radio option becomes selected, a toggle changes state, a menu/panel opens, a dialog appears, a tab/page/mode changes, or a persistent setting changes.
Return false with `state_change_type` = "collapse_or_dismiss" when the action
only closes/collapses/dismisses a transient dropdown, menu, submenu, popover,
or panel and does not reveal a new useful surface. Record the semantic effect,
but do not ask traversal to expand that closed/collapsed state as a new page.
Exception: if the action only commits a system-level, destructive, external, or
hard-to-recover setting value (for example selecting a proxy mode radio option,
toggling a network/privacy setting, or applying/removing/saving configuration)
and does not reveal a new UI surface, return should_create_node=false and
should_explore=false. Such controls should normally have been classified as
dangerous and skipped during exploration; if clicked accidentally, do not expand
the graph from the changed configuration state.
Return false only when the action is a no-op, purely transient feedback with no meaningful app state, cursor/focus-only change, animation/loading noise, advertisement/content refresh unrelated to the clicked control, or other visual noise that should not become an app-state node.

Q7 Explore this state: Should this AFTER state be explored further by a screenshot-based GUI-agent traversal?
Return true only when the screenshot visibly exposes meaningful content or actionable controls beyond generic window chrome. Return false for blank/loading/unrendered windows, external or unsupported windows, or states whose only visible controls are generic toolbar/window controls.

Q8 Additional wait: Does the AFTER screenshot appear to still be loading or partially rendered such that waiting a few more seconds is likely to produce the intended stable page?
Return `needs_additional_wait=true` only when there is visible evidence of loading, blank content, disabled/loading placeholders, spinners/progress indicators, or delayed search/results content. Do not request waiting for normal stable pages or for no-op actions.

Respond in JSON:
```json
{{{{
  "action_matched": true or false,
  "mismatch_reason": "if action_matched is false, explain what went wrong",
  "actual_element_name": "actual concise name of the clicked visible control; use the screenshot/control appearance, not only the provided label",
  "actual_element_category": "navigation | shallow | display | dangerous | unknown",
  "actual_element_function": "what this control is normally for, inferred from visible context",
  "actual_element_reason": "brief visual evidence for the actual control identity",
  "no_op_or_mismatch_reason": "if no visible response or mismatch occurred, give the likely reason, using 'possibly' when uncertain; otherwise empty",
  "semantic_description": "one sentence describing what the action ACTUALLY did",
  "can_continue": true or false,
  "continue_reason": "brief explanation of the judgment",
  "page_description": "functional description of the new page/state based on what changed between the two screenshots",
  "screenshot_usable": true or false,
  "visual_unusable_reason": "if screenshot_usable is false, explain what visible evidence is missing",
  "visible_content_summary": "brief summary of what is actually visible in the AFTER screenshot",
  "should_explore": true or false,
  "should_create_node": true or false,
  "node_decision_reason": "brief reason for whether this after-state should become a graph node",
  "state_change_type": "no_op | visual_noise | loading_or_blank | local_state_change | collapse_or_dismiss | new_overlay | new_dialog | new_page | mode_or_tab_change",
  "needs_additional_wait": false,
  "wait_seconds": 0,
  "wait_reason": ""
}}}}
```
"""

TRANSITION_ANALYSIS_PROMPT_NO_NEXT = """
You are analyzing a UI transition in a {os_type} desktop application "{app_name}".

Action performed: "{element_label}"

You are given:
1. Screenshot BEFORE the action
2. Screenshot AFTER the action

A pixel diff detected changes roughly within the region ({x1}, {y1}) to ({x2}, {y2}), but this is only a hint — judge the transition by directly comparing the two screenshots.

IMPORTANT — a pixel difference does NOT prove a meaningful state change. The diff can be pure noise: mouse-hover highlight, cursor/focus ring, a clock or progress indicator ticking, or re-clicking an already-selected item so its highlight merely redraws. Compare the two screenshots by their actual page identity and content. If the BEFORE and AFTER show the same page (same title, same selected navigation item, same controls), treat it as a no-op.

Answer six questions:

Q1 Action matched intent: Did the action achieve what was intended by "{element_label}"? For example, if the action was "Click push-button: Save" but a dropdown menu unrelated to saving appeared instead, the answer is false. If the visual change is consistent with what clicking that element should do, the answer is true.
Always identify the actual clicked control from the screenshots. If the click location appears correct but the provided element name/meaning is wrong, still report the actual visible control identity in the actual_element_* fields.

Q2 Semantic description: What did this action actually accomplish? Give one concise sentence describing the real effect, not the intended effect. If it produced no visible response, say that explicitly.

Q2b Possible no-op or mismatch reason: If the action produced no visible response or did not achieve the expected result, give the most likely visible/contextual reason. For example, a printer search button may show no visible result because no printer is available or no search UI is opened on an empty printers page. Do not invent hidden state; phrase uncertain reasons as "possibly".

Q3 New page/state description: Based on what changed between the two screenshots, describe what this new UI state is about. Focus on the functional purpose: what can the user do here?

Q4 Screenshot usability for GUI-agent trajectory collection: A downstream GUI agent will only see screenshots. Is the AFTER screenshot visually usable for exploring or generating tasks from this new state?
Return false if the main content area is blank, still loading, visually missing, mostly empty due to rendering failure, or if only window chrome/toolbar controls are visible. Do not infer usable page content from accessibility or expected app behavior; judge the screenshot itself.

Q5 Create graph node: Should this AFTER state be represented as a distinct graph node?
First decide whether anything user-meaningful actually changed. If BEFORE and AFTER are the same page (same title, same selected/highlighted navigation item, same set of controls) and the only difference is hover/cursor/selection-highlight redraw or other transient noise, this is a no-op: return should_create_node=false with `state_change_type` = "no_op". In particular, re-clicking a sidebar/navigation entry that is ALREADY the active/selected one does not change state — judge it a no-op even if a few pixels differ in the title or sidebar.
Return true when the app state visibly changed in a user-meaningful way, even if it is a local setting/value change rather than a new page. Examples: a radio option becomes selected, a toggle changes state, a menu/panel opens, a dialog appears, a tab/page/mode changes, or a persistent setting changes.
Return false with `state_change_type` = "collapse_or_dismiss" when the action
only closes/collapses/dismisses a transient dropdown, menu, submenu, popover,
or panel and does not reveal a new useful surface. Record the semantic effect,
but do not ask traversal to expand that closed/collapsed state as a new page.
Exception: if the action only commits a system-level, destructive, external, or
hard-to-recover setting value (for example selecting a proxy mode radio option,
toggling a network/privacy setting, or applying/removing/saving configuration)
and does not reveal a new UI surface, return should_create_node=false and
should_explore=false. Such controls should normally have been classified as
dangerous and skipped during exploration; if clicked accidentally, do not expand
the graph from the changed configuration state.
Return false only when the action is a no-op, purely transient feedback with no meaningful app state, cursor/focus-only change, animation/loading noise, advertisement/content refresh unrelated to the clicked control, or other visual noise that should not become an app-state node.

Q6 Explore this state: Should this AFTER state be explored further by a screenshot-based GUI-agent traversal?
Return true only when the screenshot visibly exposes meaningful content or actionable controls beyond generic window chrome. Return false for blank/loading/unrendered windows, external or unsupported windows, or states whose only visible controls are generic toolbar/window controls.

Q7 Additional wait: Does the AFTER screenshot appear to still be loading or partially rendered such that waiting a few more seconds is likely to produce the intended stable page?
Return `needs_additional_wait=true` only when there is visible evidence of loading, blank content, disabled/loading placeholders, spinners/progress indicators, or delayed search/results content. Do not request waiting for normal stable pages or for no-op actions.

Respond in JSON:
```json
{{{{
  "action_matched": true or false,
  "mismatch_reason": "if action_matched is false, explain what went wrong",
  "actual_element_name": "actual concise name of the clicked visible control; use the screenshot/control appearance, not only the provided label",
  "actual_element_category": "navigation | shallow | display | dangerous | unknown",
  "actual_element_function": "what this control is normally for, inferred from visible context",
  "actual_element_reason": "brief visual evidence for the actual control identity",
  "no_op_or_mismatch_reason": "if no visible response or mismatch occurred, give the likely reason, using 'possibly' when uncertain; otherwise empty",
  "semantic_description": "one sentence describing what the action ACTUALLY did",
  "page_description": "functional description of the new page/state based on what changed between the two screenshots",
  "screenshot_usable": true or false,
  "visual_unusable_reason": "if screenshot_usable is false, explain what visible evidence is missing",
  "visible_content_summary": "brief summary of what is actually visible in the AFTER screenshot",
  "should_explore": true or false,
  "should_create_node": true or false,
  "node_decision_reason": "brief reason for whether this after-state should become a graph node",
  "state_change_type": "no_op | visual_noise | loading_or_blank | local_state_change | collapse_or_dismiss | new_overlay | new_dialog | new_page | mode_or_tab_change",
  "needs_additional_wait": false,
  "wait_seconds": 0,
  "wait_reason": ""
}}}}
```
"""

VLM_BACK_BUTTON_PROMPT = """
You are an agent identifying navigation controls in a {os_type} desktop application.

Look at the provided screenshot and identify the **Back**, **Return**, **Home**, or **All Settings** button that would navigate to the previous/parent screen.

Rules:
- Only identify buttons that perform backward or upward navigation.
- Do NOT select Close, Minimize, Maximize, or any destructive button.
- If no such navigation button exists, respond with "none".

Respond in the following JSON format:
```json
{{{{
  "found": true,
  "name": "Back",
  "x": 150,
  "y": 200,
  "thoughts": "There is a left-arrow Back button in the header bar."
}}}}
```

If no back/home button exists:
```json
{{{{
  "found": false,
  "name": "",
  "x": 0,
  "y": 0,
  "thoughts": "This is the root page with no back navigation."
}}}}
```
"""

