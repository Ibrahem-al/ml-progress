# Windows: finds Python 3.9+ (or installs it for you with winget) and runs install.py with the same arguments.
#   from a clone:   powershell -ExecutionPolicy Bypass -File install.ps1
#   alone:          irm https://raw.githubusercontent.com/Ibrahem-al/ml-progress/main/install.ps1 | iex
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'

function Find-Python {
    $tries = @(@('py', '-3'), @('python'), @('python3'))
    foreach ($d in Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe", "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue) {
        $tries += , @($d.FullName)
    }
    foreach ($t in $tries) {
        if (-not (Get-Command $t[0] -ErrorAction SilentlyContinue)) { continue }
        $rest = @($t | Select-Object -Skip 1)
        # ("python" may be the Microsoft Store's stand-in, which prints a hint and is no Python: so let it answer)
        $old = $ErrorActionPreference; $ErrorActionPreference = 'SilentlyContinue'
        $answer = & $t[0] @rest -c "import sys; print('yes' if sys.version_info >= (3, 9) else 'no')" 2>$null
        $ErrorActionPreference = $old
        if ("$answer".Trim() -eq 'yes') { return , $t }
    }
}

$here = $PSScriptRoot
$temp = $null
if (-not $here -or -not (Test-Path (Join-Path $here 'install.py'))) {
    Write-Host 'Downloading ML Progress ...'
    $temp = Join-Path $env:TEMP ('ml-progress-' + [guid]::NewGuid().ToString('N'))
    New-Item -ItemType Directory $temp | Out-Null
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    Invoke-WebRequest -UseBasicParsing 'https://github.com/Ibrahem-al/ml-progress/archive/refs/heads/main.zip' -OutFile "$temp\src.zip"
    Expand-Archive "$temp\src.zip" $temp
    $here = (Get-ChildItem $temp -Directory | Select-Object -First 1).FullName
}
$python = Find-Python
if (-not $python) {
    if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host 'Python 3.9 or newer is needed: https://www.python.org/downloads/windows/'
        if ($PSScriptRoot) { exit 1 }
        return
    }
    Write-Host 'Installing Python 3.13 for your user ...'
    winget install --exact --id Python.Python.3.13 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
    $python = Find-Python
    if (-not $python) {
        Write-Host 'Python was installed but is not found yet. Open a new terminal and run this again.'
        if ($PSScriptRoot) { exit 1 }
        return
    }
}
$given = @($python | Select-Object -Skip 1) + (Join-Path $here 'install.py') + @($args)
& $python[0] @given
$code = $LASTEXITCODE
if ($temp) { Remove-Item -Recurse -Force $temp -ErrorAction SilentlyContinue }
if ($PSScriptRoot) { exit $code }
