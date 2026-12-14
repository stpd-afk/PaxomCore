[CmdletBinding(DefaultParameterSetName='Build')]
param(
    [Parameter(Mandatory=$true, ParameterSetName='Init')]
    [ValidatePattern('^[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}$')]
    [string]$Initialize,
    [Parameter(Mandatory=$true, ParameterSetName='Build')]
    [string]$Sdk,
    [Parameter(ParameterSetName='Build')]
    [string]$Python='python'
)
$ErrorActionPreference='Stop'
$root=Split-Path -Parent $PSScriptRoot
$channel=Join-Path $PSScriptRoot 'channel.json'
$utf8=New-Object Text.UTF8Encoding $false
$provider=New-Object Security.Cryptography.CspParameters 24
$provider.KeyContainerName='PaxomCore.ReleaseSigning.v1'
$provider.Flags=[Security.Cryptography.CspProviderFlags]::UseExistingKey
if ($Initialize -and (Test-Path -LiteralPath $channel)) { throw 'Channel already exists. Do not replace an existing trust root.' }
try {
    $rsa=New-Object Security.Cryptography.RSACryptoServiceProvider 3072,$provider
} catch {
    if (!$Initialize) { throw 'This Windows user does not have the channel signing key.' }
    $provider.Flags=[Security.Cryptography.CspProviderFlags]::UseNonExportableKey
    $rsa=New-Object Security.Cryptography.RSACryptoServiceProvider 3072,$provider
}
$rsa.PersistKeyInCsp=$true
try {
    if ($rsa.KeySize -ne 3072 -or $rsa.CspKeyContainerInfo.Exportable) { throw 'Expected a non-exportable 3072-bit Windows key.' }
    $public=$rsa.ToXmlString($false)
    $sha=[Security.Cryptography.SHA256]::Create()
    try {
        $fp=[BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($public))).Replace('-','').ToLowerInvariant()
    } finally { $sha.Dispose() }
    Write-Output "Public key fingerprint SHA256: $fp"
    if ($Initialize) {
        $config=[ordered]@{repository=$Initialize;sequence=1;version='1.0.0';publicKey=$public}
        [IO.File]::WriteAllText($channel,($config|ConvertTo-Json)+"`n",$utf8)
        return
    }
    $config=Get-Content $channel -Encoding UTF8 -Raw|ConvertFrom-Json
    if ($config.publicKey -cne $public) { throw 'Signing key does not match embedded channel.' }
    $sdkFolder=(Resolve-Path -LiteralPath $Sdk).Path
    foreach ($dll in 'Microsoft.Web.WebView2.Core.dll','Microsoft.Web.WebView2.WinForms.dll','WebView2Loader.dll') {
        $signature=Get-AuthenticodeSignature -LiteralPath (Join-Path $sdkFolder $dll)
        if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation,') {
            throw "Invalid Microsoft signature: $dll"
        }
    }
    $out=Join-Path $root ('dist\v'+$config.version)
    if (Test-Path -LiteralPath $out) { throw 'Refusing to overwrite an existing release. Use a fresh build tree or bump the version and sequence.' }
    & $Python -I -B (Join-Path $PSScriptRoot 'tests/run.py')
    if ($LASTEXITCODE -ne 0) { throw 'Update checks failed.' }
    & $Python -I -B (Join-Path $PSScriptRoot 'build.py') $sdkFolder
    if ($LASTEXITCODE -ne 0) { throw 'Build failed.' }
    if ((Get-Content $channel -Encoding UTF8 -Raw|ConvertFrom-Json|ConvertTo-Json -Compress) -cne ($config|ConvertTo-Json -Compress)) { throw 'Channel changed while building.' }
    & $Python -I -B (Join-Path $PSScriptRoot 'tests/upgrade.py')
    if ($LASTEXITCODE -ne 0) { throw 'Isolated upgrade failed.' }
    $name='PaxomCore-Setup.exe'
    New-Item -ItemType Directory -Path $out | Out-Null
    $payload=Join-Path $out $name
    [IO.File]::Copy((Join-Path $root "dist\$name"),$payload,$false)
    $release=[ordered]@{repository=$config.repository;sequence=[int]$config.sequence;version=$config.version;
        asset=$name;bytes=(Get-Item -LiteralPath $payload).Length;sha256=(Get-FileHash -LiteralPath $payload -Algorithm SHA256).Hash.ToLowerInvariant()}
    $bytes=$utf8.GetBytes(($release|ConvertTo-Json -Compress)+"`n")
    $sig=$rsa.SignData($bytes,[Security.Cryptography.CryptoConfig]::MapNameToOID('SHA256'))
    if (!$rsa.VerifyData($bytes,[Security.Cryptography.CryptoConfig]::MapNameToOID('SHA256'),$sig)) { throw 'Signature self-check failed.' }
    [IO.File]::WriteAllBytes((Join-Path $out 'paxomcore-update.json'),$bytes)
    [IO.File]::WriteAllBytes((Join-Path $out 'paxomcore-update.sig'),$sig)
    & (Join-Path $PSScriptRoot 'verify-release.ps1') -Directory $out
    Write-Output $out
} finally { $rsa.Dispose() }
