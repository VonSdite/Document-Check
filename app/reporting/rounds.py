"""按原文证据、位置和相近描述归并独立检查轮次，保留每条发现的来源。"""

import hashlib
import json
import re
import unicodedata
from copy import deepcopy
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import cached_property, lru_cache

from app.reporting.constants import REPORT_SEVERITY_ORDER
from app.reporting.identities import ensure_unique_report_item_ids
from app.reporting.items import _result_report_items
from app.reporting.matching import (
    _merge_report_evidence_refs,
    _merge_report_field_values,
    _normalize_report_description,
    _report_description_similarity,
)


def _normalized(value) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", text).replace("−", "-").replace("–", "-")


_REFERENCE_NUMBER = r"\d+(?:[.-]\d+)*"
_REFERENCE_LIST = rf"{_REFERENCE_NUMBER}(?:(?:、|和|与|及|/){_REFERENCE_NUMBER})*"
_SECTION_NUMBER = r"\d+(?:\.\d+)+"
_SECTION_LIST = rf"{_SECTION_NUMBER}(?:(?:、|和|与|及|/){_SECTION_NUMBER})*"
_REFERENCE_BOUNDARY = r"(?<![\da-zA-Z.+<>=≤≥为是至达于-])"
_QUOTE = r'[“"‘`]([^”"’`\n]+)[”"’`]'
_CHANGE_TO = r"(?:统一)?(?:更正|修正|修改|替换|调整|改|补充)为"
_SPACING_INTENT = re.compile(r"(?:写法|混用|并存|统一|不一致|不统一)")
_COUNTS = str.maketrans("零一二两三四五六七八九", "01223456789")
_CROSS_CHECK_FIELDS = ("category", "location", "excerpt", "description", "suggestion")
_CROSS_CHECK_CACHE_MAX_ITEMS = 512
_CROSS_CHECK_CACHE_MAX_CHARS = 262_144


@dataclass
class _FindingFeatures:
    """一次匹配中复用条目的文本、修改动作和引用信息。"""

    item: dict

    @cached_property
    def normalized(self) -> dict[str, str]:
        return {
            field: _normalized(self.item.get(field)) for field in _CROSS_CHECK_FIELDS
        }

    @cached_property
    def description(self) -> str:
        return _normalize_report_description(self.item.get("description"))

    @cached_property
    def correction_edits(self) -> list[tuple[str, str, str, str]]:
        return _correction_edits(self.item)

    @cached_property
    def claim_text(self) -> str:
        return _claim_text(self.item)

    @cached_property
    def corrected_claim_text(self) -> str:
        return _claim_text(self.item, same_correction=True)

    @cached_property
    def spacing_terms(self) -> set[str]:
        return _spacing_consistency_terms(self.item)

    @cached_property
    def reference_excerpt(self) -> str:
        return _without_reference_markers(self.item.get("excerpt"))

    @cached_property
    def suggestion_targets(self) -> set[str]:
        return _suggestion_targets(self.item)

    @cached_property
    def suggestion_text(self) -> str:
        return _suggestion_comparison_text(self.item)

    @cached_property
    def named_terms(self) -> set[str]:
        return _named_object_terms(self.normalized["description"])

    @cached_property
    def section_refs(self) -> set[str]:
        return set(
            re.findall(r"(?<!\d)\d+(?:\.\d+)+(?!\d)", self.normalized["location"])
        )


def _without_reference_markers(value) -> str:
    text = _normalized(value)
    # 根据引用标记、章节语境和条目位置识别编号，保留参数陈述中的数值。
    text = re.sub(
        rf"{_REFERENCE_BOUNDARY}{_SECTION_LIST}"
        r"(?=规定|要求|未|写|说明|须知|步骤|标题|正文|同类表述|均使用)",
        "",
        text,
    )
    text = re.sub(
        rf"(?:表|图|步骤){_REFERENCE_LIST}(?![\d.a-zA-Z%µΩ])"
        rf"|第?{_REFERENCE_LIST}(?:章|节|页)",
        "",
        text,
    )
    text = re.sub(rf"(?:同章|正文|参见|见){_SECTION_LIST}(?![\d.a-zA-Z%µΩ])", "", text)
    return text


def _without_location_references(text: str, location) -> str:
    if not re.search(r"\d+\.\d+", text):
        return text
    location = _normalized(location)
    for number in set(re.findall(r"\d+(?:\.\d+)+", location)):
        text = re.sub(
            rf"{_REFERENCE_BOUNDARY}{re.escape(number)}(?=中|的|、|和|与|及|/)",
            "",
            text,
        )
        for heading in re.findall(
            re.escape(number) + r"([\u4e00-\u9fff]{2,})", location
        ):
            text = re.sub(
                rf"{_REFERENCE_BOUNDARY}{re.escape(number)}(?={re.escape(heading)})",
                "",
                text,
            )
    return text


def _without_references(value, location="") -> str:
    return _without_location_references(_without_reference_markers(value), location)


def _corrections(item: dict) -> list[tuple[str, str]]:
    """提取能在原文中定位的明确替换或补字指令。"""
    suggestion = _normalized(item.get("suggestion"))
    excerpt = _normalized(item.get("excerpt"))
    corrections = re.findall(_QUOTE + _CHANGE_TO + _QUOTE, suggestion)
    anchored_action = (
        _QUOTE
        + r"(前|后)(?:(?:补充|补上|补出|添加|加上|插入|增加)(?:介词|助词|文字|词语|字)?"
        + r"|(?:缺少|漏写|漏掉|漏)(?:介词|助词|文字|词语|字)?)"
        + _QUOTE
    )
    for text in (suggestion, _normalized(item.get("description"))):
        corrections.extend(
            re.findall(_QUOTE + r"(?:应为|应改为|应写作)" + _QUOTE, text)
        )
        corrections.extend(
            re.findall(
                _QUOTE + r"(?:为|是)" + _QUOTE + r"的(?:错误(?:语序|写法)|误写)", text
            )
        )
        for anchor, side, addition in re.findall(anchored_action, text):
            corrections.append(
                (anchor, anchor + addition if side == "后" else addition + anchor)
            )
    return [
        (before, after)
        for before, after in corrections
        if before != after and before in excerpt
    ]


def _correction_edits(item: dict) -> list[tuple[str, str, str, str]]:
    corrections = _corrections(item)
    explicit = bool(corrections)
    if not explicit:
        excerpt = _normalized(item.get("excerpt"))
        for target in re.findall(
            _CHANGE_TO + _QUOTE, _normalized(item.get("suggestion"))
        ):
            blocks = SequenceMatcher(
                None, excerpt, target, autojunk=False
            ).get_matching_blocks()[:-1]
            if not blocks:
                continue
            # 短修改目标以首尾相同文字定位到原句片段，保留片段内的实际修改。
            start = blocks[0].a if blocks[0].b == 0 else 0
            last = blocks[-1]
            end = (
                last.a + last.size
                if last.b + last.size == len(target)
                else len(excerpt)
            )
            before = excerpt[start:end]
            if SequenceMatcher(None, before, target, autojunk=False).ratio() >= 0.6:
                corrections.append((before, target))
    edits = []
    quoted_description = re.findall(_QUOTE, _normalized(item.get("description")))
    for before, after in corrections:
        for operation, start, end, new_start, new_end in SequenceMatcher(
            None, before, after, autojunk=False
        ).get_opcodes():
            if operation == "equal":
                continue
            removed, added = before[start:end], after[new_start:new_end]
            if not explicit and not any(
                part and part in quote
                for part in (removed, added)
                for quote in quoted_description
            ):
                continue
            edits.append(
                (
                    removed,
                    added,
                    before[max(0, start - 6) : start],
                    before[end : end + 6],
                )
            )
    return edits


def _same_correction(left: _FindingFeatures, right: _FindingFeatures) -> bool:
    for removed, added, prefix, suffix in left.correction_edits:
        for (
            other_removed,
            other_added,
            other_prefix,
            other_suffix,
        ) in right.correction_edits:
            if (removed, added) != (other_removed, other_added):
                continue
            shared_prefix = min(len(prefix), len(other_prefix))
            shared_suffix = min(len(suffix), len(other_suffix))
            if (
                len(removed) + shared_prefix + shared_suffix >= 2
                and (
                    not shared_prefix
                    or prefix[-shared_prefix:] == other_prefix[-shared_prefix:]
                )
                and suffix[:shared_suffix] == other_suffix[:shared_suffix]
            ):
                return True
    return False


def _claim_text(item: dict, *, same_correction=False) -> str:
    text = _without_references(item.get("description"), item.get("location"))
    text = re.sub(
        r"(?<![零一二两三四五六七八九十百千万])([零一二两三四五六七八九])(?=根|个|条|台|倍)",
        lambda match: match[1].translate(_COUNTS),
        text,
    )
    if same_correction:
        # 明确的相同修改允许使用不同举例，实际参数陈述继续参与校验。
        text = re.sub(r"\((?:如|例如|比如)[^()]*\)", "", text)
        text = re.sub(r'(?:[“"]\d+[×*]\d+[”"])+等', "", text)
    return text


def _compatible_numbers(left, right) -> bool:
    # 数值保留小数点、正负号与单位大小写；上下文可以补充编号或例子。
    numbers = []
    for value in (left, right):
        text = _normalized(value)
        values, identifiers = set(), set()
        for match in re.finditer(r"([+-]?\d+(?:\.\d+)*)([a-zA-ZµΩ%]+)?", text):
            # 字母开头的标识符按编号处理，例如设备型号和标准编号。
            in_identifier = match.start() > 0 and re.fullmatch(
                r"[a-zA-Z]", text[match.start() - 1]
            )
            (identifiers if in_identifier else values).add(match.group())
        numbers.append((values, identifiers))
    return all(a <= b or b <= a for a, b in zip(*numbers))


def _compatible_claims(left: dict, right: dict) -> bool:
    return _compatible_prepared_claims(_FindingFeatures(left), _FindingFeatures(right))


def _compatible_prepared_claims(
    left: _FindingFeatures, right: _FindingFeatures
) -> bool:
    same_correction = _same_correction(left, right)
    raw_descriptions = [
        item.corrected_claim_text if same_correction else item.claim_text
        for item in (left, right)
    ]
    if not _compatible_numbers(*raw_descriptions):
        return False
    if re.findall(
        r"(?:[<>]=?|[≤≥≠])[+-]?\d+(?:\.\d+)*", raw_descriptions[0]
    ) != re.findall(r"(?:[<>]=?|[≤≥≠])[+-]?\d+(?:\.\d+)*", raw_descriptions[1]):
        return False
    if (
        raw_descriptions[0] != raw_descriptions[1]
        and raw_descriptions[0].casefold() == raw_descriptions[1].casefold()
    ):
        return False
    if left.spacing_terms & right.spacing_terms:
        return True
    descriptions = [_normalize_report_description(text) for text in raw_descriptions]
    edits = [
        (
            operation,
            descriptions[0][left_start:left_end],
            descriptions[1][right_start:right_end],
        )
        for operation, left_start, left_end, right_start, right_end in SequenceMatcher(
            None, *descriptions, autojunk=False
        ).get_opcodes()
        if operation != "equal"
    ]
    # 缺少明确修改依据时，关键短语替换按不同对象、方向或单位分别保留。
    replaced_length = sum(
        max(len(left_text), len(right_text))
        for operation, left_text, right_text in edits
        if operation == "replace"
    )
    if 0 < replaced_length <= 3 and not same_correction:
        return False
    return not any(
        operation == "replace" and left_text.isdecimal() and right_text.isdecimal()
        for operation, left_text, right_text in edits
    )


def _spacing_consistency_terms(item: dict) -> set[str]:
    description = str(item.get("description") or "")
    if not _SPACING_INTENT.search(_normalized(description)):
        return set()
    excerpt = _normalized(item.get("excerpt"))
    variants = {}
    for value in re.findall(_QUOTE, description):
        value = unicodedata.normalize("NFKC", value)
        compact = re.sub(r"\s+", "", value)
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", compact):
            continue
        spaced, unspaced = variants.setdefault(compact, [False, False])
        variants[compact] = [
            spaced or bool(re.search(r"\s", value)),
            unspaced or not bool(re.search(r"\s", value)),
        ]
    return {
        term
        for term, (spaced, unspaced) in variants.items()
        if spaced and unspaced and term in excerpt
    }


def _same_spacing_consistency(left: dict, right: dict) -> bool:
    return bool(_spacing_consistency_terms(left) & _spacing_consistency_terms(right))


def _shared_evidence_text(left, right) -> bool:
    excerpts = [
        re.sub(r"[^\w.+%/<>=×*-]+", "", _normalized(value)) for value in (left, right)
    ]
    shorter, longer = sorted(excerpts, key=len)
    if not shorter:
        return False
    if shorter == longer:
        return True
    if len(shorter) < 6:
        return False
    if shorter in longer:
        return True
    matcher = SequenceMatcher(None, *excerpts, autojunk=False)
    longest = matcher.find_longest_match().size
    # 同一句证据可以带不同上下文，也可以按不同顺序引用多个片段。
    if longest >= max(6, len(shorter) * 0.6):
        return True
    bigrams = [
        {excerpt[index : index + 2] for index in range(len(excerpt) - 1)}
        for excerpt in excerpts
    ]
    overlap = 2 * len(bigrams[0] & bigrams[1]) / sum(map(len, bigrams))
    return longest >= 6 and (matcher.ratio() >= 0.85 or overlap >= 0.85)


def _shared_evidence(left, right) -> bool:
    return _compatible_numbers(left, right) and _shared_evidence_text(left, right)


def _same_finding(left: dict, right: dict) -> bool:
    return _same_prepared_finding(_FindingFeatures(left), _FindingFeatures(right))


def _same_prepared_finding(left: _FindingFeatures, right: _FindingFeatures) -> bool:
    if (
        all(
            left.normalized[field] == right.normalized[field]
            for field in ("category", "location", "excerpt", "description")
        )
        and left.normalized["description"]
    ):
        return True
    location = f"{left.normalized['location']}；{right.normalized['location']}"
    if not _shared_evidence(
        _without_location_references(left.reference_excerpt, location),
        _without_location_references(right.reference_excerpt, location),
    ):
        return False
    left_description = left.description
    right_description = right.description
    if not left_description or not right_description:
        return False
    same_correction = _same_correction(left, right)
    if not _compatible_prepared_claims(left, right):
        return False
    if same_correction:
        return True
    if left.spacing_terms & right.spacing_terms:
        return True
    repeated_terms = [_repeated_character_terms(item.item) for item in (left, right)]
    if all(repeated_terms):
        return bool(repeated_terms[0] & repeated_terms[1])
    caption_match = _duplicate_caption_match(left.item, right.item)
    if caption_match is not None:
        return caption_match
    # 描述改写较多时，以相近的修改建议补充判定。
    similarity = _report_description_similarity(left_description, right_description)
    return similarity >= 0.6 or (
        similarity >= 0.45
        and _report_description_similarity(
            left.item.get("suggestion"), right.item.get("suggestion")
        )
        >= 0.65
    )


def _suggestion_targets(item: dict) -> set[str]:
    suggestion = _normalized(item.get("suggestion"))
    targets = set(re.findall(_CHANGE_TO + _QUOTE, suggestion))
    targets.update(
        re.findall(r"(?:全文|全篇)?统一(?:为|使用|写作)" + _QUOTE, suggestion)
    )
    return {target.strip("，。；、：: ") for target in targets if target.strip()}


def _repeated_character_terms(item: dict) -> set[str]:
    description = _normalized(item.get("description"))
    if not re.search(r"字符重复|重复字|多写.{0,12}字", description):
        return set()
    excerpt = _normalized(item.get("excerpt"))
    return {
        term
        for term in re.findall(_QUOTE, description)
        if re.search(r"([\u4e00-\u9fff])\1", term) and term in excerpt
    }


def _duplicate_caption_match(left: dict, right: dict) -> bool | None:
    """已识别的图表题重复按引用范围匹配，其余描述继续常规匹配。"""
    descriptions = [_normalized(item.get("description")) for item in (left, right)]
    for kind in ("图", "表"):
        intent = rf"{kind}题.{{0,6}}(?:相同|重复)|(?:相同|重复).{{0,6}}{kind}题"
        if not all(re.search(intent, description) for description in descriptions):
            continue
        references = [
            set(re.findall(kind + rf"({_REFERENCE_NUMBER})(?![\d.-])", description))
            for description in descriptions
        ]
        first, second = references
        if min(len(first), len(second)) >= 2:
            return len(first & second) >= 2 and (first <= second or second <= first)
    return None


def _shared_suggestion_target(left: _FindingFeatures, right: _FindingFeatures) -> bool:
    targets = [item.suggestion_targets for item in (left, right)]
    descriptions = [item.normalized["description"] for item in (left, right)]
    for first in targets[0]:
        for second in targets[1]:
            shorter, longer = sorted((first, second), key=len)
            if len(shorter) < 4 or not (
                shorter == longer
                or shorter in longer
                or SequenceMatcher(None, first, second, autojunk=False).ratio() >= 0.9
            ):
                continue
            if all(shorter in description for description in descriptions):
                return True
    return False


def _named_object_terms(description: str) -> set[str]:
    has_identity = any(
        marker in description for marker in ("同一", "相同", "等同", "即指")
    )
    has_naming = any(
        marker in description
        for marker in ("称", "写作", "叫法", "命名", "名称", "术语")
    )
    has_conflict = any(
        marker in description
        for marker in ("不一致", "不统一", "两种", "多称", "混用", "混淆", "是否即指")
    ) or bool(re.search(r"是否与.{0,24}为同一对象", description))
    if not (has_identity and has_naming and has_conflict):
        return set()
    return {term for term in re.findall(_QUOTE, description) if len(term.strip()) >= 2}


def _same_named_object_conflict(
    left: _FindingFeatures, right: _FindingFeatures
) -> bool:
    return len(left.named_terms & right.named_terms) >= 2 and bool(
        left.section_refs & right.section_refs
    )


def group_cross_check_report_items(results: list[dict]) -> list[dict]:
    """关联不同检查项中证据和问题目标均相符的报告条目。"""
    candidates = []
    order = 0
    for result in results:
        code = str(result.get("code") or "")
        if not code:
            continue
        for item in result.get("report_items") or []:
            item.pop("cross_check_group_id", None)
            item.pop("cross_check_anchor_id", None)
            candidates.append(
                {
                    "code": code,
                    "name": str(result.get("name") or code),
                    "item": item,
                    "order": order,
                }
            )
            order += 1

    if len({candidate["code"] for candidate in candidates}) < 2:
        return []
    snapshot = tuple(
        (
            candidate["code"],
            *(str(candidate["item"].get(field) or "") for field in _CROSS_CHECK_FIELDS),
        )
        for candidate in candidates
    )
    cacheable = (
        len(snapshot) <= _CROSS_CHECK_CACHE_MAX_ITEMS
        and sum(len(value) for row in snapshot for value in row)
        <= _CROSS_CHECK_CACHE_MAX_CHARS
    )
    grouped_indexes = (
        _cached_cross_check_group_indexes(snapshot)
        if cacheable
        else _cross_check_group_indexes(snapshot)
    )

    cross_check_groups = []
    for group_id, indexes in enumerate(grouped_indexes, start=1):
        members = [candidates[index] for index in indexes]
        for member in members:
            member["item"]["cross_check_group_id"] = group_id
            identity = f"{member['code']}\0{member['item'].get('id', '')}"
            member["anchor_id"] = (
                "report-item-"
                + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
            )
            member["item"]["cross_check_anchor_id"] = member["anchor_id"]
        cross_check_groups.append(
            {
                "id": group_id,
                "item_count": len(members),
                "members": members,
            }
        )
    return cross_check_groups


@lru_cache(maxsize=32)
def _cached_cross_check_group_indexes(snapshot: tuple) -> tuple[tuple[int, ...], ...]:
    # 缓存仅保存不可变的匹配字段和分组索引，展示内容来自当前请求。
    return _cross_check_group_indexes(snapshot)


def _cross_check_group_indexes(snapshot: tuple) -> tuple[tuple[int, ...], ...]:
    candidates = [
        {
            "code": row[0],
            "features": _FindingFeatures(dict(zip(_CROSS_CHECK_FIELDS, row[1:]))),
            "order": index,
        }
        for index, row in enumerate(snapshot)
    ]

    def same_group_candidate(left: dict, right: dict) -> bool:
        left, right = left["features"], right["features"]
        if not left.normalized["excerpt"] or not right.normalized["excerpt"]:
            return False
        # 先核对共享证据或命名对象，再为相关条目解析修改与参数约束。
        related = (
            _same_prepared_finding(left, right)
            or (
                _shared_suggestion_target(left, right)
                and _shared_evidence_text(
                    left.normalized["excerpt"], right.normalized["excerpt"]
                )
            )
            or _same_named_object_conflict(left, right)
        )
        if not related:
            return False
        return _compatible_suggestion_texts(
            left.suggestion_text, right.suggestion_text
        ) and _compatible_prepared_claims(left, right)

    links = [set() for _ in candidates]
    for left_index, left in enumerate(candidates):
        for right_index in range(left_index + 1, len(candidates)):
            right = candidates[right_index]
            if same_group_candidate(left, right):
                links[left_index].add(right_index)
                links[right_index].add(left_index)

    components = []
    visited = set()
    for start in range(len(candidates)):
        if start in visited or not links[start]:
            continue
        component = []
        pending = [start]
        visited.add(start)
        while pending:
            index = pending.pop()
            component.append(candidates[index])
            for linked_index in links[index]:
                if linked_index not in visited:
                    visited.add(linked_index)
                    pending.append(linked_index)
        remaining = {member["order"] for member in component}
        if len({member["code"] for member in component}) < 2:
            continue
        if all(len(links[index]) == len(component) - 1 for index in remaining):
            components.append(component)
            continue
        while remaining:
            cliques = []
            for start in sorted(remaining):
                clique = [start]
                for candidate in sorted(remaining):
                    if candidate == start:
                        continue
                    if all(candidate in links[member] for member in clique):
                        clique.append(candidate)
                if len({candidates[index]["code"] for index in clique}) >= 2:
                    cliques.append(clique)
            if not cliques:
                break
            clique = max(
                cliques,
                key=lambda indexes: (
                    len(indexes),
                    -min(candidates[index]["order"] for index in indexes),
                ),
            )
            components.append([candidates[index] for index in clique])
            remaining.difference_update(clique)

    components.sort(key=lambda members: min(member["order"] for member in members))
    return tuple(
        tuple(sorted(member["order"] for member in members)) for members in components
    )


def _compatible_suggestions(left: dict, right: dict) -> bool:
    return _compatible_suggestion_texts(
        _suggestion_comparison_text(left), _suggestion_comparison_text(right)
    )


def _suggestion_comparison_text(item: dict) -> str:
    text = _without_references(item.get("suggestion"), item.get("location"))
    # 同时保留带引号与不带引号的各个修改目标，避免原值影响冲突判定。
    changes = re.findall(_CHANGE_TO + rf"(?:{_QUOTE}|([^,;。]+))", text)
    return (
        "；".join(quoted or unquoted for quoted, unquoted in changes)
        if changes
        else text
    )


def _compatible_suggestion_texts(left: str, right: str) -> bool:
    return (
        _compatible_numbers(left, right)
        and set(re.findall(r"(?:[<>]=?|[≤≥≠])[+-]?\d+(?:\.\d+)*", left))
        == set(re.findall(r"(?:[<>]=?|[≤≥≠])[+-]?\d+(?:\.\d+)*", right))
        and not (left != right and left.casefold() == right.casefold())
    )


def prepare_round_report_items(result: dict, report_items: list[dict]) -> None:
    """主报告选用完整简洁的来源表述，各轮版本保留为可展开详情。"""
    sources_by_origin = {}
    for entry in result.get("round_results", []):
        if not isinstance(entry, dict) or entry.get("status") != "completed":
            continue
        number = entry.get("round")
        if type(number) is not int:
            continue
        for source in _result_report_items(
            {"code": result.get("code"), "structured_report": entry.get("report")}
        ):
            sources_by_origin[number, source["index"]] = source

    for item in report_items:
        origins = item.get("source_items") or []
        if len(origins) < 2:
            continue
        sources = [
            sources_by_origin.get((origin["round"], origin["item"]))
            for origin in origins
        ]
        if any(source is None for source in sources) or set(
            item.get("source_rounds", [])
        ) != {origin["round"] for origin in origins}:
            continue
        _prepare_round_item_summary(item, origins, sources)


def _prepare_round_item_summary(item: dict, origins: list[dict], sources: list[dict]):
    fields = ("description", "impact", "suggestion")
    candidates = [
        source
        for source in sources
        if all(
            source.get(field)
            for field in ("description", "suggestion")
            if item.get(field)
        )
    ]
    if not candidates:
        return
    if item.get("round_conflict"):
        tentative = [source for source in candidates if source["type"] == "suggestion"]
        candidates = tentative or candidates
    specific = [source for source in candidates if _suggestion_targets(source)]
    candidates = specific or candidates
    representative = min(
        candidates,
        key=lambda source: (
            sum(bool(item.get(field)) and not source.get(field) for field in fields),
            sum(len(source.get(field) or "") for field in fields),
        ),
    )
    suggestion_conflict = any(
        not _compatible_suggestions(left, right)
        for index, left in enumerate(sources)
        for right in sources[index + 1 :]
    )
    summaries, variants = {}, {}
    for field in fields:
        merged = ""
        field_variants = {}
        for origin, source in zip(origins, sources):
            value = source.get(field) or ""
            merged = _merge_report_field_values(merged, value)
            if value:
                field_variants.setdefault(value, []).append(dict(origin))
        # 可核对完整来源的字段使用代表表述，额外保存的内容继续完整展示。
        if merged != item.get(field, "") or not representative.get(field):
            continue
        summary = representative[field]
        if field == "description" and item.get("round_conflict"):
            summary = "待确认：" + summary
        if field == "suggestion" and suggestion_conflict:
            summary = "各轮修改方案存在分歧，请核对原文及实际参数后确定修改方案，详见各轮表述。"
        summaries[field] = summary
        if summary != merged:
            variants[field] = [
                {"text": text, "sources": refs} for text, refs in field_variants.items()
            ]
    item["summary_fields"] = summaries
    item["round_field_variants"] = variants


def _new_group(code: str, item: dict) -> dict:
    identity = json.dumps(
        [
            code,
            *[
                item.get(field, "")
                for field in ("category", "location", "excerpt", "description")
            ],
        ],
        ensure_ascii=False,
    )
    return {
        **{
            field: item.get(field, "")
            for field in (
                "category",
                "location",
                "excerpt",
                "description",
                "impact",
                "suggestion",
                "severity",
                "confidence",
            )
        },
        "id": ("round-non-issue-" if item["type"] == "non_issue" else "round-")
        + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
        "status": item["type"],
        "evidence_refs": item.get("evidence_refs", []),
        "source_rounds": [],
        "source_items": [],
        "round_conflict": False,
    }


def _append_source(existing: dict, sources: list[dict], item: dict) -> None:
    if existing["status"] != item["type"]:
        existing["round_conflict"] = True
    if any(not _compatible_suggestions(source, item) for source in sources):
        existing["round_conflict"] = True
    sources.append(item)
    if REPORT_SEVERITY_ORDER.get(item.get("severity"), 99) < REPORT_SEVERITY_ORDER.get(
        existing.get("severity"), 99
    ):
        existing["severity"] = item["severity"]
    for field in ("location", "excerpt", "description", "impact", "suggestion"):
        existing[field] = _merge_report_field_values(
            existing.get(field), item.get(field)
        )
    existing["evidence_refs"] = _merge_report_evidence_refs(
        existing.get("evidence_refs"), item.get("evidence_refs")
    )
    round_number = item["_round_number"]
    if round_number not in existing["source_rounds"]:
        existing["source_rounds"].append(round_number)
    existing["source_items"].append({"round": round_number, "item": item["index"]})


def _rebuild_group(
    code: str, sources: list[dict], group_id: str
) -> tuple[dict, list[dict]]:
    ordered_sources = sorted(
        sources, key=lambda item: (item["_round_number"], item["index"])
    )
    finding = _new_group(code, ordered_sources[0])
    finding["id"] = group_id
    rebuilt_sources = []
    for source in ordered_sources:
        _append_source(finding, rebuilt_sources, source)
    return finding, rebuilt_sources


def _merge_findings(code: str, rounds: list[dict]) -> list[dict]:
    groups = []
    for round_result in rounds:
        if round_result.get("status") != "completed":
            continue
        round_number = round_result["round"]
        for item in _result_report_items(
            {"code": code, "structured_report": round_result["report"]}
        ):
            item["_round_number"] = round_number
            matching = [
                index
                for index, (existing, sources) in enumerate(groups)
                if (existing["status"] == "non_issue") == (item["type"] == "non_issue")
                and any(_same_finding(source, item) for source in sources)
                and all(_compatible_claims(source, item) for source in sources)
            ]
            if not matching:
                existing = _new_group(code, item)
                sources = []
                _append_source(existing, sources, item)
                groups.append((existing, sources))
                continue

            primary_index = matching[0]
            existing, sources = groups[primary_index]
            merged_sources = list(sources)
            merged_group_indexes = []
            for index in matching[1:]:
                _, candidate_sources = groups[index]
                if all(
                    _compatible_claims(source, candidate)
                    for source in merged_sources
                    for candidate in candidate_sources
                ):
                    merged_sources.extend(candidate_sources)
                    merged_group_indexes.append(index)
            if merged_group_indexes:
                merged_sources.append(item)
                groups[primary_index] = _rebuild_group(
                    code, merged_sources, existing["id"]
                )
                for index in reversed(merged_group_indexes):
                    del groups[index]
            else:
                _append_source(existing, sources, item)
    for finding, _ in groups:
        if finding["round_conflict"]:
            finding["status"] = "suggestion"
            finding["confidence"] = "low"
    return [finding for finding, _ in groups]


def prepare_round_error(result: dict) -> None:
    """在检查项提示中展示轮次失败原因，并保留取消或其他执行错误。"""
    summary = result.get("round_summary", {})
    if not summary.get("failed") or result.get("canceled"):
        return
    counts = (
        f"{summary['failed']}/{summary['planned']} 轮检查失败，"
        f"已保留 {summary['completed']} 轮成功结果，"
    )
    retry_hint = "可重试未完成轮次。"
    if result.get("error") not in (None, "", counts + retry_hint):
        return

    reasons = {}
    authentication_failed = False
    for entry in result.get("round_results", []):
        if entry.get("status") != "failed":
            continue
        reason = str(entry.get("error") or "").strip() or "本轮未返回具体错误原因"
        reasons.setdefault(reason, []).append(str(entry["round"]))
        authentication_failed |= bool(entry.get("authentication_failed"))
    if authentication_failed:
        retry_hint = (
            "模型鉴权失败，请在“模型管理”中更新凭据或检查访问权限后重试未完成轮次。"
        )
    details = "；".join(
        f"第 {'、'.join(numbers)} 轮：{reason}" for reason, numbers in reasons.items()
    )
    result["error"] = counts + retry_hint
    if details:
        result["error"] += f"失败原因：{details}"


def build_round_result(
    code: str, planned: int, rounds: list[dict], *, previous_items=()
) -> dict:
    rounds = sorted(deepcopy(rounds), key=lambda entry: entry["round"])
    completed = sum(entry.get("status") == "completed" for entry in rounds)
    failed = sum(entry.get("status") == "failed" for entry in rounds)
    items = _merge_findings(code, rounds)
    previous_items = _result_report_items(
        {"code": code, "structured_report": {"items": list(previous_items)}}
    )
    previous_ids = {item["id"] for item in previous_items}
    used_ids = set()
    retained_items = []
    new_items = []
    for item in items:
        origins = {(entry["round"], entry["item"]) for entry in item["source_items"]}
        for previous in previous_items:
            previous_id = previous.get("id")
            if not previous_id or previous_id in used_ids:
                continue
            previous_origins = {
                (entry["round"], entry["item"])
                for entry in previous.get("source_items", [])
            }
            if origins & previous_origins:
                item["id"] = previous_id
                used_ids.add(previous_id)
                retained_items.append(item)
                break
        else:
            new_items.append(item)
    # 按来源复用的标识优先保留，新增分组避开上一报告的全部标识。
    ensure_unique_report_item_ids(
        retained_items + new_items, reserved_ids=previous_ids - used_ids
    )
    summary = f"计划 {planned} 轮，已完成 {completed} 轮，失败 {failed} 轮，合并后共 {len(items)} 条。"
    report = {"summary": summary, "items": items}
    result = {
        "result": json.dumps(report, ensure_ascii=False),
        "structured_report": report,
        "round_results": rounds,
        "round_summary": {"planned": planned, "completed": completed, "failed": failed},
    }
    prepare_round_error(result)
    return result
