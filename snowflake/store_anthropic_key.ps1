<#
One-time (and per-rotation) store of the Anthropic API key used for LLM summaries.
Encrypts with Windows DPAPI, tied to this Windows user + this machine.
The encrypted file lives at %LOCALAPPDATA%\anthropic\api_key.txt.

snow.ps1 decrypts it into ANTHROPIC_API_KEY only for runs that pass --summaries.

Usage:
    powershell -ExecutionPolicy Bypass -File store_anthropic_key.ps1               # paste at prompt
    powershell -ExecutionPolicy Bypass -File store_anthropic_key.ps1 -FromFile <path>
#>

param([string]$FromFile)

$dir = Join-Path $env:LOCALAPPDATA "anthropic"
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$path = Join-Path $dir "api_key.txt"

if ($FromFile) {
    $key = (Get-Content $FromFile -Raw) -split '[\s=:"'']+' | Where-Object { $_ -like 'sk-ant-*' } | Select-Object -First 1
    if (-not $key) {
        Write-Error "No key starting with 'sk-ant-' found in $FromFile."
        exit 1
    }
    $secure = ConvertTo-SecureString $key -AsPlainText -Force
    Remove-Variable key
} else {
    $secure = Read-Host "Paste Anthropic API key" -AsSecureString
    if ($secure.Length -eq 0) {
        Write-Error "No key entered."
        exit 1
    }
}

$text = $secure | ConvertFrom-SecureString
[System.IO.File]::WriteAllText($path, $text, (New-Object System.Text.UTF8Encoding($false)))

Write-Host "Stored encrypted Anthropic API key at $path"
