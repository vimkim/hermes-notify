"""Korean Discord card renderer for hermes-notify notifications."""

from __future__ import annotations

DISCORD_SAFE_MAX_LEN = 1900

KIND_BADGES = {
    "ci_failed": "[CI 실패]",
    "ci_passed": "[CI 통과]",
    "ci_early_failure": "[CI 조기 실패]",
    "ci_auto_rerun": "[CI 자동 재실행]",
    "ci_deadline": "[CI 감시 만료]",
    "ci_analyzed": "[CI 원인 분석]",
    "review_failed": "[코드 리뷰 실패]",
    "review_passed": "[코드 리뷰 통과]",
    "review_passed_with_minors": "[코드 리뷰 통과 · 사소 이슈 정리]",
    "code_review_fail": "[코드 리뷰 중단]",
    "review_needs_decision": "[설계·스펙 결정 필요]",
    "review_pingpong_warning": "[코드 리뷰 반복 경고]",
    "greptile_requested": "[Greptile 리뷰 요청]",
    "pr_opened": "[PR 자동 Open]",
    "ask_open_pr": "[PR Open 확인]",
    "ask_rerun_ci": "[CI 재실행 확인]",
    "ask_retry_review": "[코드 리뷰 재시도 확인]",
    "ask_fix_in_herdr": "[Herdr 수정 전달 확인]",
    "ask_merge_pr": "[PR 머지 확인]",
    "ask_draft_jira": "[신규 버그 초안 확인]",
    "ask_publish_jira": "[JIRA 발행 확인]",
    "action_result": "[액션 결과]",
    "tc_wait_timeout": "[TC 브랜치 대기 초과]",
    "tc_base_mismatch": "[TC 베이스 불일치]",
    "tc_review_warning": "[TC 리뷰 사전 안내]",
    "tc_review_blocked": "[TC 리뷰 확인 필요]",
    "generic": "[알림]",
}


def render_card(
    *,
    kind: str,
    title: str = "",
    summary: str = "",
    pr_number: int | None = None,
    head_sha: str = "",
    ticket: str = "",
    repo: str = "CUBRID/cubrid",
    run_url: str = "",
    report_url: str = "",
    comment_url: str = "",
    question: str = "",
    action_code: str = "",
    probable_causes: list[str] | None = None,
    body: str = "",
) -> str:
    """Render a compact Korean Markdown notification card bounded to 1900 characters."""
    raw_body = (body or "").strip()
    if raw_body:
        return raw_body[:DISCORD_SAFE_MAX_LEN]

    badge = KIND_BADGES.get(kind, "[알림]")
    header = f"**{badge} {title.strip()}**"

    meta_parts: list[str] = []
    if pr_number:
        meta_parts.append(f"PR: https://github.com/{repo}/pull/{pr_number}")
    if head_sha:
        meta_parts.append(f"Commit: `{head_sha[:10]}`")
    if ticket:
        meta_parts.append(f"Ticket: {ticket}")
    meta_line = " | ".join(meta_parts)

    link_lines: list[str] = []
    if run_url:
        link_lines.append(f"Run: {run_url}")
    if report_url:
        link_lines.append(f"리포트: {report_url}")
    if comment_url:
        link_lines.append(f"댓글: {comment_url}")

    footer_lines: list[str] = []
    if question:
        footer_lines.append(f"질문: {question.strip()}")
    if action_code:
        footer_lines.append(f"진행하려면 `{action_code}`로 답장해 주세요.")

    body_parts: list[str] = []
    if summary.strip():
        body_parts.append(summary.strip())
    if probable_causes:
        causes = [f"- {item.strip()}" for item in probable_causes if str(item).strip()]
        if causes:
            body_parts.append("추정 원인:\n" + "\n".join(causes))
    body_text = "\n\n".join(body_parts)

    fixed_sections = [header]
    if meta_line:
        fixed_sections.append(meta_line)
    if link_lines:
        fixed_sections.append("\n".join(link_lines))
    if footer_lines:
        fixed_sections.append("\n".join(footer_lines))

    fixed_without_body = "\n".join(fixed_sections)
    if not body_text:
        return fixed_without_body[:DISCORD_SAFE_MAX_LEN]

    # Reserve room for header + meta + links + footer so links and ACT code are never truncated.
    separator_overhead = 4
    available_for_body = DISCORD_SAFE_MAX_LEN - len(fixed_without_body) - separator_overhead
    if available_for_body < 40:
        trimmed_body = body_text[: max(0, available_for_body)]
    elif len(body_text) > available_for_body:
        trimmed_body = body_text[: available_for_body - 3].rstrip() + "..."
    else:
        trimmed_body = body_text

    assembled: list[str] = [header]
    if meta_line:
        assembled.append(meta_line)
    if trimmed_body:
        assembled.append("")
        assembled.append(trimmed_body)
    if link_lines:
        assembled.append("")
        assembled.extend(link_lines)
    if footer_lines:
        assembled.append("")
        assembled.extend(footer_lines)
    return "\n".join(assembled)
