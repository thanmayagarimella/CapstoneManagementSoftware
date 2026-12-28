param(
    [string] $BackupRoot = (Join-Path $PSScriptRoot "..\backups"),
    [string] $PrivateUploadRoot = (Join-Path $PSScriptRoot "..\private_uploads")
)

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not [System.IO.Path]::IsPathRooted($PrivateUploadRoot)) {
    $PrivateUploadRoot = Join-Path $repoRoot $PrivateUploadRoot
}
if (-not (Test-Path -LiteralPath $PrivateUploadRoot)) {
    New-Item -ItemType Directory -Path $PrivateUploadRoot -Force | Out-Null
}
$PrivateUploadRoot = (Resolve-Path $PrivateUploadRoot).Path
New-Item -ItemType Directory -Path $BackupRoot -Force | Out-Null
$BackupRoot = (Resolve-Path $BackupRoot).Path

$stamp = "$(Get-Date -Format 'yyyyMMdd-HHmmss-fff')-$PID"
$dumpName = "capstone-$stamp.dump"
$archiveName = "private-uploads-$stamp.zip"
$dumpPath = Join-Path $BackupRoot $dumpName
$archivePath = Join-Path $BackupRoot $archiveName
$containerDumpPath = "/tmp/$dumpName"

$runningWeb = docker compose ps --status running -q web
if ($LASTEXITCODE -ne 0) { throw "Could not inspect Compose web state." }
$runningNginx = docker compose ps --status running -q nginx
if ($LASTEXITCODE -ne 0) { throw "Could not inspect Compose Nginx state." }
if ($runningWeb -or $runningNginx) {
    docker compose stop nginx web
    if ($LASTEXITCODE -ne 0) { throw "Could not stop web services for a consistent backup." }
}

try {
    docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc --file="$1"' _ $containerDumpPath
    if ($LASTEXITCODE -ne 0) { throw "PostgreSQL dump failed." }
    docker compose cp "db:$containerDumpPath" $dumpPath
    if ($LASTEXITCODE -ne 0) { throw "Could not copy the PostgreSQL dump from the database container." }
    docker compose exec -T db rm -f $containerDumpPath
    if ($LASTEXITCODE -ne 0) { throw "Could not remove the temporary dump from the database container." }

    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [System.IO.Compression.ZipFile]::CreateFromDirectory(
        $PrivateUploadRoot,
        $archivePath,
        [System.IO.Compression.CompressionLevel]::Optimal,
        $false
    )
} catch {
    Remove-Item -LiteralPath $dumpPath -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $archivePath -ErrorAction SilentlyContinue
    throw
} finally {
    docker compose exec -T db rm -f $containerDumpPath | Out-Null
    if ($runningWeb) {
        docker compose start web
        if ($LASTEXITCODE -ne 0) { Write-Error "Backup finished, but the web service did not restart." }
    }
    if ($runningNginx) {
        docker compose start nginx
        if ($LASTEXITCODE -ne 0) { Write-Error "Backup finished, but Nginx did not restart." }
    }
}

Write-Output "Database: $dumpPath"
Write-Output "Private uploads: $archivePath"
