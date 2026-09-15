"""Replay allocating BrowseProvider parents in their saved processing order."""
from collections import deque
import asyncio
import copy
from dataclasses import fields, is_dataclass
from asyncua import ua
import logging

LOG = logging.getLogger('plantscada_export')


class SessionBrowseRestore:
    def __init__(self, state, browse, node_key, signature, workers=1):
        self.state = state
        self.browse = browse
        self.node_key = node_key
        self.signature = signature
        self.workers = workers
        self.root = state['identity']['root']
        self.known = set(state['discovered'])
        self.aliases = SessionNodeIds(state)
        self.available = {self.root}
        self.browsed = set()
        self.node_classes = {}
        self.hierarchical_types = set()
        empty = signature([])
        # Plant SCADA assigns numeric string-NodeId prefixes as parents are
        # browsed. Jumping directly to a path changes later IDs. Preserve the
        # successful original order, excluding leaf browses that allocate nothing.
        self.queue = deque(key for key in state['processed'] if state['branches'][key] != empty)

    async def restore_parent(self, parent):
        if parent in self.browsed:
            return
        if parent not in self.available:
            raise ValueError(f'Cannot replay saved parent order at {parent}; session node identities differ')
        refs = (await self.browse([self.aliases.live_key(parent)]))[0]
        for ref in refs:
            self.aliases.observe(ref.NodeId)
        refs = self.aliases.convert(refs, to_live=False)
        if self.signature(refs) != self.state['branches'][parent]:
            raise ValueError(
                f'Address space changed or session browse replay differs under {parent}; '
                'project or runtime-assigned NodeIds changed. '
                'Checkpoint retained; refusing to combine incompatible nodes/chunks.')
        for ref in refs:
            self.node_classes[self.node_key(ref.NodeId)] = int(ref.NodeClass)
            self.hierarchical_types.add(ref.ReferenceTypeId.to_string())
            self.aliases.parent_ids.setdefault(self.node_key(ref.NodeId), parent)
        self.available.update(self.node_key(ref.NodeId) for ref in refs
                              if self.node_key(ref.NodeId) in self.known)
        self.browsed.add(parent)
        if len(self.browsed) % 50 == 0:
            LOG.info('Session parents replayed: %d; %d saved nodes available',
                     len(self.browsed), len(self.available))

    async def ensure(self, ids):
        wanted = set(ids)
        before = len(self.browsed)
        while not wanted <= self.available and self.queue:
            await self.restore_parent(self.queue.popleft())
        missing = wanted - self.available
        if missing:
            raise ValueError(f'Cannot restore saved BrowseProvider node in this session: {min(missing)}')
        if len(self.browsed) != before:
            LOG.info('Session ready: replayed %d allocating parents; completed browse/chunks retained',
                     len(self.browsed) - before)

    async def replay_all(self):
        LOG.info('Restoring session: replaying %d allocating parents in saved order; leaf browses and chunks retained',
                 len(self.queue))
        while self.queue:
            group = []
            while self.queue and len(group) < self.workers and self.queue[0] in self.available:
                group.append(self.queue.popleft())
            if not group:
                raise ValueError(f'Cannot replay saved parent order at {self.queue[0]}')
            # Dispatch in saved order, within the configured concurrency. Every
            # result must match; never accept a different runtime ID allocation.
            results = await asyncio.gather(*(self.restore_parent(parent) for parent in group),
                                           return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result
        LOG.info('Session restoration complete: %d parents, %d saved nodes available',
                 len(self.browsed), len(self.available))


class SessionNodeIds:
    """Translate only unique Plant SCADA string IDs with numeric browse handles.

    The caller must verify the complete translated branch fingerprint before
    making the observed mappings available to export.
    """
    def __init__(self, state):
        self.plant_ns = state['identity'].get('plant_index')
        self.logical = {}
        self.saved_to_live = {}
        self.live_to_saved = {}
        self.live_names = {}
        self.parent_ids = {state['identity']['root']: ua.NodeId(ua.ObjectIds.ObjectsFolder).to_string()}
        for key in state['discovered']:
            nodeid = ua.NodeId.from_string(key)
            stable = self.stable_key(nodeid)
            if stable in self.logical and self.logical[stable] != key:
                raise ValueError(f'Ambiguous saved Plant SCADA identity: {stable}')
            self.logical[stable] = key

    def stable_key(self, nodeid):
        value = nodeid.Identifier
        if nodeid.NamespaceIndex == self.plant_ns and isinstance(value, str):
            prefix, separator, suffix = value.partition(':')
            if separator and prefix.isdigit():
                return nodeid.NamespaceIndex, 'browse-handle', suffix
        return nodeid.NamespaceIndex, str(nodeid.NodeIdType), value

    def observe(self, nodeid):
        if getattr(nodeid, 'ServerIndex', 0) or getattr(nodeid, 'NamespaceUri', None):
            raise ValueError(f'Remote/URI NodeId cannot be restored safely: {nodeid}')
        saved = self.logical.get(self.stable_key(nodeid))
        if saved is None:
            return
        live = nodeid.to_string()
        if saved in self.saved_to_live and self.saved_to_live[saved] != live:
            raise ValueError(f'Ambiguous live Plant SCADA identity for {saved}')
        if live in self.live_to_saved and self.live_to_saved[live] != saved:
            raise ValueError(f'Conflicting live Plant SCADA identity: {live}')
        self.saved_to_live[saved] = live
        self.live_to_saved[live] = saved
        original = ua.NodeId.from_string(saved)
        if isinstance(nodeid.Identifier, str):
            self.live_names[(nodeid.NamespaceIndex, nodeid.Identifier)] = original.Identifier

    def live_key(self, key):
        return self.saved_to_live.get(key, key)

    def convert(self, value, to_live):
        if isinstance(value, ua.NodeId):
            mapping = self.saved_to_live if to_live else self.live_to_saved
            key = mapping.get(value.to_string())
            return ua.NodeId.from_string(key) if key else copy.deepcopy(value)
        if isinstance(value, ua.QualifiedName):
            result = copy.deepcopy(value)
            if not to_live:
                result = ua.QualifiedName(self.live_names.get((value.NamespaceIndex, value.Name), value.Name), value.NamespaceIndex)
            return result
        if isinstance(value, list):
            return [self.convert(item, to_live) for item in value]
        if isinstance(value, tuple):
            return tuple(self.convert(item, to_live) for item in value)
        if is_dataclass(value):
            result = copy.deepcopy(value)
            for field in fields(value):
                object.__setattr__(result, field.name, self.convert(getattr(value, field.name), to_live))
            return result
        return copy.deepcopy(value)


class RestoredSession:
    def __init__(self, session, aliases):
        self.session = session
        self.aliases = aliases

    def __getattr__(self, name):
        return getattr(self.session, name)

    def __setattr__(self, name, value):
        if name in ('session', 'aliases'):
            object.__setattr__(self, name, value)
        else:
            setattr(self.session, name, value)

    async def read(self, params):
        result = await self.session.read(self.aliases.convert(params, to_live=True))
        return self.aliases.convert(result, to_live=False)

    async def browse(self, params):
        result = await self.session.browse(self.aliases.convert(params, to_live=True))
        return self.aliases.convert(result, to_live=False)

    async def browse_next(self, params):
        result = await self.session.browse_next(params)
        return self.aliases.convert(result, to_live=False)

