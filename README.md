# Plant SCADA to FactoryTalk Optix Exporter

Browse live OPC UA servers or open a local AVEVA Plant SCADA project to export tags for FactoryTalk Optix.

[Installation](#installation) · [Live browsing](#browse-and-export-a-selection) · [Offline XML export](#offline-ft-optix-xml)

## Plant SCADA Tag Browser

Both screenshots use fictional demo data. Select an image to view it at full size.

| Live OPC UA | Offline Plant SCADA |
| --- | --- |
| [![Live OPC UA address space and connection settings](screenshots/live.png)](screenshots/live.png) | [![Offline project browser with an equipment folder selected](screenshots/offline.png)](screenshots/offline.png) |

## Browse and export offline in the desktop application

1. Run **Launch_Exporter.bat** and open **Offline Plant SCADA**. The Live OPC UA
   tab retains its own selection and any existing connection.
2. Browse to a project containing variable.DBF. The picker opens in the newest detected AVEVA Plant SCADA User folder by default. The picker suggests
   `references/<project folder name>` when present. Check that the reference
   folder matches your project, or clear it for a draft. Select **Load Project**.
3. Browse clusters and equipment, use Ctrl+F to search, and double-click a tag
   to inspect its configuration and captured identifiers. The tree represents
   configured tags. Each tag export includes its captured property nodes.
4. Select folders or tags with Ctrl or Shift and right-click, or use **Export All XML**.
   Choose a destination outside the source projects. A new dated folder opens
   after export. Review the CSV before importing. Stop cancels the current
   offline operation without changing previous exports.

The tab uses an in-memory snapshot. Reload after changing project files or
reference XML. Switching tabs does not disconnect a running live session.

## Offline FT Optix XML

Double-click **Export_Offline_Optix.bat**, select the project and choose **Yes**
to use saved NodeSets for that project. The launcher opens a new results folder.
For a configuration-only engineering draft choose **No**.

```powershell
.\.venv\Scripts\python.exe -B PlantScadaOffline.py "C:\path\User\Project" --references "C:\path\NodeSets" --optix
```

- **Optix.xml** includes captured variables and reconstructed .Field variables
  alongside their siblings. A missing Field requires one captured identifier
  stem and one parent folder. A captured Field under another prefix prevents
  duplicate reconstruction. Numeric prefixes in brackets distinguish duplicate
  presentation names. Import into a test project first.
- Filter **DataType_Review.csv** by **InferredField = Yes** for the reconstructed
  addresses, assigned types and parent NodeIds. Verify existence, access and
  array rank before binding. No access flags or array dimensions are inferred.
- **EngineeringDraft.xml** covers tags without captured addresses using a
  separate offline namespace. Replace its placeholders before live use.
- **DataType_Review.csv** lists uncertain conversions, exclusions and identity
  issues. Filter by Output and ReviewReason. Numbers refer to source DBF rows.
  XML files are created only for nonempty groups.

Scaling selects the Field type and does not convert runtime values. Changed
numeric ranges use Double. For blank engineering zero with raw zero 0, the
full endpoints suggest native type when equal or Double otherwise. These
cases always require review. Other ambiguous cases use a supported captured
type, then the configured native type, then BaseDataType. Captured property
types and ranks are retained. Check validation.json for conflicts or extra
XML tags. No credentials, connection or compile are required.

## Offline project validation and type mapping

Double-click **Validate_Project.bat**. Select the project directory containing
`variable.DBF`, then a separate folder of NodeSet XML exports from that project.
Cancel either picker to stop. The picker checks SHA256.json if present.
Each run analyses only those files. No project mappings are shared between runs.

Reference files, project data and client credentials stay local. To validate
from the command line use Python 3.11 or later in the project environment.

```powershell
.\.venv\Scripts\python.exe -B PlantScadaOffline.py "C:\path\User\Project" --references "C:\path\NodeSets"
```

Omit `--references` for a catalogue alone. The reader expects sibling includes
and character-only dBASE III tables. Text decoding defaults to strict ASCII.
Supply `--encoding cp1252` only if that code page is confirmed. Use a stable
project snapshot during extraction. Keep the local XML and reports private.

Each run creates a dated subdirectory of `offline-results`.

- **catalogue.json** retains active variable fields, source records, deleted
  record numbers, equipment and device links, include graph and warnings.
- **validation.json** compares exact cluster/tag names, counts missing suffixes
  and lists prefix differences and conflicting XML DataType declarations.
- **observations.json** retains the exact identifier stems, Field parents where
  available, and property types by file. Standard type aliases are resolved.
- **mapping.json** compares DBF types and scales against observed Field types,
  counts properties per logical tag, groups missing declarations by device and
  checks numeric prefixes against DBF records and internal IDs. Each source
  record links back to the catalogue. A candidate_only type is a hypothesis
  supported by this input set. It never creates a node or supplies a live ID.

The reader accepts string identifiers of the form
`ns=N;s=[digits:]cluster.tag.property`, splitting at the final period. It resolves
N in each file. Use `--namespace-uri` for a different browse URI. Inspect unparsed
IDs and duplicates before relying on matches. Conflicting declarations, name
mismatches or scale-rule disagreements produce a nonzero exit after reporting.
No single identifier is chosen when references disagree.

The scalar profile tests native types for absent or equal ranges and Double
for changed numeric ranges. Missing endpoints stay separate from explicit zeros.
Array dimensions, custom types, permissions and live values need separate evidence.

Name coverage does not verify server IDs, live values, access or type conversion.
Missing Field/Valid declarations and differing prefixes are reported separately.
Review warnings even when the name check passes. Validation alone writes no import XML.

## Existing live exporter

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

`MANIFEST.sha256.json` covers the source files and bundled dependencies as
stored in Git. Local line-ending conversion may change working-copy hashes.

Run `python verify_install.py` to check imports and any installed client
certificate pair without connecting to a server. The repository does not
include a working client identity. Keep your private key out of Git.

Keep all Python modules together. `NodeXmlExporterOptix.py` is the main entry point; the other Python files provide supporting functionality.

The original Kepware command and the GUI's **Export KEPServer XML** action use `NodeXmlExporterOptix.py`. Plant SCADA connection and capture logic lives in `NodeXmlExporterOptix_PlantSCADA.py`, with certificate handling included. The GUI, XML writer, layout conversion, and checkpoint modules are shared where needed. The retired `NodeXmlExporterOptix_PlantSCADA_v2.py` is no longer needed.

## Browse and export a selection

```powershell
.\.venv\Scripts\python.exe NodeXmlExporterOptix.py gui
```

Enter the server endpoint and select the folder containing your existing trusted certificate and key. Click **Connect** and expand **BrowseProvider**. Each branch loads on demand.

For a KEPServer endpoint configured with Security Policy and Message Security Mode both set to **None**, select **None / Anonymous** under **Connection security**, leave the username and password blank, and click **Connect**. The tree starts at **Objects** on servers without a Plant SCADA BrowseProvider.

Right-click one or more rows and choose **Export KEPServer XML…** to use the same sequential XML exporter as the original command. Keep the server namespace at **2** to match `--namespace 2`. Folder selections include descendants. Variable selections export only the selected variable. This option requires a live connection and writes directly to XML. It reports node read errors and continues, as the original command does.

Click **Stop** beside the progress bar to cancel the current operation and keep the browser open. Exports write the output file once it is ready.

Regular XML and YAML exports save a `<output>.resume.sqlite` checkpoint beside the output, capturing required metadata in batches during discovery. Once the capture is complete, the file is generated from the checkpoint alone.

After stopping, closing the GUI, or losing the connection, use **Resume Export…** to open the checkpoint. The GUI tries the local data first and never reconnects automatically. If required records are missing, connect to the original OPC UA endpoint with the same username and then resume again. The GUI uses that connection to fill in missing records. The password is never stored in the checkpoint.

Use **Ctrl-click** to select separate rows or **Shift-click** to select a range. Right-click a selected row to export all selected nodes into one file. A child already included through a selected object is exported once.

**Expand All** opens the entire BrowseProvider tree. **Expand Selected** opens only selected object branches. **Collapse All** closes the browsed branches while keeping the tree and selection available. The status area shows the number of selected rows. Use **Stop** to stop browsing and keep the rows already loaded.

For either XML export option, select **PlantSCADA.OPCUA.Browse** or **KEPServerEnterprise** in **XML namespace URI**. The NodeSet writes that URI as its only custom namespace and model. It uses index 1 for the exported custom namespace and index 0 for standard OPC UA nodes. This selection applies to the output XML.

Right-click an object such as **Unit01** or **PV** to export its subtree, or right-click a variable such as **Field** or **Format** to export that variable alone. **Export to YAML** writes supported scalar variables into one folder in the existing Optix paste format. Set **Optix namespace** to the index used in your project. **Export to XML** uses the Optix direct layout: group folders remain, variables from nested leaf tag objects move directly under their parent folders, and the discovered hierarchy is reused without a second reference pass. **Export to XML with full references** keeps the original hierarchy and requests additional references within the selection.

## Fast tag export to Optix YAML

Use this mode for scalar Plant SCADA variables with string NodeIds and supported built-in types. It batches Browse requests, traverses objects and views under BrowseProvider, and reads only the DataType and ValueRank of matching variables. By default, discovery includes every matching variable suffix, including `.Field`, `.Valid`, and `.Status`. It writes a flat YAML fragment directly without a raw capture or XML conversion.

Start with Unit01 to verify the mapping in your project. Use the same server URL and trusted certificate options as your existing capture command.

```powershell
.\.venv\Scripts\python.exe NodeXmlExporterOptix.py yaml "opc.tcp://127.0.0.1:48031/plantscada" Unit01.yaml --optix-namespace 9 --folder Company --field-id "0:Cluster1.Example_Unit01_PV.Field"
```

Use the namespace index from an existing imported Plant SCADA tag in your Optix project. `--zero-prefix` produces the verified Unit01 form `ns=9;s=0:Cluster1.Example_Unit01_PV.Field`. Without this flag, the exporter preserves the server's string identifier as returned during Browse. Verify the chosen form at runtime for your tags.

`--node-id` (also accepted as `--field-id`) skips BrowseProvider discovery. Pass the exact string identifier from UAExpert's Attributes panel, including any numeric prefix, and repeat the option for multiple known variables. Omit it for discovery. Use `--fields-only` for the previous `.Field` filter, or `--match` to filter by identifier text. The output includes a folder entry to paste into the `Children:` list under `OPCUAClient1 > Objects`. If the folder already exists, append only the variable entries under its existing `Children:` list.

The exporter reports browse counts and elapsed time. If a batch times out, discovery retries with one node per request. To start with that setting, use `--browse-batch-size 1 --browse-workers 1`. For a complete NodeSet with the hierarchy, references, and other node types, use the capture and XML workflow below.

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
