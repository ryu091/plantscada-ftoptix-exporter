"""Checked OPC UA services and a chunk-scoped read cache for asyncua 0.9.98."""
import asyncio
import logging
from dataclasses import replace
from asyncua import ua
from asyncua.common.node import Node

LOG = logging.getLogger('plantscada_export')
SESSION_FAILURES = {getattr(ua.StatusCodes, name) for name in (
    'BadSessionIdInvalid', 'BadSessionClosed', 'BadSecureChannelClosed',
    'BadSecureChannelIdInvalid', 'BadConnectionClosed', 'BadServerNotConnected',
    'BadCommunicationError', 'BadNodeIdUnknown')}


FORBIDDEN = {ua.NodeId(i).to_string() for i in
             (ua.ObjectIds.RootFolder, ua.ObjectIds.ObjectsFolder, ua.ObjectIds.Server,
              ua.ObjectIds.TypesFolder, ua.ObjectIds.ViewsFolder)}


def local_id(nodeid):
    if getattr(nodeid, 'ServerIndex', 0) or getattr(nodeid, 'NamespaceUri', None):
        raise ValueError(f'Remote/URI ExpandedNodeId cannot be traversed safely: {nodeid}')
    return ua.NodeId(nodeid.Identifier, nodeid.NamespaceIndex, nodeid.NodeIdType).to_string()


async def browse_many(session, nodeids, refs=ua.ObjectIds.HierarchicalReferences,
                      direction=ua.BrowseDirection.Forward):
    params = ua.BrowseParameters()
    params.View.Timestamp = ua.get_win_epoch()
    for nodeid in nodeids:
        desc = ua.BrowseDescription()
        desc.NodeId = nodeid
        desc.ReferenceTypeId = ua.NodeId(refs)
        desc.BrowseDirection = direction
        desc.IncludeSubtypes = True
        desc.ResultMask = ua.BrowseResultMask.All
        params.NodesToBrowse.append(desc)
    results = await session.browse(params)
    if len(results) != len(nodeids):
        raise RuntimeError('Browse response length mismatch')
    output = []
    points = {r.ContinuationPoint for r in results if r.ContinuationPoint}
    try:
        for result in results:
            result.StatusCode.check()  # Node.get_references in 0.9.98 omits this check.
            references = list(result.References)
            point = result.ContinuationPoint
            while point:
                next_params = ua.BrowseNextParameters()
                next_params.ContinuationPoints = [point]
                next_results = await session.browse_next(next_params)
                if len(next_results) != 1:
                    raise RuntimeError('BrowseNext response length mismatch')
                points.discard(point)
                result = next_results[0]
                point = result.ContinuationPoint
                if point:
                    points.add(point)
                result.StatusCode.check()
                references.extend(result.References)
            output.append(references)
        return output
    finally:
        if points:
            release = ua.BrowseNextParameters()
            release.ContinuationPoints = list(points)
            release.ReleaseContinuationPoints = True
            try:
                await asyncio.wait_for(session.browse_next(release), timeout=2)
            except (Exception, asyncio.CancelledError):
                # Best-effort release only; the original failure/cancellation propagates.
                pass


class ReadBatchPolicy:
    """A session-local ceiling shared by all chunks; reductions survive a chunk."""
    def __init__(self, limit=16):
        if limit < 1:
            raise ValueError('Read batch limit must be positive')
        self.limit = limit


async def read_many(session, pairs, batch_size=16, *, policy=None, label='attributes', progress=None, save_batch=None):
    policy = policy if policy is not None else ReadBatchPolicy(batch_size)
    output = []
    offset = 0
    if pairs and label is not None:
        LOG.info('Reading %s: %d attributes, batch limit=%d', label, len(pairs), min(batch_size, policy.limit))
    while offset < len(pairs):
        group = pairs[offset:offset + min(batch_size, policy.limit)]
        params = ua.ReadParameters()
        for nodeid, attribute in group:
            item = ua.ReadValueId()
            item.NodeId = nodeid
            item.AttributeId = attribute
            params.NodesToRead.append(item)
        detail = (f'{label}, attributes {offset + 1}-{offset + len(group)}/{len(pairs)}, '
                  f'first NodeId={group[0][0].to_string()}, AttributeId={int(group[0][1])}')
        try:
            values = await session.read(params)
        except (TimeoutError, ua.uaerrors.BadTimeout) as exc:
            if len(group) == 1:
                raise TimeoutError(f'Read timed out ({detail}); single-attribute read failed; chunk remains incomplete') from exc
            LOG.warning('Read timed out (%s); checking server before reducing batch size', detail)
            # Never assume a timeout is only an operation-limit issue. A runtime
            # outage must exit, not trigger a tree of repeated splitting retries.
            probe = ua.ReadParameters()
            item = ua.ReadValueId()
            item.NodeId = ua.NodeId(ua.ObjectIds.Server_ServerStatus_State)
            item.AttributeId = ua.AttributeIds.Value
            probe.NodesToRead = [item]
            try:
                health = await session.read(probe)
                if len(health) != 1:
                    raise RuntimeError('Health Read response length mismatch')
                health[0].StatusCode.check()
            except Exception as health_error:
                raise RuntimeError(f'Read timed out ({detail}); server health check failed: '
                                   f'{type(health_error).__name__}: {health_error}; chunk remains incomplete') from health_error
            policy.limit = min(policy.limit, max(1, min(8, len(group) // 2)))
            LOG.warning('Server responded; retrying uncompleted Read with batch limit=%d', policy.limit)
            continue
        except (ua.uaerrors.BadTooManyOperations, ua.uaerrors.BadResponseTooLarge,
                ua.uaerrors.BadEncodingLimitsExceeded):
            if len(group) == 1:
                raise
            policy.limit = min(policy.limit, max(1, len(group) // 2))
            LOG.warning('Server Read limit exceeded (%s); reducing batch limit to %d', detail, policy.limit)
            continue
        if len(values) != len(group):
            raise RuntimeError(f'Read response length mismatch ({detail})')
        if save_batch is not None:
            save_batch(group, values)
        output.extend(values)
        previous = offset
        offset += len(group)
        if progress is not None:
            progress(offset, len(pairs))
        if label is not None and (offset == len(pairs) or offset // 100 != previous // 100):
            LOG.info('Read %s progress: %d/%d attributes', label, offset, len(pairs))
    return output


class CachedNode(Node):
    def __init__(self, owner, nodeid):
        super().__init__(owner.client.uaclient, nodeid)
        self.owner = owner

    async def read_attribute(self, attr, indexrange=None, raise_on_bad_status=True):
        key = (self.nodeid.to_string(), attr)
        if indexrange is not None or key not in self.owner.attributes:
            value = await super().read_attribute(attr, indexrange, raise_on_bad_status)
        else:
            value = self.owner.attributes[key]
        value = self.owner.datatype_value(self.nodeid, attr, value)
        if raise_on_bad_status or value.StatusCode.value in SESSION_FAILURES:
            value.StatusCode.check()
        return value

    async def get_references(self, refs=ua.ObjectIds.References, direction=ua.BrowseDirection.Both,
                             nodeclassmask=ua.NodeClass.Unspecified, includesubtypes=True,
                             result_mask=ua.BrowseResultMask.All):
        refid = refs.Identifier if isinstance(refs, ua.NodeId) else refs
        key = (self.nodeid.to_string(), refid, direction)
        if nodeclassmask == ua.NodeClass.Unspecified and includesubtypes and result_mask == ua.BrowseResultMask.All:
            if key not in self.owner.references:
                self.owner.references[key] = (await browse_many(
                    self.server, [self.nodeid], refid, direction))[0]
            return self.owner.references[key]
        raise ValueError('Unsupported cached reference filter')


class ChunkClient:
    """Retains the existing Node/XML methods; only their service reads are cached."""
    def __init__(self, client, parent_ids=None, read_policy=None, node_classes=None,
                 metadata_cache=None, workers=1, hierarchical_types=None, allow_bad_datatype=False, plant_namespace=None, capture_raw=False):
        self.client = client
        self.capture_raw = capture_raw
        self.allow_bad_datatype = allow_bad_datatype
        self.plant_namespace = plant_namespace
        self.datatype_exceptions = {}
        self.parent_ids = parent_ids or {}
        self.read_policy = read_policy
        self.node_classes = node_classes or {}
        self.metadata_cache = metadata_cache
        self.workers = max(1, workers)
        self.hierarchical_types = {ua.NodeId(i).to_string() for i in (33, 34, 35, 36, 45, 46, 47, 48, 49)}
        self.hierarchical_types.update(hierarchical_types or ())
        self.attributes = {}
        self.references = {}

    def datatype_value(self, nodeid, attr, value):
        # Explicit compatibility exception, never a general bad-status bypass.
        payload = value.Value
        datatype = payload.Value if payload is not None else None
        if (self.allow_bad_datatype and nodeid.NamespaceIndex == self.plant_namespace
                and attr == ua.AttributeIds.DataType
                and (value.StatusCode.value in (ua.StatusCodes.BadDeviceFailure, ua.StatusCodes.Bad,
                                               ua.StatusCodes.BadConfigurationError)
                     or value.StatusCode.value & 0xC0000000 == 0x40000000)
                and payload is not None and payload.VariantType == ua.VariantType.NodeId
                and not payload.is_array and isinstance(datatype, ua.NodeId)
                and datatype.NamespaceIndex == 0 and isinstance(datatype.Identifier, int)
                and 1 <= datatype.Identifier <= 21):
            self.datatype_exceptions[nodeid.to_string()] = {
                'status': value.StatusCode.name, 'datatype': datatype.to_string(),
                'source': 'server payload with bad status; not validated'}
            # Original status remains in the durable cache; only the writer's view changes.
            return replace(value, StatusCode_=ua.StatusCode())
        return value

    def get_node(self, nodeid):
        return CachedNode(self, nodeid)

    def _load(self, key, kind):
        return self.metadata_cache.get(key, kind) if self.metadata_cache else None

    def _save(self, kind, records):
        if self.metadata_cache and records:
            self.metadata_cache.put_many(kind, records)

    def _check_attribute(self, attr, value):
        if self.capture_raw:
            if value.StatusCode.value in SESSION_FAILURES:
                value.StatusCode.check()
            return
        optional = (ua.AttributeIds.Description, ua.AttributeIds.ArrayDimensions,
                    ua.AttributeIds.InverseName, ua.AttributeIds.DataTypeDefinition)
        if attr not in optional or value.StatusCode.value != ua.StatusCodes.BadAttributeIdInvalid:
            value.StatusCode.check()

    async def prepare(self, ids, read_batch_size=16, browse_batch_size=1, progress=None, *, attributes_only=False):
        if self.read_policy is None:
            self.read_policy = ReadBatchPolicy(read_batch_size)
        nodes = [self.get_node(key) for key in ids]
        common = ['BrowseName', 'DisplayName', 'Description']
        attributes = {
            ua.NodeClass.Object: ['EventNotifier'],
            ua.NodeClass.Variable: ['DataType', 'ValueRank', 'ArrayDimensions', 'AccessLevel',
                                    'UserAccessLevel', 'MinimumSamplingInterval', 'Historizing'],
            ua.NodeClass.Method: ['Executable', 'UserExecutable'],
            ua.NodeClass.ObjectType: ['IsAbstract'],
            ua.NodeClass.VariableType: ['DataType', 'ValueRank', 'ArrayDimensions', 'IsAbstract'],
            ua.NodeClass.ReferenceType: ['InverseName'],
            ua.NodeClass.DataType: ['DataTypeDefinition'],
        }
        missing_classes = []
        for node in nodes:
            key = node.nodeid.to_string()
            saved = self._load(key, 'attributes') or {}
            self.attributes.update(((key, attr), value) for attr, value in saved.items())
            if (key, ua.AttributeIds.NodeClass) not in self.attributes:
                kind = self.node_classes.get(key)
                if kind in attributes:
                    self.attributes[key, ua.AttributeIds.NodeClass] = ua.DataValue(
                        ua.Variant(int(kind), ua.VariantType.Int32))
                else:
                    missing_classes.append(node)
        if missing_classes:
            values = await read_many(self.client.uaclient,
                [(node.nodeid, ua.AttributeIds.NodeClass) for node in missing_classes], read_batch_size,
                policy=self.read_policy, label='NodeClass')
            for node, value in zip(missing_classes, values):
                value.StatusCode.check()
                self.attributes[node.nodeid.to_string(), ua.AttributeIds.NodeClass] = value
        LOG.info('Chunk NodeClass: %d reused from browse/cache, %d read',
                 len(nodes) - len(missing_classes), len(missing_classes))

        kinds = {}
        pending = []
        for node in nodes:
            key = node.nodeid.to_string()
            value = self.attributes[key, ua.AttributeIds.NodeClass]
            value.StatusCode.check()
            for attr in [getattr(ua.AttributeIds, name) for name in common + attributes.get(ua.NodeClass(value.Value.Value), [])]:
                if (key, attr) in self.attributes:
                    self._check_attribute(attr, self.datatype_value(node.nodeid, attr, self.attributes[key, attr]))
            kind = ua.NodeClass(value.Value.Value)
            if kind not in attributes:
                raise ValueError(f'Unsupported node class {kind}: {node.nodeid}')
            kinds[key] = kind
            attrs = [getattr(ua.AttributeIds, name) for name in common + attributes[kind]]
            missing = [attr for attr in attrs if (key, attr) not in self.attributes]
            if missing:
                pending.append((node, missing))
        LOG.info('Chunk XML metadata: %d nodes cached, %d to read, workers=%d',
                 len(nodes) - len(pending), len(pending), self.workers)

        async def read_node(node, attrs):
            values = await read_many(self.client.uaclient, [(node.nodeid, attr) for attr in attrs],
                                    read_batch_size, policy=self.read_policy, label=None)
            for attr, value in zip(attrs, values):
                try:
                    self._check_attribute(attr, self.datatype_value(node.nodeid, attr, value))
                except ua.uaerrors.UaStatusCodeError as exc:
                    raise RuntimeError(f'XML metadata Read failed: NodeId={node.nodeid.to_string()}, '
                                       f'Attribute={attr.name}, status={value.StatusCode.name}; '
                                       'node and chunk remain incomplete') from exc
            return dict(zip(attrs, values))

        if progress is not None and pending:
            progress('Reading XML metadata', 0, len(pending))
        for offset in range(0, len(pending), self.workers):
            group = pending[offset:offset + self.workers]
            results = await asyncio.gather(*(read_node(node, attrs) for node, attrs in group),
                                           return_exceptions=True)
            records, errors = [], []
            for (node, attrs), result in zip(group, results):
                if isinstance(result, BaseException):
                    errors.append(result)
                    continue
                key = node.nodeid.to_string()
                self.attributes.update(((key, attr), value) for attr, value in result.items())
                saved = {attr: value for (node_key, attr), value in self.attributes.items() if node_key == key}
                records.append((key, saved))
            self._save('attributes', records)
            if errors:
                raise errors[0]
            LOG.info('Chunk metadata saved: %d/%d nodes', min(offset + self.workers, len(pending)), len(pending))
            if progress is not None:
                progress('Reading XML metadata', min(offset + self.workers, len(pending)), len(pending))

        if attributes_only:
            return nodes

        pending_refs = []
        for node in nodes:
            key = node.nodeid.to_string()
            if (key, ua.ObjectIds.References, ua.BrowseDirection.Both) in self.references:
                continue
            saved = self._load(key, 'references')
            if saved is None:
                pending_refs.append(node)
            else:
                self.references[key, ua.ObjectIds.References, ua.BrowseDirection.Both] = saved
        if progress is not None and pending_refs:
            progress('Reading XML references', 0, len(pending_refs))
        for offset in range(0, len(pending_refs), self.workers * browse_batch_size):
            block = pending_refs[offset:offset + self.workers * browse_batch_size]
            groups = [block[i:i + browse_batch_size] for i in range(0, len(block), browse_batch_size)]
            results = await asyncio.gather(*(browse_many(self.client.uaclient, [n.nodeid for n in group],
                ua.ObjectIds.References, ua.BrowseDirection.Both) for group in groups), return_exceptions=True)
            records, errors = [], []
            for group, result in zip(groups, results):
                if isinstance(result, BaseException):
                    errors.append(result)
                    continue
                for node, refs in zip(group, result):
                    key = node.nodeid.to_string()
                    self.references[key, ua.ObjectIds.References, ua.BrowseDirection.Both] = refs
                    records.append((key, refs))
            self._save('references', records)
            if errors:
                raise errors[0]
            LOG.info('Chunk references saved: %d/%d nodes', offset + len(block), len(pending_refs))
            if progress is not None:
                progress('Reading XML references', offset + len(block), len(pending_refs))

        # A complete Both result already contains inverse references. Filtering
        # known hierarchical types preserves server ordering and avoids another
        # service request. Unknown inverse types retain the original server query.
        pending_parents = []
        parent_records = []
        for node in nodes:
            key = node.nodeid.to_string()
            if (key, ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse) in self.references:
                continue
            saved = self._load(key, 'parents')
            if saved is None:
                refs = self.references[key, ua.ObjectIds.References, ua.BrowseDirection.Both]
                inverse = [ref for ref in refs if not ref.IsForward]
                if all(ref.ReferenceTypeId.to_string() in self.hierarchical_types for ref in inverse):
                    saved = inverse
                    # Some AVEVA Objects reject inverse Browse; preserve the
                    # existing checked query / observed-forward-parent fallback.
                    if not inverse and kinds[key] == ua.NodeClass.Object and key in self.parent_ids:
                        saved = None
                if saved is not None:
                    parent_records.append((key, saved))
            if saved is None:
                pending_parents.append(node)
            else:
                self.references[key, ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse] = saved
        self._save('parents', parent_records)

        async def read_parent(node):
            try:
                return (await browse_many(self.client.uaclient, [node.nodeid],
                    ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse))[0]
            except (ua.uaerrors.BadInvalidArgument, ua.uaerrors.BadNotSupported) as exc:
                key = node.nodeid.to_string()
                if key not in self.parent_ids:
                    raise ValueError(f'Inverse parent Browse failed for {key} ({type(exc).__name__}). '
                                     'No parent was recorded during discovery.') from exc
                LOG.info('Using discovered parent for %s after inverse Browse returned %s',
                         key, type(exc).__name__)
                reference = ua.ReferenceDescription()
                reference.NodeId = ua.NodeId.from_string(self.parent_ids[key])
                return [reference]

        if progress is not None and pending_parents:
            progress('Checking XML parents', 0, len(pending_parents))
        for offset in range(0, len(pending_parents), self.workers):
            group = pending_parents[offset:offset + self.workers]
            results = await asyncio.gather(*(read_parent(node) for node in group), return_exceptions=True)
            records, errors = [], []
            for node, result in zip(group, results):
                if isinstance(result, BaseException):
                    errors.append(result)
                    continue
                key = node.nodeid.to_string()
                self.references[key, ua.ObjectIds.HierarchicalReferences, ua.BrowseDirection.Inverse] = result
                records.append((key, result))
            self._save('parents', records)
            if errors:
                raise errors[0]
            if progress is not None:
                progress('Checking XML parents', min(offset + self.workers, len(pending_parents)), len(pending_parents))
        LOG.info('Chunk ready: %d nodes; %d explicit parent queries', len(nodes), len(pending_parents))
        return nodes
