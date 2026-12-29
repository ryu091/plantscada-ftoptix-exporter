@echo off
setlocal
if not "%~2"=="" goto usage
set "EXPORTER_CLEAN_MODE=preview"
if /i "%~1"=="/apply" set "EXPORTER_CLEAN_MODE=apply"
if not "%~1"=="" if /i not "%~1"=="/apply" goto usage
set "EXPORTER_CLEAN_ROOT=%~dp0"
set "EXPORTER_CLEAN_SCRIPT=%~f0"

powershell.exe -NoLogo -NoProfile -NonInteractive -Command "$body = ([IO.File]::ReadAllText($env:EXPORTER_CLEAN_SCRIPT) -split '(?m)^# POWERSHELL BODY\r?\n', 2)[1]; & ([scriptblock]::Create($body))"
exit /b %errorlevel%

:usage
echo Usage: Clean_Exporter.bat [/apply]
exit /b 2

# POWERSHELL BODY
$ErrorActionPreference = 'Stop'
try {
    $root = (Get-Item -LiteralPath $env:EXPORTER_CLEAN_ROOT -Force).FullName.TrimEnd('\')
    foreach ($marker in 'NodeXmlExporterOptix.py', 'TagBrowser.py', 'requirements.txt') {
        if (-not (Test-Path -LiteralPath (Join-Path $root $marker) -PathType Leaf)) {
            throw "Exporter folder check failed: $marker"
        }
    }

    $keep = @(
        '.git', '.gitattributes', '.gitignore', '.venv', 'AGENTS.md', 'certs', 'tests', 'wheels',
        'LICENSE', 'README.md', 'MANIFEST.sha256.json', 'requirements.txt', 'requirements.lock.txt',
        'Clean_Exporter.bat', 'Launch_Exporter.bat', 'verify_install.py', 'NodeXmlExporterOptix.py',
        'NodeXmlExporterOptix_PlantSCADA.py',
        'TagBrowser.py', 'TagBrowser.ico', 'branding', 'screenshots', 'GuiCheckpoint.py', 'FieldYamlExporter.py', 'MetadataCache.py',
        'OptixLayout.py', 'RawSnapshot.py', 'ResumeState.py', 'SessionBrowseRestore.py',
        'references', 'xml', 'offline-results', 'PlantScadaOffline.py', 'PlantScadaMapping.py',
        'OfflineOptix.py', 'OfflineBrowser.py', 'Export_Offline_Optix.bat',
        'Validate_Project.bat', 'UaExportServices.py', 'XmlExporterOptix.py'
    )
    # Client identities may be stored beside the scripts as well as inside certs.
    # Preserve certificate/key files so cleanup does not disturb trusted connections.
    $identityExtensions = @('.der', '.pem', '.crt', '.cer', '.key', '.pfx', '.p12')
    $extra = @(foreach ($item in Get-ChildItem -LiteralPath $root -Force) {
        if ($item.Name -in $keep) { continue }
        if (-not $item.PSIsContainer -and $item.Name -like 'Validate_*.bat') { continue }
        if (-not $item.PSIsContainer -and $item.Extension -in $identityExtensions) { continue }
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            Write-Warning "Leaving link or junction in place: $($item.Name)"
            continue
        }
        $parent = [IO.Path]::GetDirectoryName($item.FullName)
        if (-not [string]::Equals($parent, $root, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Unexpected source path: $($item.FullName)"
        }
        $item
    })

    if (-not $extra.Count) {
        Write-Host 'No extra items to move.'
        exit 0
    }

    Write-Host "Exporter: $root"
    Write-Host 'Keeping current GUI, Plant SCADA and Kepware modules, dependencies, and certificate/key files.'
    Write-Host 'Close the exporter before applying cleanup.'
    if ($env:EXPORTER_CLEAN_MODE -ne 'apply') {
        Write-Host 'Preview only. These items would move to a sibling backup folder:'
        foreach ($item in $extra) { Write-Host "  $($item.Name)" }
        Write-Host 'Run Clean_Exporter.bat /apply to move them.'
        exit 0
    }

    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $suffix = [guid]::NewGuid().ToString('N').Substring(0, 8)
    $backupName = [IO.Path]::GetFileName($root) + "_backup_${stamp}_${suffix}"
    $backup = Join-Path ([IO.Path]::GetDirectoryName($root)) $backupName
    New-Item -ItemType Directory -Path $backup | Out-Null
    Write-Host "Backup: $backup"
    foreach ($item in $extra) {
        Move-Item -LiteralPath $item.FullName -Destination $backup
        Write-Host "Moved: $($item.Name)"
    }
    Write-Host 'Cleanup complete.'
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
