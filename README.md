# Plant SCADA to FactoryTalk Optix Exporter

Export the AVEVA Plant SCADA OPC UA address space to readable XML for the FactoryTalk Optix offline tag importer.

Capture the server structure once, then generate XML from the saved SQLite snapshot without reconnecting to Plant SCADA.

Based on the original [FT Optix OPC UA XML exporter](https://github.com/ryu091/ftoptix_opc_ua_xml_export_client).

## Features

- Captures all exposed descendants of `Objects > BrowseProvider`.
- Includes tag properties, extensions, attributes, and references.
- Resumes interrupted capture using saved checkpoints.
- Uses an existing certificate with **Basic256Sha256 / SignAndEncrypt**.
- Detects the Plant SCADA namespace by URI.
- Generates XML entirely offline from a completed snapshot.
- Supports conversion of an existing complete NodeSet XML.
- Produces readable XML with two-space indentation.

## Installation

Use **Python 3.11, 64-bit Windows** with the bundled dependency wheels.

Extract or download the entire project, then run in PowerShell:

```powershell
cd plantscada-ftoptix-exporter
python -m venv .venv
Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope Process
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Keep `requirements.lock.txt` and the `wheels` folder alongside `requirements.txt`.

Keep all Python modules together. `NodeXmlExporterOptix.py` is the main entry point; the other Python files provide supporting functionality.

## Convert an existing snapshot — no server required

```powershell
python NodeXmlExporterOptix.py xml RCC_Fresh.raw.sqlite RCC_Final.xml --layout optix-direct
```

Plant SCADA can remain stopped. This command does not require certificates or an OPC UA connection.

The snapshot must contain a completed capture. Repeat the same command if offline generation is interrupted; completed export chunks are reused.

### Explicit DataType compatibility option

If conversion fails because the snapshot contains bad-status DataType metadata:

```powershell
python NodeXmlExporterOptix.py xml RCC_Fresh.raw.sqlite RCC_Final_compat.xml --layout optix-direct --allow-bad-datatype
```

This option retains audit reporting for the affected metadata. It does not make bad-status metadata validated.

## Convert an existing XML — no server required

Use the original complete exported XML, including its BrowseProvider and project wrappers:

```powershell
python NodeXmlExporterOptix.py format RCC_Fresh_compat.xml RCC_Final.xml --layout optix-direct
```

Do not use an already flattened layout as the source.

## Capture from Plant SCADA

Plant SCADA must be running with the project loaded. Leave **Disable properties and extensions** unchecked.

Place your existing trusted certificate and matching private key locally at:

```text
certs/
  NodeXmlExporterOptix.der
  NodeXmlExporterOptix.pem
```

Do not replace an already approved certificate unnecessarily.

Start a fresh capture:

```powershell
python NodeXmlExporterOptix.py capture "opc.tcp://127.0.0.1:48031/plantscada" RCC_New.raw.sqlite --cert-dir certs --browse-workers 12 --export-workers 12 --browse-timeout 20 --browse-retries 1
```

For a remote server, replace `127.0.0.1` with its address.

Capture saves the hierarchy and XML metadata together. Plant SCADA must remain available until **Raw capture complete** appears.

### Resume after a runtime or license timeout

Restart Plant SCADA, then repeat the capture command with `--resume`:

```powershell
python NodeXmlExporterOptix.py capture "opc.tcp://127.0.0.1:48031/plantscada" RCC_New.raw.sqlite --cert-dir certs --browse-workers 12 --export-workers 12 --browse-timeout 20 --browse-retries 1 --resume
```

Keep the associated `RCC_New.raw.sqlite.capture` directory. The completed snapshot alone is sufficient for subsequent offline XML conversion.

## XML layouts

| Option | Result |
|---|---|
| `original` | Default compatibility output |
| `optix-folders` | Group folders containing tag folders and their variables |
| `optix-direct` | Variables directly beneath their group folders where eligible tag folders are removed |

Example `optix-direct` layout:

```text
G01
├── G01_EIC_BOOST_PRESS_2_ORDsp.Item Access Rights
├── G01_EIC_BOOST_PRESS_2_ORDsp.Server Scan Rate
└── G01_EIC_BOOST_PRESS_2_ORDsp.EU Units
```

The direct layout removes the BrowseProvider and project wrappers, strips the project prefix from presentation names, and preserves variable NodeId identifier strings and data types.

It exports the variables actually captured. It does not fabricate process-value variables from tag objects.

Use a new output filename when changing layout or compatibility settings.

## Import into FactoryTalk Optix

1. Wait for **Final XML created offline** and successful command completion.
2. Open the OPC UA client's tag importer.
3. Select **Offline** and browse to the generated XML.
4. Refresh, select the required folders and variables, and click **Apply**.

Successful offline import does not prove live tag connectivity.

## Publishing and security

Never upload your certificate private key, working capture data, or checkpoints to a public repository.

The local working ZIP may contain credentials. Remove them before publishing source files.

## License

See [LICENSE](LICENSE) for the GNU GPL version 3 license.
