"""Grade routing predictions against labelled fixtures outside the mutable scorer."""

from .skill_objects import collect_skill_objects, iter_default_roots, load_object_content


def _case_expectation(case: dict, key: str) -> set[str]:
    if key in case:
        return set(case[key])
    if key == "expected_visible":
        return set(case.get("expected", []))
    return set()


def evaluate_cases(cases, rank_with_scores, *, limit=5, explain=False):
    rows = [obj.to_json() for obj in collect_skill_objects(iter_default_roots(None))]
    by_id = {row["object_id"]: row for row in rows}
    results = []
    for case in cases:
        project = case.get("project")
        project_rows = [row for row in rows if row.get("project") == project]
        visible_rows = [
            row for row in project_rows
            if row.get("object_type") == "SkillEntrypoint"
            and row.get("status", "active") == "active"
        ]
        planned_rows = [
            row for row in project_rows
            if row.get("object_type") != "SkillEntrypoint"
            and row.get("status", "active") in {"active", "planned"}
        ]
        visible_ranked = rank_with_scores(case["prompt"], visible_rows, limit=limit)
        planned_ranked = rank_with_scores(case["prompt"], planned_rows, limit=limit)
        visible_top = [item["object_id"] for item in visible_ranked]
        planned_top = [item["object_id"] for item in planned_ranked]
        expected_visible = _case_expectation(case, "expected_visible")
        expected_planned = _case_expectation(case, "expected_planned")
        forbidden_visible = set(case.get("forbidden_visible_absent", []))
        forbidden_planned = set(case.get("forbidden_planned_absent", []))
        visible_passed = bool(visible_top and visible_top[0] in expected_visible) if expected_visible else True
        planned_passed = bool(planned_top and planned_top[0] in expected_planned) if expected_planned else True
        visible_ids = {row["object_id"] for row in visible_rows}
        planned_ids = {row["object_id"] for row in planned_rows}
        forbidden_visible_present = sorted(forbidden_visible & visible_ids)
        forbidden_planned_present = sorted(forbidden_planned & planned_ids)
        expected_planned_content_errors = []
        for object_id in expected_planned:
            row = by_id.get(object_id)
            if row is None:
                expected_planned_content_errors.append(f"{object_id}: missing row")
                continue
            content = load_object_content(row, max_chars=1)
            if not content.get("available"):
                expected_planned_content_errors.append(
                    f"{object_id}: {content.get('error') or 'content unavailable'}"
                )
        forbidden_passed = not forbidden_visible_present and not forbidden_planned_present
        content_passed = not expected_planned_content_errors
        passed = visible_passed and planned_passed and forbidden_passed and content_passed
        result = {
            "id": case["id"],
            "prompt": case["prompt"],
            "expected_visible": sorted(expected_visible),
            "expected_planned": sorted(expected_planned),
            "forbidden_visible_present": forbidden_visible_present,
            "forbidden_planned_present": forbidden_planned_present,
            "expected_planned_content_errors": expected_planned_content_errors,
            "visible_top": visible_top,
            "planned_top": planned_top,
            "visible_passed": visible_passed,
            "planned_passed": planned_passed,
            "forbidden_passed": forbidden_passed,
            "content_passed": content_passed,
            "passed": passed,
        }
        if explain:
            result["visible_explain"] = visible_ranked
            result["planned_explain"] = planned_ranked
        results.append(result)

    return results
