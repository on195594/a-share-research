"""Model labels for announcement-title semantics, validated against the frozen title batch."""
import hashlib
import json
import os
import time
from collections.abc import Callable

import anyio
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import Server
from mcp.shared.exceptions import MCPError

from a_share_research import db, runner_process
from a_share_research.model_profile import ActiveProfile
from a_share_research.prompts import render_prompt
from a_share_research.runner_mcp import object_schema, receipt, record_call_tool

STAGE = 'announcement_label'
INSTRUCTION_SOURCE = 'a_share_research/prompts/announcement_label_system.j2'
INSTRUCTION_VERSION = 'announcement-label-v1'
CONTEXT_URI = 'announcements://batch/context'
# Bounds one provider request; a first pass over a new scope (30 days) spans several batches.
BATCH_SIZE = 200
# The model reads what a title says happened; code owns what each label means for the scan.
SEVERITY = {
    'regulatory_action': 3, 'audit_opinion': 3, 'delisting': 3, 'litigation_default': 3, 'fund_occupation': 3,
    'forced_stake_loss': 3, 'inquiry_reply': 2, 'selldown_plan': 2, 'impairment': 2, 'external_shock': 2, 'none': None,
}
AUDIT = record_call_tool([STAGE])
AUDIT_SCHEMA = Draft202012Validator(AUDIT.input_schema)


class LabelError(ValueError):
    """The model did not return exactly one known label for every title of the batch."""


def submit_schema(count: int) -> dict:
    item = object_schema({'id': {'enum': list(range(1, count + 1))}, 'label': {'enum': list(SEVERITY)}})
    return object_schema({'labels': {'type': 'array', 'items': item}})


def parse(arguments: dict, count: int) -> list[str]:
    """Return labels in title order; constrained sampling is only preferred, so code checks every field."""
    items = arguments.get('labels') if isinstance(arguments, dict) and arguments.keys() == {'labels'} else None
    if not isinstance(items, list) or not all(isinstance(i, dict) and i.keys() == {'id', 'label'} for i in items):
        raise LabelError('标注须为 {labels: [{id, label}]}')
    labels: dict[int, str] = {}
    for item in items:
        number, label = item['id'], item['label']
        if type(number) is not int or not 1 <= number <= count:
            raise LabelError(f'未知标题编号 {number!r}')
        if label not in SEVERITY:
            raise LabelError(f'标题 {number} 的标签 {label!r} 不在枚举内')
        if number in labels:
            raise LabelError(f'标题 {number} 重复标注')
        labels[number] = label
    if missing := sorted(set(range(1, count + 1)) - labels.keys()):
        raise LabelError(f'缺少标题编号 {missing[:10]} 的标注')
    return [labels[n] for n in range(1, count + 1)]


class LabelSession:
    def __init__(self, scan_id: int, titles: list[str], active_profile: ActiveProfile,
                 record_call: Callable[[dict], None], *, pi_runtime: runner_process.PiRuntime):
        self.scan_id, self.titles, self.active_profile = scan_id, titles, active_profile
        self.record_call = record_call
        self.pi_runtime = pi_runtime
        self.system_prompt = render_prompt(f'{STAGE}_system.j2')
        self.audit = {
            'profile_sha256': active_profile.sha256,
            'code_commit': os.environ.get('GIT_COMMIT') or None,
            'instruction': {
                'source': INSTRUCTION_SOURCE,
                'version': INSTRUCTION_VERSION,
                'sha256': hashlib.sha256(self.system_prompt.encode('utf-8')).hexdigest(),
            },
        }
        # Runner startup gets a grace period; the runner caps the request itself at model_call_seconds.
        self.deadline = time.monotonic() + active_profile.profile.limits.model_call_seconds + 60
        self.labels: list[str] | None = None
        self.problem = '模型未提交公告标注'
        self.failure: Exception | None = None
        self.last_error_kind: str | None = None
        self.called = False

    def _context(self) -> dict:
        titles = json.dumps([{'id': i, 'title': t} for i, t in enumerate(self.titles, 1)], ensure_ascii=False)
        return dict(scan_id=self.scan_id, profile_sha256=self.active_profile.sha256,
                    remaining_ms=max(0, int((self.deadline - time.monotonic()) * 1000)),
                    system_prompt=self.system_prompt,
                    prompt=render_prompt(f'{STAGE}.j2', titles=titles))

    def _record(self, call):
        AUDIT_SCHEMA.validate(call)
        if self.called:
            raise ValueError('公告标注只允许一次模型调用')
        recorded = call | {
            'created_at': db.now(),
            'identity': call['identity'] | self.audit,
        }
        self.record_call(recorded)
        self.pi_runtime.verify(call['identity'])
        self.called = True
        self.last_error_kind = call['error_kind']
        return receipt({'attempt': 1})

    def _submit(self, arguments):
        if not self.called or self.labels is not None:
            raise ValueError('公告标注须对应本批唯一一次模型调用')
        try:
            self.labels = parse(arguments, len(self.titles))
        except LabelError as exc:
            self.problem = str(exc)
            return receipt({'error': self.problem}, error=True)
        return receipt({'status': 'accepted'})

    async def serve(self, read_stream, write_stream):
        resource = types.Resource(uri=CONTEXT_URI, name='batch_context', mime_type='application/json')
        tools = [types.Tool(name='submit_labels', description='提交本批全部公告标题的标签。',
                            input_schema=submit_schema(len(self.titles))), AUDIT]
        handlers = {'record_call': self._record, 'submit_labels': self._submit}

        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=[resource])

        async def read_resource(ctx, params):
            if str(params.uri) != CONTEXT_URI:
                raise MCPError(types.INVALID_PARAMS, '当前批次的上下文位于 ' + CONTEXT_URI)
            return types.ReadResourceResult(contents=[types.TextResourceContents(
                uri=resource.uri, mime_type=resource.mime_type, text=json.dumps(self._context(), ensure_ascii=False))])

        async def list_tools(ctx, params):
            return types.ListToolsResult(tools=tools)

        async def call_tool(ctx, params):
            try:
                handler = handlers.get(params.name)
                if handler is None:
                    raise MCPError(types.INVALID_PARAMS, '未知公告标注工具')
                return handler(params.arguments)
            except Exception as exc:
                self.failure = exc
                scope.cancel()
                await anyio.sleep_forever()

        server = Server('a-share-announcement-labels', on_list_tools=list_tools, on_call_tool=call_tool,
                        on_list_resources=list_resources, on_read_resource=read_resource)
        with anyio.CancelScope() as scope:
            await server.run(read_stream, write_stream, server.create_initialization_options())
        if self.failure is not None:
            raise self.failure


def label(scan_id: int, titles: list[str], record_call: Callable[[dict], None], *,
          active_profile: ActiveProfile, pi_runtime: runner_process.PiRuntime,
          run: Callable[[LabelSession], None] | None = None) -> list[str]:
    """Label the complete set under the scan's binding; preserve each attempt even if a later batch fails."""
    run = run or runner_process.run_labels
    result: list[str] = []
    for start in range(0, len(titles), BATCH_SIZE):
        session = LabelSession(scan_id, titles[start:start + BATCH_SIZE], active_profile, record_call, pi_runtime=pi_runtime)
        run(session)
        if session.labels is None:
            raise LabelError(session.problem)
        result.extend(session.labels)
    return result
