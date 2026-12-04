"""Adapt the pinned DSA web chat endpoints to the Codex stock-answer backend."""

import sys
from pathlib import Path


def replace(source, original, updated, count=1):
    if source.count(original) != count:
        raise ValueError(f"The pinned DSA chat source has changed near {original.splitlines()[0]!r}")
    return source.replace(original, updated)


def patch(source):
    source = replace(
        source,
        "from fastapi import APIRouter, Depends, HTTPException\n",
        "from fastapi import APIRouter, Depends, HTTPException, Request\n",
    )
    source = replace(
        source,
        "from src.config import get_config\n",
        "from src.config import get_config\nfrom src.services import codex_ask\n",
    )
    source = replace(
        source,
        '''\
    resolved = session_service.prepare_session_turn(
        config, session_id, request.message, request.effective_skills,
        context=_build_agent_chat_context(request, config, None),
''',
        '''\
    use_codex = codex_ask.enabled(config)
    requested_skills = None if use_codex else request.effective_skills
    context = _build_agent_chat_context(request, config, None)
    if use_codex:
        context = codex_ask.safe_context(context)
    resolved = session_service.prepare_session_turn(
        config, session_id, request.message, requested_skills,
        context=context,
''',
    )
    source = replace(
        source,
        "    executor = _build_executor(config, resolved.skill_selection.effective_skill_ids)\n",
        '''\
    if use_codex:
        executor = codex_ask.build_executor(config)
    else:
        executor = _build_executor(config, resolved.skill_selection.effective_skill_ids)
''',
    )
    source = replace(
        source,
        "    config = get_config()\n    from src.agent.agent_backend import AgentBackendConfigError",
        "    config = get_config()\n    if codex_ask.enabled(config):\n        return AgentModelsResponse(models=[])\n"
        "    from src.agent.agent_backend import AgentBackendConfigError",
    )
    source = replace(
        source,
        "def _build_skills_response(config) -> SkillsResponse:\n",
        "def _build_skills_response(config) -> SkillsResponse:\n"
        "    if codex_ask.enabled(config):\n        return SkillsResponse(skills=[])\n",
    )
    source = replace(
        source,
        "    request: ChatRequest,\n    session_service: AgentChatSessionService = Depends(get_agent_chat_session_service),\n",
        "    request: ChatRequest,\n    http_request: Request,\n"
        "    session_service: AgentChatSessionService = Depends(get_agent_chat_session_service),\n",
        count=2,
    )
    source = replace(
        source,
        "    config = get_config()\n    backend_id = _select_agent_chat_backend(config)\n",
        "    config = get_config()\n    if codex_ask.enabled(config):\n"
        "        codex_ask.validate_origin(http_request)\n        codex_ask.validate_request(request)\n"
        "    backend_id = _select_agent_chat_backend(config)\n",
        count=2,
    )
    source = replace(
        source,
        '        logger.error(f"Agent chat API failed: {e}")\n',
        '''\
        if backend_id == codex_ask.BACKEND:
            logger.warning("Codex Ask request failed")
            raise HTTPException(status_code=500, detail="问股暂时失败，请稍后重试。") from None
        logger.error(f"Agent chat API failed: {e}")
''',
    )
    source = replace(
        source,
        "def _get_agent_chat_status(config) -> Dict[str, Any]:\n",
        "def _get_agent_chat_status(config) -> Dict[str, Any]:\n"
        "    if codex_ask.enabled(config):\n        return codex_ask.status(config)\n",
    )
    source = replace(
        source,
        '    evaluation = evaluate_agent_backend_config(config)\n',
        '''\
    if codex_ask.enabled(config):
        evaluation = codex_ask.status(config)
    else:
        evaluation = evaluate_agent_backend_config(config)
''',
    )
    source = replace(
        source,
        '''\
            logger.error("Agent stream error: %s", exc)
            event = {
                "type": "error",
                "message": str(exc),
''',
        '''\
            if backend_id == codex_ask.BACKEND:
                logger.warning("Codex Ask stream failed")
                message = "问股暂时失败，请稍后重试。"
            else:
                logger.error("Agent stream error: %s", exc)
                message = str(exc)
            event = {
                "type": "error",
                "message": message,
''',
    )
    source = replace(
        source,
        '''\
                logger.error("Agent request preparation failed: %s", exc, exc_info=True)
''',
        '''\
                if backend_id == codex_ask.BACKEND:
                    logger.warning("Codex Ask request preparation failed")
                else:
                    logger.error("Agent request preparation failed: %s", exc, exc_info=True)
''',
    )
    return source


def patch_stock_questions(source):
    source = replace(
        source,
        "from src.agent.stock_scope import (\n",
        "from data_provider.us_index_mapping import is_us_stock_code\nfrom src.agent.stock_scope import (\n",
    )
    source = replace(
        source,
        "\ndef _qualification(text: str, operation) -> tuple[str, str]:\n",
        '''\
_US_STOCK_EVIDENCE_QUESTION = re.compile(
    r"\\s*(?:的\\s*)?(?:(?:最近|近期|最新|今天|今日|当前|上次)(?:的)?\\s*)?"
    r"(?:公司新闻|公司公告|新闻|资讯|公告|财报|财务报告|业绩|行情|报价|股价|研报)"
)


def _qualification(text: str, operation) -> tuple[str, str]:
''',
    )
    return replace(
        source,
        "            question = _OBJECT_QUESTION.match(text, subject.end)\n",
        '''\
            question = _OBJECT_QUESTION.match(text, subject.end)
            if (
                question is None and subject.kind == "code" and subject.identity is not None
                and subject.identity.asset_type == "stock" and is_us_stock_code(subject.identity.stock_code)
            ):
                question = _US_STOCK_EVIDENCE_QUESTION.match(text, subject.end)
''',
    )


if __name__ == "__main__":
    source, target, decision_source, decision_target = map(Path, sys.argv[1:])
    result = patch(source.read_text(encoding="utf-8"))
    compile(result, str(target), "exec")
    target.write_text(result, encoding="utf-8")
    decisions = patch_stock_questions(decision_source.read_text(encoding="utf-8"))
    compile(decisions, str(decision_target), "exec")
    decision_target.write_text(decisions, encoding="utf-8")
