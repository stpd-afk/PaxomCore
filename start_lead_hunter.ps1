$ErrorActionPreference = 'Stop'
$project = $PSScriptRoot
$url = 'http://127.0.0.1:8000/'
$python = Join-Path $project '.venv\Scripts\python.exe'

function Test-LeadHunter {
    try {
        $response = Invoke-WebRequest -Uri $url -UseBasicParsing -TimeoutSec 2
        return $response.StatusCode -eq 200 -and $response.Content.Contains('<title>PaxomCore</title>')
    } catch { return $false }
}

try {
    if (-not (Test-LeadHunter)) {
        if (-not (Test-Path -LiteralPath $python)) { throw 'Python environment not found.' }
        $probe = New-Object System.Net.Sockets.TcpClient
        try {
            $connection = $probe.ConnectAsync('127.0.0.1', 8000)
            try { $null = $connection.Wait(500) } catch { }
            if ($probe.Connected) { throw 'Port 8000 is occupied by another application.' }
        } finally { $probe.Dispose() }
        Start-Process -FilePath $python -ArgumentList '-u', '-m', 'lead_hunter.web' -WorkingDirectory $project -WindowStyle Hidden -RedirectStandardOutput (Join-Path $project 'web_server.log') -RedirectStandardError (Join-Path $project 'web_server_error.log')
        $ready = $false
        for ($i = 0; $i -lt 30; $i++) {
            if (Test-LeadHunter) { $ready = $true; break }
            Start-Sleep -Milliseconds 500
        }
        if (-not $ready) { throw 'PaxomCore did not start. See web_server_error.log in the project folder.' }
    }
    Start-Process $url
} catch {
    $_ | Out-String | Set-Content -LiteralPath (Join-Path $project 'launcher_error.log')
    Add-Type -AssemblyName PresentationFramework
    [System.Windows.MessageBox]::Show($_.Exception.Message, 'PaxomCore', 'OK', 'Error') | Out-Null
}
