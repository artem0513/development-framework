import copy
import re
import uuid

from .operations import OperationLedger
from .state import read_record, text, transaction, write_record


class Coordinator:
    def __init__(self, store):
        self.store = store

    def _root(self, task_id):
        return OperationLedger(self.store).root_task_id(task_id)

    def _destination(self, value):
        fields={'backend','thread_id','host_id'}
        if not isinstance(value, dict) or set(value) not in (fields,fields|{'transport'}):
            raise ValueError('Coordinator requires exact backend, thread_id and host_id')
        if 'transport' in value and (value['transport']!='local' or value['host_id']!='ase-local-inbox'
                or not isinstance(value['thread_id'],str) or not re.fullmatch('ase-owner-[0-9a-f]{32}',value['thread_id'])):
            raise ValueError('Invalid local inbox owner identity')
        if value['backend'] not in {'codex', 'claude', 'copilot'}:
            raise ValueError('Unknown coordinator backend')
        for key in ('thread_id', 'host_id'):
            text(value[key], 'coordinator ' + key, limit=300)
        return copy.deepcopy(value)

    def bind(self, task_id, destination, *, user_message_ref, expected_revision):
        root = self._root(task_id)
        destination = self._destination(destination)
        text(user_message_ref, 'original coordinator authorization', limit=2000)
        with transaction(self.store.db):
            old = read_record(self.store.db, 'coordinator', root)
            if old['payload'] and old['payload']['destination'] != destination:
                raise ValueError('The original coordinator destination is immutable')
            if old['payload']:
                if expected_revision != old['revision']:
                    raise ValueError('Stale coordinator revision')
                return old
            return write_record(self.store.db, 'coordinator', root,
                {'root_task_id': root, 'project_id': self.store.project_id,
                 'destination': destination, 'user_message_ref': user_message_ref},
                expected_revision=expected_revision)

    def bind_local(self,task_id,*,backend,user_message_ref,expected_revision):
        """Mint a local lead identity when a host exposes no native chat ID."""
        root=self._root(task_id)
        if backend not in {'codex','claude','copilot'}:
            raise ValueError('Unknown coordinator backend')
        with transaction(self.store.db):
            old=read_record(self.store.db,'coordinator',root)
            if old['payload']:
                destination=old['payload']['destination']
                if destination.get('transport')!='local' or destination['backend']!=backend:
                    raise ValueError('Keep the original bound coordinator; do not replace its identity')
            else:
                destination={'backend':backend,'thread_id':'ase-owner-'+uuid.uuid4().hex,
                    'host_id':'ase-local-inbox','transport':'local'}
            return self.bind(task_id,destination,user_message_ref=user_message_ref,expected_revision=expected_revision)

    def _owner(self, root, thread_id=None):
        owner = read_record(self.store.db, 'coordinator', root)['payload']
        if not owner:
            raise ValueError('Original coordinator destination is not bound; run `ase events bind-local` (or `ase events bind`) first')
        if thread_id is not None and thread_id != owner['destination']['thread_id']:
            raise ValueError('Only the original coordinator thread may do this; pass --thread-id from '
                'payload.destination.thread_id of `ase events bind-local` (also in next_action of `ase lead-review status`)')
        return owner
