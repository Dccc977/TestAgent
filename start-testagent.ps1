param(
    [ValidateRange(1024, 65535)][int]$Port = 8766,
    [switch]$NoBrowser
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$logs = Join-Path $PSScriptRoot 'results'
$url = "http://127.0.0.1:$Port"

function Get-StartedProcess($record) {
    if (!(Test-Path -LiteralPath $record)) { return }
    try {
        $saved = Get-Content -LiteralPath $record -Raw | ConvertFrom-Json
        $process = Get-Process -Id $saved.Id -ErrorAction SilentlyContinue
        if ($process -and $process.StartTime.ToUniversalTime().Ticks.ToString() -eq $saved.StartTicks) {
            return $process
        }
    } catch { return }
}

function Start-AgentProcess($arguments, $label, $record) {
    $process = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $PSScriptRoot `
        -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs "$label.log") `
        -RedirectStandardError (Join-Path $logs "$label-error.log")
    @{Id = $process.Id; StartTicks = $process.StartTime.ToUniversalTime().Ticks.ToString()} |
        ConvertTo-Json -Compress | Set-Content -LiteralPath $record -Encoding Ascii
    return $process
}

function Test-Workbench {
    try {
        $schema = Invoke-RestMethod -Uri "$url/openapi.json" -TimeoutSec 2
        return $schema.info.title -eq 'AI QA Manager' -and $null -ne $schema.paths.'/v1/health'
    } catch { return $false }
}

function Test-MagpieGateway([string]$endpoint) {
    @'
import sys
import httpx
from config import get_settings

settings = get_settings()
headers = {"Authorization": "Bearer " + settings.MAGPIE_API_KEY} if settings.MAGPIE_API_KEY else {}
try:
    with httpx.Client(timeout=2, trust_env=False) as client:
        models = client.get(sys.argv[1], headers=headers).raise_for_status().json()
    ready = isinstance(models, dict) and models.get("object") == "list" and isinstance(models.get("data"), list)
except (httpx.HTTPError, ValueError):
    ready = False
print(int(ready))
'@ | & $python - $endpoint
}

function Start-MagpieGateway([string]$address, [int]$gatewayPort, [string]$endpoint) {
    if ((Test-MagpieGateway $endpoint) -eq '1') {
        Write-Host 'Reusing the running Magpie gateway.'
        return
    }
    if (Get-NetTCPConnection -LocalPort $gatewayPort -State Listen -ErrorAction SilentlyContinue) {
        Write-Warning "Magpie could not be reached on port $gatewayPort. Check its gateway address and Key."
        return
    }

    $magpie = $env:TESTAGENT_MAGPIE_EXE
    if (!$magpie) {
        $command = Get-Command magpie.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        $magpie = if ($command) { $command.Source } else { Join-Path $env:LOCALAPPDATA 'Programs\Magpie\magpie.exe' }
    }
    if (!(Test-Path -LiteralPath $magpie -PathType Leaf)) {
        Write-Warning 'Magpie CLI was not found. Install it or set TESTAGENT_MAGPIE_EXE to the local executable path.'
        return
    }

    $previousAddress = $env:MAGPIE_ADDR
    try {
        $env:MAGPIE_ADDR = $address
        $gateway = Start-Process -FilePath $magpie -ArgumentList 'serve' -WorkingDirectory $PSScriptRoot `
            -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logs 'magpie.log') `
            -RedirectStandardError (Join-Path $logs 'magpie-error.log')
    } finally {
        $env:MAGPIE_ADDR = $previousAddress
    }
    $readyBy = [DateTime]::UtcNow.AddSeconds(15)
    while ((Test-MagpieGateway $endpoint) -ne '1') {
        if ($gateway.HasExited -or [DateTime]::UtcNow -ge $readyBy) {
            Write-Warning 'Magpie did not become ready. Check the gateway Key and results/magpie-error.log.'
            return
        }
        Start-Sleep -Milliseconds 350
    }
    Write-Host 'Magpie gateway started.'
}

# Protect environment creation and service startup from repeated double-clicks.
$sha = [Security.Cryptography.SHA256]::Create()
$lockKey = [BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($PSScriptRoot.ToLowerInvariant()))).Replace('-', '')
$sha.Dispose()
$lock = New-Object Threading.Mutex($false, "Local\TestAgent-$lockKey")
$locked = $false
try {
    try { $locked = $lock.WaitOne(1000) }
    catch [System.Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { throw 'This copy of TestAgent is already starting. Wait for the first window.' }

    if (!(Test-Path -LiteralPath $python -PathType Leaf)) {
        Write-Host 'Creating the local Python environment...'
        if (Get-Command py.exe -ErrorAction SilentlyContinue) {
            & py.exe -3.12 -m venv .venv
        } else {
            if (!(Get-Command python.exe -ErrorAction SilentlyContinue)) { throw 'Install Python 3.12 first.' }
            & python.exe -c 'import sys; sys.exit(sys.version_info[:2] != (3, 12))'
            if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12 first.' }
            & python.exe -m venv .venv
        }
        if ($LASTEXITCODE -ne 0) { throw 'Could not create .venv. Check the Python 3.12 installation.' }
    }

    $requirementsHash = & $python -c 'from pathlib import Path; import hashlib, sys; print(hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())' requirements.txt
    if ($LASTEXITCODE -ne 0) { throw 'Could not read requirements.txt.' }
    $stamp = '.venv\testagent-requirements.sha256'
    if (!(Test-Path -LiteralPath $stamp) -or (Get-Content -LiteralPath $stamp -Raw).Trim() -ne $requirementsHash) {
        Write-Host 'Installing TestAgent dependencies...'
        & $python -m pip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed. Check the pip output above.' }
        Set-Content -LiteralPath $stamp -Value $requirementsHash -Encoding Ascii
    }

    if (!(Test-Path -LiteralPath '.env')) {
        @'
from pathlib import Path
import secrets

template = Path('.env.example').read_text(encoding='utf-8')
template = template.replace('MANAGER_API_TOKEN=\n', f'MANAGER_API_TOKEN={secrets.token_urlsafe(32)}\n', 1)
with Path('.env').open('x', encoding='utf-8') as config:
    config.write(template)
'@ | & $python -
        if ($LASTEXITCODE -ne 0) { throw 'Could not create the local .env file.' }
        Write-Host 'Created .env. Use its MANAGER_API_TOKEN to log into the workbench.'
    }
    New-Item -ItemType Directory -Path $logs -Force | Out-Null

    $launchSettings = @'
import json
from urllib.parse import urlsplit
from config import get_settings

settings = get_settings()
local_gateway = None
try:
    gateway = urlsplit(settings.MAGPIE_API_BASE.strip())
    if (gateway.scheme == "http" and gateway.hostname in {"127.0.0.1", "localhost", "::1"}
            and gateway.username is None and not gateway.query and not gateway.fragment
            and gateway.path.rstrip("/") in {"", "/v1"}):
        host = "[::1]" if gateway.hostname == "::1" else "127.0.0.1"
        port = gateway.port if gateway.port is not None else 80
        if port > 0:
            local_gateway = {
                "address": f"{host}:{port}",
                "port": port,
                "endpoint": f"http://{gateway.netloc}/v1/models",
            }
except ValueError:
    pass
print(json.dumps({"magpie": local_gateway, "feishu": bool(settings.FEISHU_APP_ID and settings.FEISHU_APP_SECRET)}))
'@ | & $python -
    if ($LASTEXITCODE -ne 0) { throw 'Could not read the local settings.' }
    $launchSettings = $launchSettings | ConvertFrom-Json
    if ($launchSettings.magpie) {
        try {
            Start-MagpieGateway $launchSettings.magpie.address $launchSettings.magpie.port $launchSettings.magpie.endpoint
        } catch {
            Write-Warning 'Could not start Magpie. Check its installation and results/magpie-error.log.'
        }
    }

    $record = Join-Path $logs "workbench-$Port.process.json"
    $server = Get-StartedProcess $record
    if (!$server) {
        if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
            throw "Port $Port is in use. Run Start-TestAgent.bat -Port 8767 or choose another free port."
        }
        $server = Start-AgentProcess "-m uvicorn manager.api:app_factory --factory --host 127.0.0.1 --port $Port" "workbench-$Port" $record
    } else {
        Write-Host 'Reusing the running TestAgent workbench.'
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(30)
    while (!(Test-Workbench)) {
        if ($server.HasExited -or [DateTime]::UtcNow -ge $deadline) {
            throw "Workbench did not become ready. See results/workbench-$Port-error.log."
        }
        Start-Sleep -Milliseconds 350
    }

    if ($launchSettings.feishu) {
        $record = Join-Path $logs 'feishu-rereview.process.json'
        if (!(Get-StartedProcess $record)) {
            $worker = Start-AgentProcess '-m manager.feishu_rereview' 'feishu-rereview' $record
            Start-Sleep -Seconds 3
            if ($worker.HasExited) { Write-Warning 'Feishu listener exited. See results/feishu-rereview-error.log.' }
        }
    } else {
        Write-Host 'Feishu listener skipped until FEISHU_APP_ID and FEISHU_APP_SECRET are configured.'
    }
    Write-Host "TestAgent is ready at $url/"
    if (!$NoBrowser) { Start-Process "$url/" }
} catch {
    Write-Host $_.Exception.Message -ForegroundColor Red
    exit 1
} finally {
    if ($locked) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
