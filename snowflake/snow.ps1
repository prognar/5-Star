<#
Run a python script with SNOWFLAKE_PAT decrypted (DPAPI) into the environment.
Usage: powershell -ExecutionPolicy Bypass -File snow.ps1 <script.py> [args...]
#>

param(
    [Parameter(Mandatory = $true, Position = 0)]
    [string]$Script,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ScriptArgs
)

$path = Join-Path $env:LOCALAPPDATA "snowflake\pat.txt"
if (-not (Test-Path $path)) {
    Write-Error "No stored PAT at $path - run store_pat.ps1 first."
    exit 1
}

$secure = Get-Content $path | ConvertTo-SecureString
$bstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $plain = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
} finally {
    [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}

$env:SNOWFLAKE_PAT = $plain

# The Anthropic key is decrypted only when the script is asked for LLM summaries.
$wantsSummaries = $ScriptArgs -contains '--summaries'
if ($wantsSummaries) {
    $keyPath = Join-Path $env:LOCALAPPDATA "anthropic\api_key.txt"
    if (-not (Test-Path $keyPath)) {
        Remove-Item Env:\SNOWFLAKE_PAT
        Write-Error "No stored Anthropic key at $keyPath - run store_anthropic_key.ps1 first."
        exit 1
    }
    $kbstr = [System.Runtime.InteropServices.Marshal]::SecureStringToBSTR((Get-Content $keyPath | ConvertTo-SecureString))
    try {
        $env:ANTHROPIC_API_KEY = [System.Runtime.InteropServices.Marshal]::PtrToStringBSTR($kbstr)
    } finally {
        [System.Runtime.InteropServices.Marshal]::ZeroFreeBSTR($kbstr)
    }
}

python $Script @ScriptArgs
$exitCode = $LASTEXITCODE

Remove-Item Env:\SNOWFLAKE_PAT
if ($wantsSummaries) { Remove-Item Env:\ANTHROPIC_API_KEY }
exit $exitCode
