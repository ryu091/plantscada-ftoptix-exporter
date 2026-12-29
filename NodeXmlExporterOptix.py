#!/bin/bash/python3
import asyncio
import argparse
import logging
import sys
import progressbar

from asyncua import Client
from XmlExporterOptix import XmlExporter


class NodeXMLExporter:
    def __init__(self):
        self.nodes = []
        self.namespaces = {}
        self.visited = []
        self.client = None
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(logging.INFO)

    async def start_node_browse(self, rootnode):
        bar = progressbar.ProgressBar(max_value=progressbar.UnknownLength)
        await self.iterater_over_child_nodes(rootnode, bar)

    async def iterater_over_child_nodes(self, node, browse_progressbar):
        self.nodes.append(node)
        self.logger.debug("Add %s" % node)
        browse_progressbar.update(len(self.nodes))
        for child in await node.get_children(refs=33):
            if child not in self.nodes:
                await self.iterater_over_child_nodes(child, browse_progressbar)

    async def export_xml(self, namespaces=None, output_file="export.xml", export_values=False):
        if namespaces:
            self.logger.info("Export only NS %s" % namespaces)
            nodes = [node for node in self.nodes if node.nodeid.NamespaceIndex in namespaces]
        else:
            nodes = self.nodes

        self.logger.info("Export nodes to %s" % output_file)
        self.logger.info("Export node values: %s" % export_values)
        bar = progressbar.ProgressBar(max_value=len(nodes))
        exp = XmlExporter(self.client, export_values, bar.update)
        await exp.build_etree(nodes)
        await exp.write_xml(output_file)

        # Replace KEPServerEX with KEPServerEnterprise after export
        with open(output_file, "r", encoding="utf-8") as f:
            xml_content = f.read()
        xml_content = xml_content.replace("<Uri>KEPServerEX</Uri>", "<Uri>KEPServerEnterprise</Uri>")
        with open(output_file, "w", encoding="utf-8") as f:
            f.write(xml_content)

        self.logger.info("Export finished")

    async def import_nodes(self, server_url="opc.tcp://localhost:16664", username="", password=""):
        from asyncua.crypto import security_policies

        self.client = Client(server_url)
        if username:
            self.client.set_user(username)
        if password:
            self.client.set_password(password)

        try:
            await self.client.connect()
        except Exception as e:
            self.logger.error("No connection established", e)
            self.logger.error("Exiting ...")
            sys.exit()

        self.logger.info("Client connected to %s" % server_url)

        for ns in await self.client.get_namespace_array():
            self.namespaces[await self.client.get_namespace_index(ns)] = ns

        root = self.client.get_root_node()
        self.logger.info("Starting to collect nodes. This may take some time ...")
        await self.start_node_browse(root)
        self.logger.info("All nodes collected")

    async def statistics(self):
        self.logger.info("Calculating statistics")
        typecounts_per_namespace = {}
        bar = progressbar.ProgressBar()
        for node in bar(self.nodes):
            try:
                node_class = str(await node.read_node_class())
                ns = node.nodeid.NamespaceIndex
                if ns not in typecounts_per_namespace:
                    typecounts_per_namespace[ns] = {}
                if node_class not in typecounts_per_namespace[ns]:
                    typecounts_per_namespace[ns][node_class] = 1
                else:
                    typecounts_per_namespace[ns][node_class] += 1
            except Exception as e:
                self.logger.error("some error with %s: %s" % (node, e))

        for ns in typecounts_per_namespace:
            self.logger.info("NS%d (%s)" % (ns, self.namespaces[ns]))
            for type_info in typecounts_per_namespace[ns]:
                self.logger.info("\t%s:\t%d" % (type_info, typecounts_per_namespace[ns][type_info]))
        self.logger.info("\tTOTAL in namespace: %d" % len(self.nodes))


async def export_kepserver_selection(client, selections, path, namespace, progress):
    """Use the original command's sequential, best-effort XML export."""
    from io import BytesIO
    from asyncua import ua
    from OptixLayout import HIERARCHICAL
    from ResumeState import atomic_write
    from UaExportServices import FORBIDDEN, local_id

    objects = ua.NodeId(ua.ObjectIds.ObjectsFolder).to_string()
    containers = (ua.NodeClass.Object, ua.NodeClass.View)
    pending = [(client.get_node(ref.NodeId), ref.NodeClass in containers) for ref in reversed(selections)]
    seen = set()
    nodes = []
    while pending:
        node, descend = pending.pop()
        key = local_id(node.nodeid)
        if key in seen or key in FORBIDDEN - {objects}:
            continue
        seen.add(key)
        if node.nodeid.NamespaceIndex == namespace:
            nodes.append(node)
        if len(seen) == 1 or len(seen) % 25 == 0:
            progress(f'KEPServer · Discovered {len(seen):,} nodes ({len(nodes):,} in namespace {namespace})…')
        if descend:
            children = await node.get_children(refs=ua.ObjectIds.HierarchicalReferences)
            pending.extend((child, True) for child in reversed(children))
    if not nodes:
        raise ValueError(f'No selected nodes belong to server namespace {namespace}.')
    progress('KEPServer · Inspecting XML namespaces…')
    writer = XmlExporter(client, progress_callback=lambda index: progress(
        'KEPServer · Writing node metadata', index + 1, len(nodes)))
    await writer.build_etree(nodes)
    root = writer.etree.getroot()
    exported = {node.get('NodeId') for node in root if node.get('NodeId')}
    if not exported:
        raise ValueError('KEPServer XML export could not write any nodes. Check PowerShell for the read errors.')
    # A selected branch can have a parent outside the file. Leave those roots importable.
    aliases = {name: nodeid.to_string() for nodeid, name in writer.aliases.items()}
    for node in root:
        parent = node.get('ParentNodeId')
        if parent and parent not in exported and parent != objects:
            node.attrib.pop('ParentNodeId')
        refs = node.find('References')
        if refs is not None:
            for ref in list(refs):
                kind = ref.get('ReferenceType')
                if (aliases.get(kind, kind) in HIERARCHICAL and ref.get('IsForward') == 'false'
                        and ref.text not in exported and ref.text != objects):
                    refs.remove(ref)
    progress('KEPServer · Saving XML…')
    output = BytesIO()
    await writer.write_xml(output)
    progress('KEPServer · Saving XML…')
    atomic_write(path, output.getvalue().replace(b'<Uri>KEPServerEX</Uri>', b'<Uri>KEPServerEnterprise</Uri>'))
    return len(exported), len(writer.failed_nodes)

async def main():
    parser = argparse.ArgumentParser(description="Export Node XML from OPC UA server")
    parser.add_argument('serverUrl', help='Complete URL of the OPC UA server', default="opc.tcp://localhost:16664")
    parser.add_argument('-n', '--namespace', metavar='<namespace>', dest="namespaces", action="append", type=int,
                        help='Export only the given namespace indexes.')
    parser.add_argument('outputFile', default="nodes_output.xml", help='Save exported nodes in specified XML file')
    parser.add_argument('-u', '--username', default="", metavar='<username>', dest="username", help="Username")
    parser.add_argument('-p', '--password', default="", metavar='<password>', dest="password", help="Password")
    parser.add_argument('-v', '--values', default=False, metavar='<values>', dest="export_values", help="Export values")
    args = parser.parse_args()

    exporter = NodeXMLExporter()
    await exporter.import_nodes(server_url=args.serverUrl, username=args.username, password=args.password)
    await exporter.statistics()
    await exporter.export_xml(args.namespaces, args.outputFile, args.export_values)
    await exporter.client.disconnect()


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "gui":
        from TagBrowser import main as gui_main
        sys.exit(gui_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "yaml":
        from FieldYamlExporter import main as yaml_main
        sys.exit(yaml_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "format":
        from OptixLayout import main as format_main
        sys.exit(format_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in ("capture", "xml"):
        from RawSnapshot import main as snapshot_main
        sys.exit(snapshot_main())
    logging.basicConfig(level=logging.WARN, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    asyncio.run(main())
