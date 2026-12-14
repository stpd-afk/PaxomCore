param([Parameter(Mandatory=$true)][string]$Directory)
$ErrorActionPreference='Stop'
$channel=Get-Content (Join-Path $PSScriptRoot 'channel.json') -Encoding UTF8 -Raw|ConvertFrom-Json
$folder=(Resolve-Path -LiteralPath $Directory).Path
$config=[IO.File]::ReadAllBytes((Join-Path $folder 'paxomcore-update.json'))
$sig=[IO.File]::ReadAllBytes((Join-Path $folder 'paxomcore-update.sig'))
if ($config.Length -gt 4096 -or $sig.Length -ne 384) { throw 'Invalid metadata length.' }
$rsa=New-Object Security.Cryptography.RSACryptoServiceProvider
$rsa.PersistKeyInCsp=$false
try {
    $rsa.FromXmlString($channel.publicKey)
    if ($rsa.KeySize -ne 3072 -or !$rsa.VerifyData($config,[Security.Cryptography.CryptoConfig]::MapNameToOID('SHA256'),$sig)) {
        throw 'Release signature verification failed.'
    }
} finally { $rsa.Dispose() }
$release=[Text.Encoding]::UTF8.GetString($config)|ConvertFrom-Json
if ($release.repository -cne $channel.repository -or $release.version -cne $channel.version -or
    $release.sequence -ne $channel.sequence -or $release.asset -cne 'PaxomCore-Setup.exe' -or
    $release.bytes -lt 1 -or $release.bytes -gt 300MB) { throw 'Unexpected release metadata.' }
$exe=Join-Path $folder 'PaxomCore-Setup.exe'
if ((Get-Item -LiteralPath $exe).Length -ne $release.bytes -or
    (Get-FileHash -LiteralPath $exe -Algorithm SHA256).Hash.ToLowerInvariant() -cne $release.sha256 -or
    (Get-Item -LiteralPath $exe).VersionInfo.ProductVersion -cne $release.version) { throw 'Installer does not match manifest.' }
Write-Output ("Verified {0} v{1} ({2}): {3}" -f $release.repository,$release.version,$release.sequence,$release.sha256)
