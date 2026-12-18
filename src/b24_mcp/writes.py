"""Opt-in writes: resolve, preview, confirm, send once, read back.

The reader remains read-only. The writer factory is evaluated only after a
confirmed, validated plan. No raw REST tool or arbitrary field dictionary is
exposed to the agent. Errors never echo payloads or remote descriptions.
"""
from __future__ import annotations

import base64
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .client import B24Error, Client, _flatten
from .outbound_guard import OutboundBlocked, OutboundGuard
from .read_support import sanitize_file_links

WRITE_METHODS = frozenset({
    'im.message.add', 'im.disk.file.commit', 'disk.folder.uploadfile',
    'task.commentitem.add', 'task.stages.movetask', 'tasks.task.add',
    'tasks.task.update', 'tasks.task.complete', 'im.chat.user.add',
    'bizproc.task.complete',
})
WRITE_TOOLS = {
    'message_send', 'chat_message_send', 'channel_reply', 'task_create', 'task_comment',
    'task_move', 'task_deadline_set', 'task_complete', 'task_members_add', 'approval_decide',
}
CHANNEL_TYPES = {'channel', 'openChannel', 'generalChannel'}


def number(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        result = int(str(value))
        return result if result > 0 else None
    except (ValueError, TypeError):
        return None


def field(row: dict, key: str, default: Any = None) -> Any:
    camel = key.lower().split('_')
    camel = camel[0] + ''.join(part.title() for part in camel[1:])
    for variant in (key, key.lower(), camel):
        if variant in row:
            return row[variant]
    return default


def deadline(value: str) -> str:
    value = value.strip()
    if not value:
        return ''  # Explicitly clear an existing deadline.
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        value += 'T18:00:00'
    datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value


def same_deadline(expected: str, actual: Any) -> bool:
    if not expected:
        return actual in (None, '', False)
    if not isinstance(actual, str) or not actual:
        return False
    try:
        a = datetime.fromisoformat(expected.replace('Z', '+00:00'))
        b = datetime.fromisoformat(actual.replace('Z', '+00:00'))
        if a.tzinfo is None:
            return a == b.replace(tzinfo=None)
        return a == b
    except ValueError:
        return False


def member_ids(value: Any) -> list[int]:
    if isinstance(value, dict):
        value = list(value.values())
    if not isinstance(value, list) or any(number(v) is None for v in value):
        raise ValueError('Participant field unavailable; refusing to replace it blindly')
    return list(dict.fromkeys(number(v) for v in value))


class Protocol:
    def __init__(self, reader: Client, writer_factory: Callable[[], Client], cfg):
        self.reader = reader
        self.writer_factory = writer_factory
        self.guard = OutboundGuard(cfg)
        self.preview: dict[str, Any] = {}
        self.warnings: list[str] = []
        self.completed: list[dict] = []
        self.sent: bool | None = False
        self.id: int | None = None
        self.url: str | None = None
        self.scope = 'im'
        self.step = 'prepare'
        self.expected: dict = {}
        self.dialog: str | None = None
        self.snapshots: dict[Path, bytes] = {}
        self.file_ids: list[int] = []
        self.committed_file_ids: list[int] = []
        self.file_message: int | None = None
        self.method = ''
        self.params: dict = {}
        self.task_id: int | None = None
        self.noop = False

    def read(self, method: str, params: dict) -> Any:
        self.scope = self.scope_for(method)
        return self.reader.call(method, params)

    @staticmethod
    def scope_for(method: str) -> str:
        return {'task': 'task', 'tasks': 'task', 'user': 'user',
                'bizproc': 'bizproc', 'disk': 'disk'}.get(method.split('.')[0], 'im')

    def warn_missing(self, row: dict, keys: list[str]) -> None:
        for key in keys:
            if field(row, key) is None:
                self.warnings.append(f'{key}: field unavailable on this portal')

    def people(self, ids: list[int]) -> list[dict]:
        result = []
        for uid in dict.fromkeys(ids):
            if number(uid) is None:
                raise ValueError('Positive user ID required')
            rows = self.read('user.get', {'ID': uid})
            row = next((r for r in rows or [] if isinstance(r, dict) and number(field(r, 'ID')) == uid), None)
            if not row:
                raise ValueError('Recipient not found or inaccessible')
            if field(row, 'ACTIVE') in (False, 'N'):
                raise ValueError('Recipient is inactive')
            name = ' '.join(str(field(row, k) or '') for k in ('NAME', 'LAST_NAME')).strip()
            result.append({'id': uid, 'name': name or None})
            if not name:
                self.warnings.append('Recipient name unavailable')
        return result

    def task(self, task_id: int) -> dict:
        data = self.read('tasks.task.get', {'taskId': task_id, 'select': [
            'ID', 'TITLE', 'DESCRIPTION', 'RESPONSIBLE_ID', 'CREATED_BY', 'STATUS',
            'CHAT_ID', 'GROUP_ID', 'STAGE_ID', 'DEADLINE', 'AUDITORS', 'ACCOMPLICES', 'ACTION',
        ]})
        row = data.get('task') if isinstance(data, dict) else None
        if not isinstance(row, dict) or number(field(row, 'ID')) != task_id:
            raise ValueError('Task not found or inaccessible')
        return row

    def prepare_message(self, op: str, args: dict) -> None:
        text = args.get('text', '')
        if not text.strip() and not self.snapshots:
            raise ValueError('Message is empty')
        if len(text) > 8000:
            raise ValueError('Message exceeds 8000 characters')
        if op == 'message_send':
            uid = args['user_id']
            self.preview['recipient'] = self.people([uid])[0]
            self.dialog = str(uid)
        else:
            chat_id = args['chat_id']
            info = self.read('im.chat.get', {'DIALOG_ID': f'chat{chat_id}'})
            if not isinstance(info, dict) or not info.get('type'):
                raise ValueError('Chat type unavailable; refusing blind delivery')
            self.dialog = f'chat{chat_id}'
            self.preview['recipient'] = {'id': chat_id, 'name': info.get('name'), 'type': info['type']}
            if not info.get('name'):
                self.warnings.append('Chat name unavailable')
            if op == 'channel_reply':
                if info['type'] not in CHANNEL_TYPES:
                    raise ValueError('Target is not a channel')
                post_id = args['post_id']
                ctx = self.read('im.v2.Chat.Message.getContext', {'id': post_id, 'range': 0})
                ctx = ctx if isinstance(ctx, dict) else {}
                post = next((m for m in ctx.get('messages') or [] if
                             number(m.get('id')) == post_id and number(field(m, 'CHAT_ID')) == chat_id), None)
                thread = next((t for t in ctx.get('commentInfo') or [] if
                               number(t.get('messageId')) == post_id and number(t.get('chatId'))), None)
                if not post or not thread:
                    raise ValueError('Post or comment thread unavailable; no channel post sent')
                self.dialog = f"chat{number(thread['chatId'])}"
                if thread.get('dialogId') and thread['dialogId'] != self.dialog:
                    raise ValueError('Inconsistent comment thread')
                self.preview['post_id'] = post_id
            elif info['type'] in CHANNEL_TYPES or info['type'] == 'comment':
                raise ValueError('Use channel_reply for channel comments')
        self.preview.update({'dialog_id': self.dialog, 'text': text})
        self.method = 'im.message.add'
        self.params = {'DIALOG_ID': self.dialog, 'MESSAGE': text}
        self.url = f'{self.reader.portal}/online/?IM_DIALOG={self.dialog}'

    def prepare_task(self, op: str, args: dict) -> None:
        if op == 'task_create':
            if not args['title'].strip():
                raise ValueError('Task title is empty')
            members = self.people([args['responsible_id']] + args.get('auditors', []) + args.get('accomplices', []))
            fields = {'TITLE': args['title'], 'DESCRIPTION': args.get('description', ''),
                      'RESPONSIBLE_ID': args['responsible_id']}
            for k, arg in [('AUDITORS', 'auditors'), ('ACCOMPLICES', 'accomplices')]:
                if args.get(arg):
                    fields[k] = list(dict.fromkeys(args[arg]))
            if args.get('group_id'):
                fields['GROUP_ID'] = args['group_id']
            if args.get('deadline'):
                fields['DEADLINE'] = deadline(args['deadline'])
            self.method, self.params = 'tasks.task.add', {'fields': fields}
            self.expected = fields
            self.preview.update({'fields': fields, 'participants': members})
            return
        self.task_id = args['task_id']
        row = self.task(self.task_id)
        self.warn_missing(row, ['TITLE', 'CHAT_ID', 'DEADLINE', 'STAGE_ID'])
        self.preview['task'] = {k: field(row, k) for k in ('ID', 'TITLE', 'STATUS', 'CHAT_ID', 'GROUP_ID', 'STAGE_ID', 'DEADLINE')}
        owner = number(field(row, 'CREATED_BY')) or self.reader.user_id
        self.url = f'{self.reader.portal}/company/personal/user/{owner}/tasks/task/view/{self.task_id}/' if owner else None
        if not self.url:
            self.warnings.append('Task owner unavailable; direct task link unavailable')
        self.id = self.task_id
        if op == 'task_comment':
            text = args['text'].replace('\\n', '\n').strip()
            if not text or len(text) > 8000:
                raise ValueError('Task comment must contain 1–8000 characters')
            chat_id = number(field(row, 'CHAT_ID'))
            if chat_id is None:
                raise ValueError('CHAT_ID unavailable; cannot deliver and verify a task chat comment')
            self.dialog = f'chat{chat_id}'
            self.method = 'task.commentitem.add'
            self.params = {'TASKID': self.task_id, 'FIELDS': {'POST_MESSAGE': text}}
            self.preview['text'] = text
        elif op == 'task_move':
            group = number(field(row, 'GROUP_ID'))
            current = field(row, 'STAGE_ID')
            if not group or current is None:
                raise ValueError('Group or stage unavailable; refusing blind move')
            # A board with no stages can be mutated by task.stages.get; only
            # query a board after an existing task stage has been observed.
            if str(current) == '0':
                raise ValueError('No explicit task stage; resolve the board in the portal first')
            stages = self.read('task.stages.get', {'entityId': group})
            stages = list(stages.values()) if isinstance(stages, dict) else stages
            goal = next((s for s in stages or [] if number(field(s, 'ID')) == args['stage_id']), None)
            if goal is None:
                raise ValueError('Target stage is not in this task group')
            self.expected = {'GROUP_ID': group, 'STAGE_ID': args['stage_id']}
            self.noop = str(current) == str(args['stage_id'])
            self.method = 'task.stages.movetask'
            self.params = {'id': self.task_id, 'stageId': args['stage_id']}
            self.preview['target_stage'] = {'id': args['stage_id'], 'title': field(goal, 'TITLE')}
        elif op == 'task_deadline_set':
            target = deadline(args['deadline'])
            self.expected = {'DEADLINE': target}
            self.noop = field(row, 'DEADLINE') is not None and same_deadline(target, field(row, 'DEADLINE'))
            self.method, self.params = 'tasks.task.update', {'taskId': self.task_id, 'fields': self.expected}
        elif op == 'task_complete':
            status = field(row, 'STATUS')
            if status is None or str(status) == '4':
                raise ValueError('Task status unavailable or awaiting owner control')
            self.noop = str(status) == '5'
            self.expected = {'STATUS': '5'}
            self.method, self.params = 'tasks.task.complete', {'taskId': self.task_id}
        elif op == 'task_members_add':
            people = self.people(args.get('auditors', []) + args.get('accomplices', []))
            if not people:
                raise ValueError('At least one participant required')
            for key, arg in [('AUDITORS', 'auditors'), ('ACCOMPLICES', 'accomplices')]:
                if args.get(arg):
                    old = member_ids(field(row, key))
                    target = list(dict.fromkeys(old + args[arg]))
                    if target != old:
                        self.expected[key] = target
            self.noop = not self.expected
            action = field(row, 'ACTION')
            if isinstance(action, dict) and action.get('edit') in (False, 'N', 0) and set(self.expected) == {'AUDITORS'}:
                chat_id = number(field(row, 'CHAT_ID'))
                if chat_id is None:
                    raise ValueError('Task chat unavailable for adding observers')
                old = member_ids(field(row, 'AUDITORS'))
                self.method = 'im.chat.user.add'
                self.params = {'CHAT_ID': chat_id, 'USERS': [i for i in self.expected['AUDITORS'] if i not in old]}
            else:
                self.method, self.params = 'tasks.task.update', {'taskId': self.task_id, 'fields': self.expected}
            self.preview['participants'] = people
        self.preview['fields'] = self.expected

    def approval(self, task_id: int, owner: int) -> dict | None:
        rows = self.read('bizproc.task.list', {'filter': {'ID': task_id, 'USER_ID': owner},
                         'select': ['ID', 'NAME', 'USER_ID', 'STATUS', 'USER_STATUS', 'ACTIVITY', 'DOCUMENT_URL']})
        return next((r for r in rows or [] if isinstance(r, dict) and number(field(r, 'ID')) == task_id
                     and number(field(r, 'USER_ID')) == owner), None)

    def prepare_approval(self, args: dict) -> None:
        self.task_id = args['approval_id']
        self.id = self.task_id
        owner = self.reader.user_id
        if owner is None:
            current = self.read('user.current', {})
            owner = number(field(current, 'ID')) if isinstance(current, dict) else None
        if owner is None:
            raise ValueError('Webhook owner unavailable')
        self.approval_owner = owner
        row = self.approval(self.task_id, owner)
        if not row or field(row, 'ACTIVITY') != 'ApproveActivity' or str(field(row, 'USER_STATUS')) != '0':
            raise ValueError('Active document approval assigned to webhook owner required')
        from urllib.parse import urljoin, urlsplit
        document_url = field(row, 'DOCUMENT_URL')
        if isinstance(document_url, str) and document_url.strip():
            candidate = urljoin(self.reader.portal + '/', document_url)
            parsed, portal = urlsplit(candidate), urlsplit(self.reader.portal)
            if (parsed.scheme, parsed.netloc) == (portal.scheme, portal.netloc) and not parsed.username:
                # Check before assigning: refusals must not echo a secret URL.
                self.guard.check_request([('url', candidate)])
                if sanitize_file_links(candidate) == candidate:
                    self.url = candidate
        if not self.url:
            self.warnings.append('DOCUMENT_URL unavailable or unsafe; direct document link unavailable')
        self.preview['approval'] = {'id': self.task_id, 'name': field(row, 'NAME'), 'owner_id': owner}
        self.method = 'bizproc.task.complete'
        self.params = {'TASK_ID': self.task_id, 'STATUS': 1 if args['decision'] == 'approve' else 2,
                       'COMMENT': args.get('comment', '')}
        self.preview['fields'] = self.params

    def write(self, writer: Client, method: str, params: dict) -> Any:
        if method not in WRITE_METHODS:
            raise ValueError('Unsupported write method')
        self.guard.check_request(_flatten(params))
        self.scope = self.scope_for(method)
        self.step = method
        self.sent = None  # The request may reach the portal from this point.
        result = writer.call(method, params)
        self.sent = True
        self.completed.append({'method': method})
        return result

    def upload(self, writer: Client) -> None:
        if not self.snapshots:
            return
        if not self.reader.user_id:
            raise ValueError('B24_USER_ID required for personal Drive uploads')
        rows = self.read('disk.storage.getlist', {'filter': {'ENTITY_TYPE': 'user', 'ENTITY_ID': self.reader.user_id}})
        root = next((number(r.get('ROOT_OBJECT_ID')) for r in rows or [] if number(r.get('ROOT_OBJECT_ID'))), None)
        if not root:
            raise ValueError('Personal Drive storage unavailable (disk scope required)')
        for path, data in self.snapshots.items():
            result = self.write(writer, 'disk.folder.uploadfile', {
                'id': root, 'data': {'NAME': path.name},
                'fileContent': [path.name, base64.b64encode(data).decode('ascii')], 'generateUniqueName': True,
            })
            fid = number(result.get('ID')) if isinstance(result, dict) else None
            if fid is None:
                raise B24Error('disk.folder.uploadfile', 'UNKNOWN_OUTCOME', 'Upload ID unavailable')
            self.file_ids.append(fid)
            self.completed[-1]['id'] = fid

    def send(self, op: str) -> None:
        writer = self.writer_factory()
        self.upload(writer)
        if self.snapshots and op in ('message_send', 'chat_message_send', 'channel_reply'):
            self.method = 'im.disk.file.commit'
            self.params = {'DIALOG_ID': self.dialog, 'FILE_ID': self.file_ids,
                           'MESSAGE': self.preview['text']}
        result = self.write(writer, self.method, self.params)
        if op in ('message_send', 'chat_message_send', 'channel_reply', 'task_comment', 'task_create'):
            if op == 'task_create':
                row = result.get('task') if isinstance(result, dict) else None
                self.id = number(field(row, 'ID')) if isinstance(row, dict) else None
                self.task_id = self.id
                owner = number(field(row, 'CREATED_BY')) if isinstance(row, dict) else None
                owner = owner or self.reader.user_id
                self.url = f'{self.reader.portal}/company/personal/user/{owner}/tasks/task/view/{self.id}/' if owner and self.id else None
            else:
                self.id = number(result.get('MESSAGE_ID') if self.snapshots else result.get('id')) if isinstance(result, dict) else number(result)
                if self.snapshots:
                    self.file_message = self.id
                    copies = result.get('DISK_ID') if isinstance(result, dict) else None
                    if (isinstance(copies, list) and len(copies) == len(self.file_ids)
                            and all(number(v) is not None for v in copies)):
                        self.committed_file_ids = [number(v) for v in copies]
                    else:
                        self.warnings.append('DISK_ID unavailable; sent attachment copies cannot be verified')
            if self.id is None:
                raise B24Error(self.method, 'UNKNOWN_OUTCOME', 'Write ID unavailable')
            self.completed[-1]['id'] = self.id

    def verify(self, op: str) -> dict:
        self.step = 'readback'
        if self.dialog:
            data = self.read('im.dialog.messages.get', {'DIALOG_ID': self.dialog, 'LIMIT': 100})
            rows = data.get('messages', []) if isinstance(data, dict) else []
            message = next((m for m in rows if number(m.get('id')) == self.id), None)
            text = self.preview.get('text', '')
            okay = message is not None and message.get('text') == text and str((message.get('params') or {}).get('IS_DELETED', 'N')) != 'Y'
            if self.file_ids:
                fm = next((m for m in rows if number(m.get('id')) == self.file_message), None)
                files = (fm.get('params') or {}).get('FILE_ID') if fm else None
                okay = (okay and bool(self.committed_file_ids) and isinstance(files, list)
                        and set(self.committed_file_ids) <= {number(v) for v in files})
            return {'matches': okay, 'dialog_id': self.dialog, 'message_id': self.id, 'file_message_id': self.file_message}
        if op == 'approval_decide':
            row = self.approval(self.task_id, self.approval_owner)
            actual = field(row, 'USER_STATUS') if row else None
            if actual is None:
                self.warnings.append('USER_STATUS unavailable; absence is not proof of approval')
            return {'matches': actual is not None and str(actual) == str(self.params['STATUS']), 'USER_STATUS': actual}
        row = self.task(self.task_id)
        if op == 'task_create':
            owner = number(field(row, 'CREATED_BY')) or self.reader.user_id
            self.url = f'{self.reader.portal}/company/personal/user/{owner}/tasks/task/view/{self.id}/' if owner else None
            if not self.url:
                self.warnings.append('Task owner unavailable; direct task link unavailable')
        actual = {k: field(row, k) for k in self.expected}
        matches = True
        missing = object()
        for key, expected in self.expected.items():
            value = field(row, key, missing)
            if value is missing or (value is None and not (key == 'DEADLINE' and expected == '')):
                self.warnings.append(f'{key}: unavailable during verification')
                matches = False
            elif key == 'DEADLINE':
                matches = matches and same_deadline(expected, value)
            elif key in ('AUDITORS', 'ACCOMPLICES'):
                matches = matches and set(member_ids(value)) == set(expected)
            elif key == 'STATUS' and op == 'task_complete' and str(value) == '4':
                self.warnings.append('Task is awaiting owner control; it is not closed')
                matches = False
            else:
                matches = matches and str(value) == str(expected)
        return {'matches': matches, 'fields': actual}

    def result(self, status: str, message: str = '', **extra) -> dict:
        return sanitize_file_links({'status': status, 'sent': self.sent, 'id': self.id, 'url': self.url,
                'message': message, 'warnings': list(dict.fromkeys(self.warnings)),
                'completed_steps': self.completed, **extra})

    def run(self, op: str, *, confirm: bool, **args) -> dict:
        try:
            # Check every outbound scalar before network access or returning a
            # preview; attachment bytes are bound to the exact uploaded snapshot.
            self.guard.check_request(_flatten({k: v for k, v in args.items() if k != 'attachments'}))
            self.snapshots = self.guard.check_outbound([], args.get('attachments') or [])
            self.preview['attachments'] = [{'name': p.name, 'bytes': len(b)} for p, b in self.snapshots.items()]
            if op in ('message_send', 'chat_message_send', 'channel_reply'):
                self.prepare_message(op, args)
            elif op == 'approval_decide':
                self.prepare_approval(args)
            else:
                self.prepare_task(op, args)
            # Portal-supplied names must not echo any known local credential.
            self.guard.check_request(_flatten(self.preview))
            if confirm is not True:
                return self.result('preview', 'Nothing sent. Repeat with confirm=True to send.', preview=self.preview)
            if self.noop:
                return self.result('unchanged', 'Requested state already present.', preview=self.preview)
            self.send(op)
            observation = self.verify(op)
            self.guard.check_request(_flatten(observation))
            return self.result('verified' if observation['matches'] else 'verification_failed',
                               'Readback matched.' if observation['matches'] else 'Readback did not confirm the requested state. Do not repeat without checking.', observed=observation)
        except OutboundBlocked:
            if self.step == 'readback':
                return self.result('verification_failed', 'Readback contains sensitive data and was hidden. Check the resource before repeating.')
            return self.result('blocked', 'Outbound secret or unverifiable attachment detected; request blocked.')
        except B24Error as error:
            if error.code == 'UNKNOWN_OUTCOME':
                self.sent = None
                return self.result('unknown_outcome', 'Исход неизвестен, проверь перечитыванием. Автоповтора нет.', step=self.step)
            if self.step == 'readback':
                return self.result('verification_failed', f'Readback unavailable; check scope {self.scope} and resource permissions. Do not repeat the write.', required_scope=self.scope)
            # A known portal rejection did not execute the in-flight step.
            self.sent = bool(self.completed)
            return self.result('error', f'Portal rejected the request. Required scope: {self.scope}; check resource permissions.', required_scope=self.scope)
        except (ValueError, TypeError, KeyError, AttributeError):
            if self.step == 'readback':
                return self.result('verification_failed', 'Readback fields unavailable; check the resource before repeating.')
            if self.sent is not False:
                return self.result('unknown_outcome', 'Исход неизвестен, проверь перечитыванием. Автоповтора нет.', step=self.step)
            return self.result('error', 'Invalid or unavailable fields; nothing sent.', warning='Required field unavailable or invalid for this operation')
        except (OSError, RuntimeError):
            if self.step == 'readback':
                return self.result('verification_failed', 'Readback unavailable; do not repeat the write.')
            if self.sent is not False:
                return self.result('unknown_outcome', 'Исход неизвестен, проверь перечитыванием. Автоповтора нет.', step=self.step)
            return self.result('error', 'Configuration or transport unavailable; nothing sent.')
