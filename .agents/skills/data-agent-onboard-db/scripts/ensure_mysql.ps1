param(
    [int]$Port = 3306,
    [int]$WaitSeconds = 15
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..\..\..")).Path

function Test-TcpPort([string]$HostName, [int]$TargetPort) {
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $ar = $client.BeginConnect($HostName, $TargetPort, $null, $null)
        $ok = $ar.AsyncWaitHandle.WaitOne(1000, $false)
        if ($ok -and $client.Connected) {
            $client.EndConnect($ar)
            $client.Close()
            return $true
        }
        $client.Close()
        return $false
    } catch {
        return $false
    }
}

if (Test-TcpPort "127.0.0.1" $Port) {
    Write-Output "MYSQL_STATUS=ALREADY_RUNNING (127.0.0.1:$Port)"
    exit 0
}

$BaseDir = Join-Path $RepoRoot "refs\local_mysql\mysql-8.0.29-winx64"
$DataDir = Join-Path $RepoRoot "refs\local_mysql\data"
$Exe = Join-Path $BaseDir "bin\mysqld.exe"

if (-not (Test-Path $Exe) -or -not (Test-Path $DataDir)) {
    Write-Error "Portable MySQL 8.0.29 not found under refs\local_mysql\. Cannot start."
    exit 1
}

$argsList = @(
    "--basedir=$BaseDir",
    "--datadir=$DataDir",
    "--bind-address=127.0.0.1",
    "--port=$Port",
    "--mysqlx=0",
    "--default-authentication-plugin=mysql_native_password"
)
$proc = Start-Process -FilePath $Exe -ArgumentList $argsList -WindowStyle Hidden -PassThru

$deadline = (Get-Date).AddSeconds($WaitSeconds)
while ((Get-Date) -lt $deadline) {
    if (Test-TcpPort "127.0.0.1" $Port) {
        Write-Output "MYSQL_STATUS=STARTED pid=$($proc.Id) (127.0.0.1:$Port)"
        exit 0
    }
    Start-Sleep -Milliseconds 500
}

Write-Error "mysqld.exe (pid=$($proc.Id)) did not open 127.0.0.1:$Port within ${WaitSeconds}s"
exit 1
