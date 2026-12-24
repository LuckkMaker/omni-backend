# Sign and install omni_dfu with a self-signed test certificate.
# Run from an elevated PowerShell in this directory.
param(
    [switch]$Install
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$out = Join-Path $root 'out'
$sys = Join-Path $out 'omni_dfu.sys'
$cat = Join-Path $out 'omni_dfu.cat'
$inf = Join-Path $out 'omni_dfu.inf'
$subject = 'CN=OMNI DFU Test'

if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script from an elevated (Administrator) PowerShell.'
}
if (-not (Test-Path $sys) -or -not (Test-Path $cat) -or -not (Test-Path $inf)) {
    throw "Missing build outputs in $out; run build.ps1 and Inf2Cat first."
}

$signtool = Get-ChildItem 'C:\Program Files (x86)\Windows Kits\10\bin' -Recurse -File -Filter 'signtool.exe' |
    Where-Object { $_.FullName -match '\\x64\\' } | Sort-Object FullName -Descending | Select-Object -First 1
if (-not $signtool) { throw 'signtool.exe not found' }

$cert = Get-ChildItem Cert:\LocalMachine\My | Where-Object { $_.Subject -eq $subject } | Select-Object -First 1
if (-not $cert) {
    $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject $subject `
        -CertStoreLocation Cert:\LocalMachine\My -NotAfter (Get-Date).AddYears(3)
}
$cerPath = Join-Path $env:TEMP 'omni-dfu-test.cer'
Export-Certificate -Cert $cert -FilePath $cerPath | Out-Null
Import-Certificate -FilePath $cerPath -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
Import-Certificate -FilePath $cerPath -CertStoreLocation Cert:\LocalMachine\TrustedPublisher | Out-Null
Remove-Item $cerPath -Force -ErrorAction SilentlyContinue

foreach ($file in @($sys, $cat)) {
    & $signtool.FullName sign /fd sha256 /a /sha1 $cert.Thumbprint $file
    if ($LASTEXITCODE -ne 0) { throw "signtool failed for $file" }
}
Write-Host "Signed with $($cert.Thumbprint)"

if ($Install) {
    & pnputil.exe /add-driver $inf /install
    if ($LASTEXITCODE -ne 0) { throw 'pnputil /add-driver failed' }
    Write-Host 'Driver installed. Plug the board and check Device Manager.'
}
