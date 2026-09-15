#!/usr/bin/env python3
import argparse
import asyncio
import datetime as dt
import logging
import socket
import sys
from pathlib import Path

import progressbar
from asyncua import Client, ua
from asyncua.crypto.security_policies import SecurityPolicyBasic256Sha256
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from XmlExporterOptix import XmlExporter


class NodeXMLExporter:
    def __init__(self):
        self.nodes = []
        self.namespaces = {}
        self.visited = []
        self.client = None
        self._seen_nodeids = set()
        self._browse_failures = []
        self.logger = logging.getLogger(__name__)
        self.logger.setLevel(logging.INFO)

    async def _find_browse_provider(self):
        objects = self.client.get_objects_node()
        children = await objects.get_children(refs=ua.ObjectIds.HierarchicalReferences)
        available = []

        for child in children:
            try:
                browse_name = await child.read_browse_name()
                available.append(f"{child.nodeid.to_string()} = {browse_name.NamespaceIndex}:{browse_name.Name}")
                if browse_name.Name == "BrowseProvider":
                    self.logger.info("Plant SCADA browse root: %s", child.nodeid.to_string())
                    return child
            except Exception as exc:
                available.append(f"{child.nodeid.to_string()} = <read failed: {exc}>")

        raise RuntimeError(
            "Could not find Objects/BrowseProvider. Objects children were:\n  "
            + "\n  ".join(available)
        )

    async def _browse_one(self, node, browse_timeout, browse_retries):
        last_error = None
        for attempt in range(1, browse_retries + 2):
            try:
                return await asyncio.wait_for(
                    node.get_children(refs=ua.ObjectIds.HierarchicalReferences),
                    timeout=browse_timeout,
                )
            except Exception as exc:
                last_error = exc
                if attempt <= browse_retries:
                    self.logger.warning(
                        "Browse failed for %s (attempt %d/%d): %s",
                        node.nodeid.to_string(), attempt, browse_retries + 1, exc
                    )
                    await asyncio.sleep(min(attempt, 3))

        self._browse_failures.append((node.nodeid.to_string(), repr(last_error)))
        self.logger.error(
            "Skipping node after %d failed browse attempts: %s: %s",
            browse_retries + 1, node.nodeid.to_string(), last_error
        )
        return []

    async def start_node_browse(self, rootnode, browse_workers=4, browse_timeout=30.0, browse_retries=2):
        # Iterative queue-based browse. This avoids the original deep recursion and
        # O(n) `child not in self.nodes` lookup on every discovered node.
        queue = asyncio.Queue()
        root_key = rootnode.nodeid.to_string()
        self._seen_nodeids.add(root_key)
        self.nodes.append(rootnode)
        await queue.put(rootnode)

        bar = progressbar.ProgressBar(max_value=progressbar.UnknownLength)
        bar.update(1)
        processed = 0
        progress_lock = asyncio.Lock()

        async def worker():
            nonlocal processed
            while True:
                node = await queue.get()
                try:
                    children = await self._browse_one(node, browse_timeout, browse_retries)
                    for child in children:
                        key = child.nodeid.to_string()
                        if key in self._seen_nodeids:
                            continue
                        self._seen_nodeids.add(key)
                        self.nodes.append(child)
                        await queue.put(child)

                    async with progress_lock:
                        processed += 1
                        bar.update(len(self.nodes))
                        if processed % 500 == 0:
                            self.logger.info(
                                "Browse progress: processed=%d discovered=%d queued=%d failures=%d",
                                processed, len(self.nodes), queue.qsize(), len(self._browse_failures)
                            )
                finally:
                    queue.task_done()

        tasks = [asyncio.create_task(worker()) for _ in range(max(1, browse_workers))]
        await queue.join()

        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

        try:
            bar.finish()
        except Exception:
            pass

        self.logger.info(
            "Browse completed: %d nodes discovered, %d nodes skipped after failures",
            len(self.nodes), len(self._browse_failures)
        )

    async def export_xml(self, namespaces=None, output_file="export.xml", export_values=False):
        if namespaces:
            self.logger.info("Export only NS %s", namespaces)
            nodes = [node for node in self.nodes if node.nodeid.NamespaceIndex in namespaces]
        else:
            nodes = self.nodes

        if not nodes:
            counts = {}
            for node in self.nodes:
                ns = node.nodeid.NamespaceIndex
                counts[ns] = counts.get(ns, 0) + 1
            available = ", ".join(f"NS{k}={v}" for k, v in sorted(counts.items()))
            raise RuntimeError(
                f"No discovered nodes match namespace(s) {namespaces}. "
                f"Discovered namespace counts: {available}"
            )

        self.logger.info("Export nodes to %s", output_file)
        self.logger.info("Exporting %d nodes", len(nodes))
        self.logger.info("Export node values: %s", export_values)

        bar = progressbar.ProgressBar(max_value=len(nodes))
        exp = XmlExporter(self.client, export_values, bar.update)
        await exp.build_etree(nodes)
        await exp.write_xml(output_file)

        # Keep the original FT Optix-specific replacement.
        with open(output_file, "r", encoding="utf-8") as f:
            xml_content = f.read()

        xml_content = xml_content.replace(
            "<Uri>KEPServerEX</Uri>",
            "<Uri>KEPServerEnterprise</Uri>",
        )

        with open(output_file, "w", encoding="utf-8") as f:
            f.write(xml_content)

        self.logger.info("Export finished")

    @staticmethod
    def _certificate_paths(cert_dir):
        cert_dir = Path(cert_dir).resolve()
        return (
            cert_dir / "NodeXmlExporterOptix.der",
            cert_dir / "NodeXmlExporterOptix.pem",
        )

    @staticmethod
    def _create_client_certificate(cert_path, key_path, application_uri):
        """
        Create a persistent OPC UA application-instance certificate and private key.

        The same certificate/key pair is reused on later runs so Plant SCADA only
        needs to trust the exporter once.
        """
        cert_path = Path(cert_path)
        key_path = Path(key_path)

        if cert_path.exists() and key_path.exists():
            return False

        cert_path.parent.mkdir(parents=True, exist_ok=True)
        key_path.parent.mkdir(parents=True, exist_ok=True)

        hostname = socket.gethostname()

        private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )

        subject = issuer = x509.Name(
            [
                x509.NameAttribute(
                    NameOID.COMMON_NAME,
                    f"NodeXmlExporterOptix@{hostname}",
                ),
                x509.NameAttribute(
                    NameOID.ORGANIZATION_NAME,
                    "NodeXmlExporterOptix",
                ),
            ]
        )

        now = dt.datetime.now(dt.timezone.utc)

        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=3650))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.UniformResourceIdentifier(application_uri),
                        x509.DNSName(hostname),
                    ]
                ),
                critical=False,
            )
            .add_extension(
                x509.BasicConstraints(ca=False, path_length=None),
                critical=True,
            )
            .add_extension(
                x509.KeyUsage(
                    digital_signature=True,
                    content_commitment=True,
                    key_encipherment=True,
                    data_encipherment=True,
                    key_agreement=False,
                    key_cert_sign=False,
                    crl_sign=False,
                    encipher_only=None,
                    decipher_only=None,
                ),
                critical=True,
            )
            .add_extension(
                x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]),
                critical=False,
            )
            .sign(private_key, hashes.SHA256())
        )

        key_path.write_bytes(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )

        cert_path.write_bytes(
            certificate.public_bytes(serialization.Encoding.DER)
        )

        return True

    async def _configure_security(self, security, cert_dir):
        """
        security:
          auto              - use Basic256Sha256/SignAndEncrypt when offered,
                              otherwise use SecurityPolicy None.
          basic256sha256    - require Basic256Sha256/SignAndEncrypt.
          none              - force unsecured OPC UA.
        """
        if security == "none":
            self.logger.info("OPC UA security disabled by command line.")
            return

        endpoints = await self.client.connect_and_get_server_endpoints()

        policy_uri = SecurityPolicyBasic256Sha256.URI
        secure_endpoint = next(
            (
                endpoint
                for endpoint in endpoints
                if endpoint.SecurityPolicyUri == policy_uri
                and endpoint.SecurityMode == ua.MessageSecurityMode.SignAndEncrypt
            ),
            None,
        )

        if secure_endpoint is None:
            if security == "basic256sha256":
                available = sorted(
                    {
                        f"{ep.SecurityPolicyUri} / {ep.SecurityMode}"
                        for ep in endpoints
                    }
                )
                raise RuntimeError(
                    "Plant SCADA did not advertise a "
                    "Basic256Sha256 / SignAndEncrypt endpoint.\n"
                    "Advertised endpoints:\n  "
                    + "\n  ".join(available)
                )

            self.logger.info(
                "No Basic256Sha256/SignAndEncrypt endpoint found. "
                "Using SecurityPolicy None."
            )
            return

        hostname = socket.gethostname()
        application_uri = f"urn:{hostname}:NodeXmlExporterOptix"
        self.client.application_uri = application_uri
        self.client.name = "NodeXmlExporterOptix"
        self.client.description = "NodeXmlExporterOptix"

        cert_path, key_path = self._certificate_paths(cert_dir)

        created = self._create_client_certificate(
            cert_path,
            key_path,
            application_uri,
        )

        if created:
            self.logger.warning("Created OPC UA client certificate:")
            self.logger.warning("  Certificate: %s", cert_path)
            self.logger.warning("  Private key:  %s", key_path)
            self.logger.warning(
                "Plant SCADA may reject the first secure connection until "
                "this certificate is trusted."
            )

        self.logger.info(
            "Using OPC UA security: Basic256Sha256 / SignAndEncrypt"
        )

        # server_certificate is intentionally omitted.
        # asyncua discovers the server certificate from GetEndpoints.
        await self.client.set_security(
            SecurityPolicyBasic256Sha256,
            certificate=str(cert_path),
            private_key=str(key_path),
            mode=ua.MessageSecurityMode.SignAndEncrypt,
        )

    async def import_nodes(
        self,
        server_url="opc.tcp://localhost:16664",
        username="",
        password="",
        security="auto",
        cert_dir="certs",
        start="browseprovider",
        browse_workers=4,
        browse_timeout=30.0,
        browse_retries=2,
        request_timeout=30.0,
    ):
        # asyncua uses this timeout for each OPC UA service request.
        self.client = Client(server_url, timeout=request_timeout)
        # Plant SCADA advertises/revises this installation to a 10-minute session.
        self.client.session_timeout = 600_000

        if username:
            self.client.set_user(username)
        if password:
            self.client.set_password(password)

        try:
            await self._configure_security(security, cert_dir)
            await self.client.connect()

        except Exception as e:
            self.logger.error("No connection established: %s", e)

            error_text = f"{type(e).__name__}: {e}"

            if (
                "BadCertificateUntrusted" in error_text
                or "BadSecurityChecksFailed" in error_text
                or "BadCertificateInvalid" in error_text
            ):
                cert_path, _ = self._certificate_paths(cert_dir)
                self.logger.error("")
                self.logger.error(
                    "Plant SCADA rejected the OPC UA client certificate."
                )
                self.logger.error(
                    "Trust this certificate in Plant SCADA, then run the same command again:"
                )
                self.logger.error("  %s", cert_path)
                self.logger.error(
                    "AVEVA rejected-client store is normally under:"
                )
                self.logger.error(
                    r"  C:\ProgramData\AVEVA\PCS\OPC UA Rejected Client Certificates"
                )

            raise

        self.logger.info("Client connected to %s", server_url)

        namespace_array = await self.client.get_namespace_array()

        self.logger.info("OPC UA namespace table:")
        for index, namespace_uri in enumerate(namespace_array):
            self.namespaces[index] = namespace_uri
            self.logger.info("  NS%d = %s", index, namespace_uri)

        if start == "browseprovider":
            root = await self._find_browse_provider()
        else:
            root = self.client.get_root_node()
            self.logger.info("Browsing complete OPC UA Root node: %s", root.nodeid.to_string())

        self.logger.info(
            "Starting node collection with %d worker(s), browse timeout %.1fs, retries %d",
            browse_workers, browse_timeout, browse_retries
        )
        await self.start_node_browse(
            root,
            browse_workers=browse_workers,
            browse_timeout=browse_timeout,
            browse_retries=browse_retries,
        )
        self.logger.info("All reachable nodes collected")

    async def statistics(self):
        # Namespace statistics are calculated locally from discovered NodeIds.
        # The original version issued another OPC UA Read for every node here.
        self.logger.info("Calculating statistics")
        counts = {}
        for node in self.nodes:
            ns = node.nodeid.NamespaceIndex
            counts[ns] = counts.get(ns, 0) + 1

        self.logger.info("Discovered node counts by namespace:")
        for ns, count in sorted(counts.items()):
            self.logger.info(
                "  NS%d (%s): %d",
                ns, self.namespaces.get(ns, "<unknown>"), count
            )


async def main():
    parser = argparse.ArgumentParser(
        description="Export Node XML from an OPC UA server"
    )

    parser.add_argument(
        "serverUrl",
        help="Complete URL of the OPC UA server",
    )

    parser.add_argument(
        "outputFile",
        help="Save exported nodes in specified XML file",
    )

    parser.add_argument(
        "-n",
        "--namespace",
        metavar="<namespace>",
        dest="namespaces",
        action="append",
        type=int,
        help="Export only the given namespace index. Can be repeated.",
    )

    parser.add_argument(
        "-u",
        "--username",
        default="",
        metavar="<username>",
        dest="username",
        help="OPC UA username",
    )

    parser.add_argument(
        "-p",
        "--password",
        default="",
        metavar="<password>",
        dest="password",
        help="OPC UA password",
    )

    parser.add_argument(
        "-v",
        "--values",
        action="store_true",
        dest="export_values",
        help="Export variable values",
    )

    parser.add_argument(
        "--security",
        choices=("auto", "basic256sha256", "none"),
        default="auto",
        help=(
            "OPC UA transport security. "
            "Default: auto. For Plant SCADA secure OPC UA, "
            "Basic256Sha256/SignAndEncrypt is selected automatically."
        ),
    )

    parser.add_argument(
        "--cert-dir",
        default="certs",
        help=(
            "Directory containing the persistent exporter certificate/private key. "
            "Default: ./certs"
        ),
    )

    parser.add_argument(
        "--start",
        choices=("browseprovider", "root"),
        default="browseprovider",
        help="Browse starting point. Default: browseprovider (recommended for Plant SCADA).",
    )

    parser.add_argument(
        "--browse-workers",
        type=int,
        default=4,
        help="Concurrent Browse requests. Default: 4",
    )

    parser.add_argument(
        "--browse-timeout",
        type=float,
        default=30.0,
        help="Timeout per node Browse operation in seconds. Default: 30",
    )

    parser.add_argument(
        "--browse-retries",
        type=int,
        default=2,
        help="Retries for a failed Browse operation. Default: 2",
    )

    parser.add_argument(
        "--request-timeout",
        type=float,
        default=30.0,
        help="asyncua OPC UA request timeout in seconds. Default: 30",
    )

    args = parser.parse_args()

    exporter = NodeXMLExporter()

    try:
        await exporter.import_nodes(
            server_url=args.serverUrl,
            username=args.username,
            password=args.password,
            security=args.security,
            cert_dir=args.cert_dir,
            start=args.start,
            browse_workers=args.browse_workers,
            browse_timeout=args.browse_timeout,
            browse_retries=args.browse_retries,
            request_timeout=args.request_timeout,
        )

        await exporter.statistics()

        await exporter.export_xml(
            args.namespaces,
            args.outputFile,
            args.export_values,
        )

    except Exception:
        exporter.logger.exception("Exporter failed")
        sys.exit(1)

    finally:
        if exporter.client is not None:
            try:
                await exporter.client.disconnect()
            except Exception:
                pass


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    asyncio.run(main())
