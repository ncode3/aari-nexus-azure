param(
    [string]$ReportDirectory = (Join-Path $PSScriptRoot ("..\private-evidence\host-" + (Get-Date -Format "yyyyMMdd-HHmmss")))
)
# Inventory only: no service start, VM start, storage initialization, or deletion.
$ErrorActionPreference = "Continue"
$reportRoot = [IO.Path]::GetFullPath($ReportDirectory)
New-Item -ItemType Directory -Path $reportRoot -ErrorAction Stop | Out-Null
$summary = [ordered]@{ CapturedAt=(Get-Date -Format o); StorageProvisioned=$false }
Get-Service | Where-Object {
    $_.Name -match "postgres|minio|docker|podman" -or
    $_.DisplayName -match "postgres|minio|docker|podman"
} | Select-Object Status,Name,DisplayName |
    Export-Csv (Join-Path $reportRoot "windows-services.csv") -NoTypeInformation
Get-NetTCPConnection -State Listen -ErrorAction SilentlyContinue |
    Where-Object LocalPort -in @(5432,9000,9001,8000,8765) |
    Select-Object LocalAddress,LocalPort,OwningProcess |
    Export-Csv (Join-Path $reportRoot "listeners.csv") -NoTypeInformation

function Capture-Native {
    param([string]$FileName,[string]$Command,[string[]]$Arguments)
    $tool = Get-Command $Command -CommandType Application -ErrorAction SilentlyContinue
    if (!$tool) { return [ordered]@{ Available=$false; ExitCode=$null } }
    $result = & $tool.Source @Arguments 2>&1
    $code = $LASTEXITCODE
    $result | Out-File (Join-Path $reportRoot $FileName) -Encoding utf8
    return [ordered]@{ Available=$true; ExitCode=$code }
}
$summary.WSL = Capture-Native "wsl.txt" "wsl.exe" @("--list","--verbose")
$summary.DockerContexts = Capture-Native "docker-contexts.txt" "docker" @("context","ls")
$summary.DockerContainers = Capture-Native "docker-containers.json" "docker" @("ps","-a","--format","json")
$summary.DockerVolumes = Capture-Native "docker-volumes.json" "docker" @("volume","ls","--format","json")
$summary.PodmanMachines = Capture-Native "podman-machines.json" "podman" @("machine","list","--format","json")
$summary.PodmanConnections = Capture-Native "podman-connections.json" "podman" @("system","connection","list","--format","json")
$summary.PodmanContainers = Capture-Native "podman-containers.json" "podman" @("ps","-a","--format","json")
$summary.PodmanVolumes = Capture-Native "podman-volumes.json" "podman" @("volume","ls","--format","json")

$memory = Join-Path $env:LOCALAPPDATA "AARI\Nexus\state\nexus_memory.sqlite3"
$summary.MemoryFileExists = Test-Path -LiteralPath $memory -PathType Leaf
if ($summary.MemoryFileExists) {
    Get-Item -LiteralPath $memory | Select-Object FullName,Length,LastWriteTime |
        Export-Csv (Join-Path $reportRoot "nexus-memory.csv") -NoTypeInformation
}
$expected = @("cohort-progress-report.pdf","rasheed-jeheeb-progress-log (1).pdf",
              "rasheed-jeheeb-progress-log.pdf","Progress Report 2.pdf")
$downloadRows = foreach ($name in $expected) {
    $path = Join-Path (Join-Path $env:USERPROFILE "Downloads") $name
    $exists = Test-Path -LiteralPath $path -PathType Leaf
    [pscustomobject]@{
        Path=$path; Exists=$exists
        SHA256=$(if ($exists) { (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash } else { $null })
    }
}
$downloadRows | Export-Csv (Join-Path $reportRoot "week2-local-files.csv") -NoTypeInformation
$backupRoots = @((Join-Path $env:LOCALAPPDATA "AARI\Nexus"),
                  (Join-Path $PSScriptRoot "..\backups"))
$backupRows = foreach ($root in $backupRoots) {
    if (Test-Path -LiteralPath $root -PathType Container) {
        Get-ChildItem -LiteralPath $root -File -Recurse -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -in @(".zip",".dump",".backup",".sql") } |
            Select-Object FullName,Length,LastWriteTime
    }
}
$backupRows | Sort-Object LastWriteTime -Descending |
    Export-Csv (Join-Path $reportRoot "backup-candidates.csv") -NoTypeInformation
$summary.Scope = "CLI queries cover the currently selected engine connections only. Inspect other contexts, WSL filesystems and offline VM disks separately before concluding storage is absent."
$summary.NextGate = "Any inaccessible engine or unexamined VM means storage remains unknown. Do not initialize replacement volumes."
$summary | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $reportRoot "summary.json") -Encoding utf8
Write-Output "Read-only host inventory: $reportRoot"
Write-Output $summary.NextGate
