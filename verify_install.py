"""Check the bundled modules and dependencies without contacting OPC UA."""
import importlib
import sys
from pathlib import Path
from unittest.mock import patch
import asyncua

with patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), patch("asyncua.Client.__init__", side_effect=AssertionError("client construction forbidden")):
    for name in ("NodeXmlExporterOptix", "NodeXmlExporterOptix_PlantSCADA", "TagBrowser",
                 "GuiCheckpoint", "FieldYamlExporter", "RawSnapshot", "ResumeState",
                 "OptixLayout", "MetadataCache", "SessionBrowseRestore", "UaExportServices",
                 "XmlExporterOptix", "OfflineBrowser", "OfflineOptix", "PlantScadaOffline",
                 "PlantScadaMapping"):
        importlib.import_module(name)
    from NodeXmlExporterOptix_PlantSCADA import NodeXMLExporter
    certs = Path(__file__).resolve().parent / "certs"
    cert = certs / "NodeXmlExporterOptix.der"
    key = certs / "NodeXmlExporterOptix.pem"
    if cert.exists() != key.exists():
        sys.exit("Incomplete certificate/key pair in certs. Restore the missing file.")
    if cert.exists():
        NodeXMLExporter.validate_certificate(cert, key)
        print("Existing certificate/key match.")
    else:
        print("No local certificate pair installed. Skipping certificate check.")
print("PASS: all exporter modules import; no OPC UA connection.")
print("Python", sys.version.split()[0], "asyncua", asyncua.__version__)
