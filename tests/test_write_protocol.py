"""Write protocol tests use synthetic data and never connect to a portal."""
import logging

import pytest

from b24_mcp import server
from b24_mcp.client import B24Error, Client
from b24_mcp.config import Config
from b24_mcp.writes import WRITE_METHODS

CFG = Config('https://example.bitrix24.ru/rest/101/synthetic-key-123/', 101)


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(server, 'allow_write', True)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)


def test_disabled_never_loads_config_or_writer(monkeypatch):
    monkeypatch.setattr(server, 'allow_write', False)
    monkeypatch.setattr(server, '_client', lambda: pytest.fail('disabled read'))
    monkeypatch.setattr(server, '_write_client', lambda: pytest.fail('disabled writer'))
    result = server.message_send(202, 'Hello', confirm=True)
    assert result['status'] == 'disabled'
    assert '--allow-write' in result['message']


def test_preview_has_recipient_no_writer(enabled, monkeypatch, portal):
    net = portal({'user.get': [{'result': [{'ID': '202', 'NAME': 'Example recipient'}]}]})
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    monkeypatch.setattr(server, '_write_client', lambda: pytest.fail('preview writer'))
    result = server.message_send(202, 'Hello')
    assert result['status'] == 'preview'
    assert result['sent'] is False
    assert result['preview']['recipient']['name'] == 'Example recipient'
    assert net.posts == ['user.get']


def test_confirm_sends_once_and_reads_back(enabled, portal, monkeypatch):
    net = portal({'user.get': [{'result': [{'ID': '202', 'NAME': 'Example recipient'}]}],
                  'im.message.add': [{'result': 303}],
                  'im.dialog.messages.get': [{'result': {'messages': [{'id': 303, 'text': 'Hello'}]}}]})
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = server.message_send(202, 'Hello', confirm=True)
    assert result['status'] == 'verified'
    assert result['id'] == 303
    assert 'IM_DIALOG=202' in result['url']
    assert net.posts == ['user.get', 'im.message.add', 'im.dialog.messages.get']


def test_secret_never_reaches_network_or_logs(enabled, monkeypatch, caplog):
    monkeypatch.setattr(server, '_write_client', lambda: pytest.fail('blocked writer'))
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('secret sent'))
    with caplog.at_level(logging.INFO):
        result = server.message_send(202, 'synthetic-key-123', confirm=True)
    assert result['status'] == 'blocked'
    assert 'synthetic-key-123' not in repr(result) + caplog.text


@pytest.mark.parametrize('method', sorted(WRITE_METHODS))
def test_read_factory_stays_physically_read_only(method, enabled, monkeypatch):
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('write escaped'))
    with pytest.raises(B24Error, match='WRITE_DISABLED'):
        server._client().call(method, {'MESSAGE': 'Hello'})

TASK = {'id': '401', 'title': 'Example task', 'description': '', 'responsibleId': '202',
        'createdBy': '101', 'status': '2', 'chatId': '501', 'groupId': '701',
        'stageId': '801', 'deadline': '2027-01-01T18:00:00+02:00',
        'auditors': ['203'], 'accomplices': [], 'action': {'edit': True}}
USER = {'ID': '202', 'NAME': 'Example recipient'}


def case(op):
    """Independent scripted REST responses for every supported write."""
    task = dict(TASK)
    script = {'tasks.task.get': [{'result': {'task': task}}]}
    kwargs = {'task_id': 401}
    if op in ('message_send', 'chat_message_send', 'channel_reply'):
        method = 'im.message.add'
        kwargs = {'text': 'Hello'}
        script = {'im.message.add': [{'result': 303}],
                  'im.dialog.messages.get': [{'result': {'messages': [{'id': 303, 'text': 'Hello'}]}}]}
        if op == 'message_send':
            kwargs['user_id'] = 202
            script['user.get'] = [{'result': [USER]}]
        else:
            kwargs['chat_id'] = 601
            script['im.chat.get'] = [{'result': {'id': 601, 'name': 'Example chat', 'type': 'chat'}}]
            if op == 'channel_reply':
                kwargs['post_id'] = 901
                script['im.chat.get'][0]['result']['type'] = 'channel'
                script['im.v2.Chat.Message.getContext'] = [{'result': {
                    'messages': [{'id': 901, 'chatId': 601}],
                    'commentInfo': [{'messageId': 901, 'chatId': 602, 'dialogId': 'chat602'}],
                }}]
    elif op == 'task_create':
        method = 'tasks.task.add'
        kwargs = {'title': 'Example task', 'responsible_id': 202}
        script = {'user.get': [{'result': [USER]}],
                  method: [{'result': {'task': {'id': '401'}}}],
                  'tasks.task.get': [{'result': {'task': task}}]}
    elif op == 'task_comment':
        method = 'task.commentitem.add'
        kwargs['text'] = 'Hello'
        script[method] = [{'result': 303}]
        script['im.dialog.messages.get'] = [{'result': {'messages': [{'id': 303, 'text': 'Hello'}]}}]
    elif op == 'task_move':
        method = 'task.stages.movetask'
        kwargs['stage_id'] = 802
        script['task.stages.get'] = [{'result': [{'ID': '801', 'TITLE': 'Open'}, {'ID': '802', 'TITLE': 'Next'}]}]
        script[method] = [{'result': True}]
        script['tasks.task.get'].append({'result': {'task': {**task, 'stageId': '802'}}})
    elif op == 'task_deadline_set':
        method = 'tasks.task.update'
        kwargs['deadline'] = '2027-02-01'
        script[method] = [{'result': True}]
        script['tasks.task.get'].append({'result': {'task': {**task, 'deadline': '2027-02-01T18:00:00+02:00'}}})
    elif op == 'task_complete':
        method = 'tasks.task.complete'
        script[method] = [{'result': True}]
        script['tasks.task.get'].append({'result': {'task': {**task, 'status': '5'}}})
    elif op == 'task_members_add':
        method = 'tasks.task.update'
        kwargs['auditors'] = [202]
        script['user.get'] = [{'result': [USER]}]
        script[method] = [{'result': True}]
        script['tasks.task.get'].append({'result': {'task': {**task, 'auditors': ['203', '202']}}})
    else:
        assert op == 'approval_decide'
        method = 'bizproc.task.complete'
        kwargs = {'approval_id': 1001, 'decision': 'approve', 'comment': 'Reviewed'}
        row = {'ID': '1001', 'NAME': 'Example approval', 'USER_ID': '101',
               'ACTIVITY': 'ApproveActivity', 'USER_STATUS': '0',
               'DOCUMENT_URL': '/bizproc/processes/?element_id=1701'}
        script = {'bizproc.task.list': [{'result': [row]}, {'result': [{**row, 'USER_STATUS': '1'}]}],
                  method: [{'result': True}]}
    return getattr(server, op), kwargs, script, method


OPS = ['message_send', 'chat_message_send', 'channel_reply', 'task_create', 'task_comment',
       'task_move', 'task_deadline_set', 'task_complete', 'task_members_add', 'approval_decide']


@pytest.mark.parametrize('op', OPS)
@pytest.mark.parametrize('confirm', [False, True])
def test_every_operation_preview_or_verified(op, confirm, portal, enabled, monkeypatch):
    tool, kwargs, script, method = case(op)
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    writers = []
    def factory(cfg):
        writers.append(cfg)
        return Client(cfg, allow_write=True)
    monkeypatch.setattr(server, '_write_client', factory)
    result = tool(**kwargs, confirm=confirm)
    assert result['status'] == ('verified' if confirm else 'preview'), result
    assert len(writers) == int(confirm)
    assert net.posts.count(method) == int(confirm)
    if confirm:
        assert result['id'] and result['url']
        assert net.posts[-1] in ('im.dialog.messages.get', 'tasks.task.get', 'bizproc.task.list')
    if op == 'channel_reply' and confirm:
        body = net.bodies[net.posts.index(method)]
        assert body['DIALOG_ID'] == ['chat602']
    if op == 'task_members_add' and confirm:
        body = net.bodies[net.posts.index(method)]
        assert body['fields[AUDITORS][0]'] == ['203']
        assert body['fields[AUDITORS][1]'] == ['202']


@pytest.mark.parametrize('op', OPS)
def test_every_operation_disabled(op, monkeypatch):
    tool, kwargs, _, _ = case(op)
    monkeypatch.setattr(server, 'allow_write', False)
    monkeypatch.setattr('b24_mcp.config.load', lambda: pytest.fail('disabled config'))
    assert tool(**kwargs, confirm=True)['status'] == 'disabled'


@pytest.mark.parametrize('op', OPS)
@pytest.mark.parametrize('outcome', [TimeoutError(), ConnectionResetError(), None, False])
def test_write_outcome_uses_id_or_readback_without_repeat(op, outcome, portal, enabled, monkeypatch):
    tool, kwargs, script, method = case(op)
    # False/null are unknown only when an ID is required; state changes can be
    # verified independently even when the response has no ID.
    state_only = op not in ('message_send', 'chat_message_send', 'channel_reply', 'task_create', 'task_comment')
    if outcome is None or outcome is False:
        script[method] = [{'result': outcome}]
    else:
        script[method] = [outcome]
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    if state_only and (outcome is None or outcome is False):
        assert result['status'] == 'verified', result
        assert net.posts.count(method) == 1
        assert net.posts[-1] in ('tasks.task.get', 'bizproc.task.list')
        return
    assert result['status'] == 'unknown_outcome', result
    assert net.posts.count(method) == 1
    assert net.posts[-1] == method
    assert 'перечитыванием' in result['message']


@pytest.mark.parametrize('op', OPS)
def test_permission_refusal_names_scope_without_description(op, portal, enabled, monkeypatch):
    tool, kwargs, script, method = case(op)
    script[method] = [{'error': 'ACCESS_DENIED', 'error_description': 'synthetic-key-123'}]
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'error'
    assert result['required_scope'] in ('im', 'task', 'bizproc')
    assert 'synthetic-key-123' not in repr(result)
    assert net.posts.count(method) == 1


@pytest.mark.parametrize('op', ['task_create', 'task_move', 'task_deadline_set', 'task_complete', 'task_members_add'])
def test_missing_verification_field_is_null_and_warned(op, portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case(op)
    keys = {'task_create': 'title', 'task_move': 'stageId', 'task_deadline_set': 'deadline',
            'task_complete': 'status', 'task_members_add': 'auditors'}
    row = script['tasks.task.get'][-1]['result']['task']
    row.pop(keys[op])
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verification_failed', result
    assert None in result['observed']['fields'].values()
    assert result['warnings']


def test_task_awaiting_control_is_not_closed(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('task_complete')
    script['tasks.task.get'][-1]['result']['task']['status'] = '4'
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verification_failed'
    assert any('awaiting' in w for w in result['warnings'])


def test_missing_chat_refuses_comment(portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('task_comment')
    script['tasks.task.get'][0]['result']['task'].pop('chatId')
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'error'
    assert method not in net.posts


def test_missing_members_refuses_blind_replacement(portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('task_members_add')
    script['tasks.task.get'][0]['result']['task'].pop('auditors')
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    assert tool(**kwargs, confirm=True)['status'] == 'error'
    assert method not in net.posts


@pytest.mark.parametrize('missing', ['post', 'thread', 'wrong_channel', 'inconsistent_thread'])
def test_channel_context_must_match_before_send(missing, portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('channel_reply')
    ctx = script['im.v2.Chat.Message.getContext'][0]['result']
    if missing == 'post':
        ctx['messages'] = []
    elif missing == 'thread':
        ctx['commentInfo'] = []
    elif missing == 'wrong_channel':
        ctx['messages'][0]['chatId'] = 603
    else:
        ctx['commentInfo'][0]['dialogId'] = 'chat603'
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    assert tool(**kwargs, confirm=True)['status'] == 'error'
    assert method not in net.posts


@pytest.mark.parametrize('chat_type', ['channel', 'openChannel', 'generalChannel', None])
def test_group_tool_cannot_accidentally_publish_to_channel(chat_type, portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('chat_message_send')
    script['im.chat.get'][0]['result']['type'] = chat_type
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    assert tool(**kwargs, confirm=True)['status'] == 'error'
    assert method not in net.posts


def test_readback_failure_does_not_repeat_write(portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('task_complete')
    script['tasks.task.get'][-1] = {'error': 'ACCESS_DENIED'}
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verification_failed'
    assert result['sent'] is True
    assert net.posts.count(method) == 1


@pytest.mark.asyncio
async def test_write_schemas_confirm_false_by_default():
    tools = {t.name: t for t in await server.mcp.list_tools()}
    for op in OPS:
        assert tools[op].inputSchema['properties']['confirm']['default'] is False


def test_attachments_upload_checked_snapshot_then_verify(portal, enabled, monkeypatch, tmp_path):
    path = tmp_path / 'example.txt'
    path.write_text('checked content')
    script = {'user.get': [{'result': [USER]}],
              'disk.storage.getlist': [{'result': [{'ROOT_OBJECT_ID': '1101'}]}],
              'disk.folder.uploadfile': [{'result': {'ID': '1201'}}],
              'im.disk.file.commit': [{'result': {'MESSAGE_ID': '1301', 'DISK_ID': ['1401']}}],
              'im.dialog.messages.get': [{'result': {'messages': [
                  {'id': 1301, 'text': 'Hello', 'params': {'FILE_ID': ['1401']}}]}}]}
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    def factory(cfg):
        path.write_text('synthetic-key-123')  # Changed after checking.
        return Client(cfg, allow_write=True)
    monkeypatch.setattr(server, '_write_client', factory)
    result = server.message_send(202, 'Hello', [str(path)], confirm=True)
    assert result['status'] == 'verified', result
    import base64
    index = net.posts.index('disk.folder.uploadfile')
    assert base64.b64decode(net.bodies[index]['fileContent[1]'][0]) == b'checked content'
    assert 'im.message.add' not in net.posts


@pytest.mark.parametrize('content', ['synthetic-key-123', 'https://example.bitrix24.ru/rest/202/other-secret-123/'])
def test_secret_attachment_blocked_before_any_network(content, enabled, monkeypatch, tmp_path):
    path = tmp_path / 'example.txt'
    path.write_text(content)
    monkeypatch.setattr('urllib.request.urlopen', lambda *a, **k: pytest.fail('secret sent'))
    result = server.message_send(202, attachments=[str(path)], confirm=True)
    assert result['status'] == 'blocked'
    assert content not in repr(result)


def test_clearing_deadline_accepts_explicit_null(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('task_deadline_set')
    kwargs['deadline'] = ''
    script['tasks.task.get'][-1]['result']['task']['deadline'] = None
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    assert tool(**kwargs, confirm=True)['status'] == 'verified'


def test_created_task_link_uses_readback_owner(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('task_create')
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: Config(CFG.webhook, None))
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verified'
    assert '/user/101/tasks/task/view/401/' in result['url']


def test_readback_secret_is_hidden_without_losing_write_id(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('task_create')
    script['tasks.task.get'][0]['result']['task']['title'] = 'synthetic-key-123'
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert 'synthetic-key-123' not in repr(result)
    assert result['status'] == 'verification_failed'
    assert result['sent'] is True and result['id'] == 401


@pytest.mark.parametrize('url', ['/bizproc/processes/?list_id=1601&element_id=1701',
                                'https://example.bitrix24.ru/bizproc/processes/?element_id=1701'])
def test_approval_uses_portal_document_link(url, portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('approval_decide')
    script['bizproc.task.list'][0]['result'][0]['DOCUMENT_URL'] = url
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs)
    assert result['url'] == ('https://example.bitrix24.ru' + url if url.startswith('/') else url)


@pytest.mark.parametrize('url', [None, '//outside.example/path',
                                'https://example.bitrix24.ru@outside.example/path'])
def test_approval_missing_or_foreign_link_warns(url, portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('approval_decide')
    script['bizproc.task.list'][0]['result'][0]['DOCUMENT_URL'] = url
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs)
    assert result['url'] is None and result['warnings']


def test_approval_secret_in_link_is_not_returned(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('approval_decide')
    script['bizproc.task.list'][0]['result'][0]['DOCUMENT_URL'] = '/view/?token=synthetic-key-123'
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs)
    assert 'synthetic-key-123' not in repr(result)
    assert result['status'] == 'blocked'


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature'])
@pytest.mark.parametrize('confirm', [False, True])
def test_approval_authorized_document_link_blocks_operation(parameter, confirm, portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('approval_decide')
    script['bizproc.task.list'][0]['result'][0]['DOCUMENT_URL'] = '/view/?' + parameter + '=remote-credential'
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=confirm)
    assert 'remote-credential' not in repr(result)
    assert result['url'] is None
    assert result['status'] == 'blocked' and result['sent'] is False
    assert 'bizproc.task.complete' not in net.posts


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature'])
@pytest.mark.parametrize('confirm', [False, True])
def test_write_authorized_text_blocks_before_portal_access(parameter, confirm, portal, enabled, monkeypatch):
    text = 'See https://example.bitrix24.ru/file?' + parameter + '=remote-credential'
    tool, kwargs, script, _ = case('task_create')
    kwargs['description'] = text
    script['tasks.task.get'][0]['result']['task']['description'] = text
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=confirm)
    assert result['status'] == 'blocked' and result['sent'] is False
    assert 'remote-credential' not in repr(result)
    assert not net.posts


@pytest.mark.parametrize('parameter', ['auth', 'token', 'signature'])
@pytest.mark.parametrize('prefix', ['https://portal.invalid/file', '/file', '//portal.invalid/file'])
@pytest.mark.parametrize('separator', ['?', '&amp;', '&#38;', '&#x26;'])
def test_write_facade_sanitizes_successful_results(parameter, prefix, separator, enabled, monkeypatch):
    from b24_mcp.writes import Protocol

    text = prefix + separator + parameter + '=remote-credential'
    raw = {'status': 'verified', 'observed': {'text': text}, 'warnings': [text]}
    monkeypatch.setattr(Protocol, 'run', lambda *args, **kwargs: raw)
    result = server.task_create(title='Example task', responsible_id=202, confirm=True)
    assert result['status'] == 'verified'
    assert 'remote-credential' not in repr(result)
    assert 'remote-credential' in repr(raw)


@pytest.mark.parametrize('status', ['preview', 'verified', 'error', 'unknown_outcome', 'verification_failed', 'blocked'])
def test_protocol_result_sanitizes_all_response_fields(status):
    from b24_mcp.writes import Protocol

    protocol = Protocol(Client(CFG), lambda: pytest.fail('writer'), CFG)
    url = 'https://example.bitrix24.ru/file?signature=remote-credential'
    protocol.warnings.append(url)
    result = protocol.result(status, message=url, preview={'text': url})
    assert 'remote-credential' not in repr(result)


def test_approval_disappearing_is_not_proof_of_decision(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('approval_decide')
    script['bizproc.task.list'][-1]['result'] = []
    portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verification_failed'
    assert result['observed']['USER_STATUS'] is None
    assert result['warnings']


def test_approval_rejects_correctly(portal, enabled, monkeypatch):
    tool, kwargs, script, method = case('approval_decide')
    kwargs['decision'] = 'reject'
    script['bizproc.task.list'][-1]['result'][0]['USER_STATUS'] = '2'
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    assert tool(**kwargs, confirm=True)['status'] == 'verified'
    assert net.bodies[net.posts.index(method)]['STATUS'] == ['2']


def test_observer_without_edit_uses_chat_add(portal, enabled, monkeypatch):
    tool, kwargs, script, _ = case('task_members_add')
    script['tasks.task.get'][0]['result']['task']['action'] = {'edit': False}
    script['im.chat.user.add'] = [{'result': True}]
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = tool(**kwargs, confirm=True)
    assert result['status'] == 'verified', result
    assert 'im.chat.user.add' in net.posts
    assert 'tasks.task.update' not in net.posts


def test_files_only_message(portal, enabled, monkeypatch, tmp_path):
    p = tmp_path / 'example.txt'
    p.write_text('Public content')
    net = portal({'user.get': [{'result': [USER]}],
                  'disk.storage.getlist': [{'result': [{'ROOT_OBJECT_ID': 1101}]}],
                  'disk.folder.uploadfile': [{'result': {'ID': 1201}}],
                  'im.disk.file.commit': [{'result': {'MESSAGE_ID': 1301, 'DISK_ID': [1401]}}],
                  'im.dialog.messages.get': [{'result': {'messages': [
                      {'id': 1301, 'text': '', 'params': {'FILE_ID': [1401]}}]}}]})
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = server.message_send(202, attachments=[str(p)], confirm=True)
    assert result['status'] == 'verified', result
    assert 'im.message.add' not in net.posts


@pytest.mark.parametrize('step', ['disk.folder.uploadfile', 'im.disk.file.commit'])
def test_attachment_ambiguous_step_is_not_repeated(step, portal, enabled, monkeypatch, tmp_path):
    p = tmp_path / 'example.txt'
    p.write_text('Public content')
    script = {'user.get': [{'result': [USER]}],
              'disk.storage.getlist': [{'result': [{'ROOT_OBJECT_ID': 1101}]}],
              'disk.folder.uploadfile': [{'result': {'ID': 1201}}],
              'im.disk.file.commit': [{'result': {'MESSAGE_ID': 1301, 'DISK_ID': [1401]}}]}
    script[step] = [TimeoutError()]
    net = portal(script)
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = server.message_send(202, attachments=[str(p)], confirm=True)
    assert result['status'] == 'unknown_outcome' and result['sent'] is None
    assert net.posts[-1] == step and net.posts.count(step) == 1
    assert result['completed_steps'] == ([] if step == 'disk.folder.uploadfile' else
                                         [{'method': 'disk.folder.uploadfile', 'id': 1201}])


def test_missing_copy_ids_are_not_assumed_verified(portal, enabled, monkeypatch, tmp_path):
    p = tmp_path / 'example.txt'
    p.write_text('Public content')
    portal({'user.get': [{'result': [USER]}],
            'disk.storage.getlist': [{'result': [{'ROOT_OBJECT_ID': 1101}]}],
            'disk.folder.uploadfile': [{'result': {'ID': 1201}}],
            'im.disk.file.commit': [{'result': {'MESSAGE_ID': 1301}}],
            'im.dialog.messages.get': [{'result': {'messages': [
                {'id': 1301, 'text': '', 'params': {'FILE_ID': [1201]}}]}}]})
    monkeypatch.setattr('b24_mcp.config.load', lambda: CFG)
    result = server.message_send(202, attachments=[str(p)], confirm=True)
    assert result['status'] == 'verification_failed'
    assert result['sent'] is True and result['id'] == 1301
    assert any('DISK_ID' in warning for warning in result['warnings'])
