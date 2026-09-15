"""Check the bundled modules and dependencies without contacting OPC UA."""
import importlib
import sys
from pathlib import Path
from unittest.mock import patch
import asyncua

with patch("socket.socket.connect", side_effect=AssertionError("network forbidden")), patch("asyncua.Client.__init__", side_effect=AssertionError("client construction forbidden")):
    for name in ("NodeXmlExporterOptix", "RawSnapshot", "ResumeState", "OptixLayout", "MetadataCache", "NodeXmlExporterOptix_PlantSCADA", "NodeXmlExporterOptix_PlantSCADA_v2", "SessionBrowseRestore", "UaExportServices", "XmlExporterOptix"):
        importlib.import_module(name)
    from NodeXmlExporterOptix_PlantSCADA import NodeXMLExporter
    certs = Path(__file__).resolve().parent / "certs"
    NodeXMLExporter.validate_certificate(certs / "NodeXmlExporterOptix.der", certs / "NodeXmlExporterOptix.pem")
print("PASS: all exporter modules import; existing certificate/key match; no OPC UA connection.")
print("Python", sys.version.split()[0], "asyncua", asyncua.__version__)
