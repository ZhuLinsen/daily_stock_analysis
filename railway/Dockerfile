FROM node:22-alpine AS codex-cli

RUN npm install --prefix /opt/codex-install --ignore-scripts --no-audit --no-fund @openai/codex@0.144.3 \
    && mv /opt/codex-install/node_modules/@openai/codex-linux-*/vendor/* /opt/codex-runtime \
    && /opt/codex-runtime/bin/codex --version

FROM ghcr.io/zhulinsen/daily_stock_analysis:v3.35.0@sha256:0a62ca6e930a9c8fdac447d4306a9210166ca4b3eb8896b3a31f457361cf0d95 AS dsa-base

FROM dsa-base AS runtime-patches

# Treat a missing tool channel as optional for an explicitly CLI-only setup.
RUN python - <<'PY'
from pathlib import Path

source = Path('/app/src/services/system_config_service.py').read_text(encoding='utf-8')
original = '        agent_check = self._build_setup_agent_llm_check(effective_map, llm_check)\n'
if source.count(original) != 1:
    raise SystemExit('The pinned DSA setup check has changed')
updated = original + '''\
        if (
            agent_check["status"] == "needs_action"
            and llm_check["status"] == "configured"
            and normalize_backend_id(
                effective_map.get("GENERATION_BACKEND"), default=LITELLM_BACKEND_ID
            ) == CODEX_CLI_BACKEND_ID
            and (effective_map.get("AGENT_MODE") or "").strip().lower() == "false"
            and not self._update_activates_agent_path(effective_map, {"AGENT_SKILLS"})
        ):
            agent_check = {
                **agent_check,
                "required": False,
                "status": "optional",
                "message": "普通分析使用 Codex CLI。问股等 Agent 工具调用需要单独配置 LiteLLM 渠道。",
            }
'''
patched = source.replace(original, updated, 1)
original_status = '''\
        return AgentBackendStatusService(
            config=Config.get_instance(),
        ).get_status()
'''
updated_status = '''\
        from src.services import codex_ask

        config = Config.get_instance()
        if codex_ask.enabled(config):
            return codex_ask.status(config)
        return AgentBackendStatusService(config=config).get_status()
'''
if patched.count(original_status) != 1:
    raise SystemExit('The pinned DSA chat settings status has changed')
patched = patched.replace(original_status, updated_status, 1)
compile(patched, 'system_config_service.py', 'exec')
Path('/tmp/system_config_service.py').write_text(patched, encoding='utf-8')
PY

# Refresh the explicitly enabled US feeds and leave the default templates opt-in.
RUN python - <<'PY'
from pathlib import Path

source = Path('/app/src/services/intelligence_service.py').read_text(encoding='utf-8')
replacements = (
    ('def fetch_enabled_sources(self)', 'def fetch_enabled_sources(self, *, market: Optional[str] = None)'),
    ('self.repo.list_sources(enabled=True, page=', 'self.repo.list_sources(enabled=True, market=market, page='),
    (
        '            bootstrap = self.ensure_default_sources_enabled()\n'
        '            fetch = self.fetch_enabled_sources()\n',
        '            bootstrap = {"created_count": 0, "enabled_count": 0, "error_count": 0, "errors": [], "total": 0}\n'
        '            fetch = self.fetch_enabled_sources(market="us")\n',
    ),
)
for (original, updated), expected_count in zip(replacements, (1, 2, 1), strict=True):
    if source.count(original) != expected_count:
        raise SystemExit('The pinned DSA intelligence refresh has changed')
    source = source.replace(original, updated)

compile(source, 'intelligence_service.py', 'exec')
Path('/tmp/intelligence_service.py').write_text(source, encoding='utf-8')
PY

# Give each configured US ticker feed a recent item before filling by recency.
RUN python - <<'PY'
from pathlib import Path

source = Path('/app/src/core/pipeline.py').read_text(encoding='utf-8')
original = '''\
                payload = service.list_items(published_days=days, page=1, page_size=limit, **filters)
                for item in payload.get("items", []):
                    if not isinstance(item, dict):
                        continue
'''
updated = '''\
                by_source = market == "us" and filters["scope_type"] == "symbol"
                payload = service.list_items(
                    published_days=days, page=1, page_size=100 if by_source else limit, **filters
                )
                items = [item for item in payload.get("items", []) if isinstance(item, dict)]
                if by_source:
                    first_by_source = {}
                    remaining = []
                    for item in items:
                        source_id = item.get("source_id")
                        if source_id in first_by_source:
                            remaining.append(item)
                        else:
                            first_by_source[source_id] = item
                    items = [*first_by_source.values(), *remaining]
                for item in items:
'''
if source.count(original) != 1:
    raise SystemExit('The pinned DSA ticker evidence query has changed')
patched = source.replace(original, updated, 1)
compile(patched, 'pipeline.py', 'exec')
Path('/tmp/pipeline.py').write_text(patched, encoding='utf-8')
PY

COPY --chmod=0444 patch_report_news.py report_news.py patch_codex_usage.py patch_codex_ask.py codex_ask.py /tmp/
RUN python /tmp/patch_report_news.py /app/src/services/history_service.py /tmp/history_service.py \
    && python /tmp/patch_codex_usage.py /app/src/llm/local_cli_backend.py /tmp/local_cli_backend.py \
    && python /tmp/patch_codex_ask.py /app/api/v1/endpoints/agent.py /tmp/agent.py \
        /app/src/agent/chat_object_decision.py /tmp/chat_object_decision.py

RUN python - <<'PY'
from pathlib import Path

source = Path('/app/src/services/generation_backend_status_service.py').read_text(encoding='utf-8')
import_line = 'from src.llm.backend_registry import (\n'
original = '            "usage_available": backend_id == LITELLM_BACKEND_ID,\n'
if source.count(original) != 1 or source.count(import_line) != 1:
    raise SystemExit('The pinned DSA usage capability has changed')
source = source.replace(import_line, import_line + '    CODEX_CLI_BACKEND_ID,\n', 1)
source = source.replace(original, '            "usage_available": backend_id in {LITELLM_BACKEND_ID, CODEX_CLI_BACKEND_ID},\n', 1)
compile(source, 'generation_backend_status_service.py', 'exec')
Path('/tmp/generation_backend_status_service.py').write_text(source, encoding='utf-8')
PY

FROM dsa-base

ENV ENV_FILE=/app/data/runtime.env \
    DATABASE_PATH=/app/data/stock_analysis.db \
    TZ=America/New_York \
    NEWS_INTEL_AUTO_FETCH_ENABLED=true \
    DSA_CODEX_ASK_ENABLED=true \
    PATH="/opt/dsa-codex/bin:/opt/dsa-codex/codex-path:${PATH}"

COPY --from=codex-cli /opt/codex-runtime/ /opt/dsa-codex/
COPY --from=runtime-patches --chmod=0444 /tmp/system_config_service.py /app/src/services/system_config_service.py
COPY --from=runtime-patches --chmod=0444 /tmp/intelligence_service.py /app/src/services/intelligence_service.py
COPY --from=runtime-patches --chmod=0444 /tmp/pipeline.py /app/src/core/pipeline.py
COPY --from=runtime-patches --chmod=0444 /tmp/history_service.py /app/src/services/history_service.py
COPY --from=runtime-patches --chmod=0444 /tmp/report_news.py /app/src/services/report_news.py
COPY --from=runtime-patches --chmod=0444 /tmp/local_cli_backend.py /app/src/llm/local_cli_backend.py
COPY --from=runtime-patches --chmod=0444 /tmp/generation_backend_status_service.py /app/src/services/generation_backend_status_service.py
COPY --from=runtime-patches --chmod=0444 /tmp/codex_ask.py /app/src/services/codex_ask.py
COPY --from=runtime-patches --chmod=0444 /tmp/agent.py /app/api/v1/endpoints/agent.py
COPY --from=runtime-patches --chmod=0444 /tmp/chat_object_decision.py /app/src/agent/chat_object_decision.py
RUN ln -s /app/data/codex /home/dsa/.codex
COPY --chmod=0444 railway_start.py /app/railway_start.py

CMD ["python", "/app/railway_start.py"]
