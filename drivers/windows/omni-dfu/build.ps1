# Build omni_dfu.sys with MSVC + WDK headers/libraries (no VS driver toolset required).
# Usage: powershell -ExecutionPolicy Bypass -File build.ps1 [-Configuration Debug|Release]

param(
    [ValidateSet('Debug', 'Release')]
    [string]$Configuration = 'Debug'
)

$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$obj = Join-Path $root 'obj'
$out = Join-Path $root 'out'
New-Item -ItemType Directory -Force -Path $obj, $out | Out-Null

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
if (Test-Path $vswhere) {
    $vs = & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
} else {
    $vs = $null
}
if (-not $vs) {
    $vs = 'C:\Program Files (x86)\Microsoft Visual Studio\2022\BuildTools'
}
$msvcRoot = Get-ChildItem (Join-Path $vs 'VC\Tools\MSVC') -Directory | Sort-Object Name -Descending | Select-Object -First 1
if (-not $msvcRoot) { throw "MSVC not found under $vs" }

$kits = 'C:\Program Files (x86)\Windows Kits\10'
$sdk = Get-ChildItem (Join-Path $kits 'Include') -Directory |
    Where-Object { $_.Name -match '^10\.0\.\d+\.0$' -and (Test-Path (Join-Path $_.FullName 'km')) } |
    Sort-Object Name -Descending | Select-Object -First 1
if (-not $sdk) { throw 'WDK headers (Include\<ver>\km) not found' }
$sdkVer = $sdk.Name

$wdfRoot = Join-Path $kits 'Include\wdf\kmdf'
$wdf = Get-Item (Join-Path $wdfRoot '1.15') -ErrorAction SilentlyContinue
if (-not $wdf) {
    $wdf = Get-ChildItem $wdfRoot -Directory | Sort-Object { [version]$_.Name } -Descending | Select-Object -First 1
}
if (-not $wdf) { throw 'WDF headers not found' }
$wdfVer = $wdf.Name

$wdfLibRoot = Join-Path $kits "Lib\wdf\kmdf\x64\$wdfVer"
if (-not (Test-Path $wdfLibRoot)) { throw "WDF libs not found: $wdfLibRoot" }

$cl = Join-Path $msvcRoot.FullName 'bin\Hostx64\x64\cl.exe'
$link = Join-Path $msvcRoot.FullName 'bin\Hostx64\x64\link.exe'
$includeFlags = @()
foreach ($dir in @(
        (Join-Path $msvcRoot.FullName 'include'),
        (Join-Path $kits "Include\$sdkVer\km"),
        (Join-Path $kits "Include\$sdkVer\shared"),
        (Join-Path $kits "Include\$sdkVer\ucrt"),
        (Join-Path $kits "Include\$sdkVer\um"),
        (Join-Path $kits "Include\wdf\kmdf\$wdfVer"))) {
    $includeFlags += "/I`"$dir`""
}
$libFlags = @(
    "/LIBPATH:`"$(Join-Path $msvcRoot.FullName 'lib\x64')`"",
    "/LIBPATH:`"$(Join-Path $kits "Lib\$sdkVer\km\x64")`"",
    "/LIBPATH:`"$(Join-Path $kits "Lib\$sdkVer\ucrt\x64")`"",
    "/LIBPATH:`"$wdfLibRoot`""
)
$defs = @('/D_AMD64_', '/DAMD64', '/DWIN64', '/D_WIN64', '/D_WIN32_WINNT=0x0A00', '/DNTDDI_VERSION=0x0A000006')
$opt = if ($Configuration -eq 'Release') { '/O2' } else { '/Od' }
$dbg = if ($Configuration -eq 'Release') { @() } else { @('/Zi') }
$objFile = Join-Path $obj 'omni_dfu.obj'
$sysFile = Join-Path $out 'omni_dfu.sys'

$clArgs = @('/nologo', '/c', '/kernel', '/GS-', '/W4', '/WX-', $opt) + $dbg + $defs + $includeFlags +
    @("/Fo:`"$objFile`"", "`"$(Join-Path $root 'omni_dfu.c')`"")
Write-Host "cl $($clArgs -join ' ')"
& $cl @clArgs
if ($LASTEXITCODE -ne 0) { throw "cl failed: $LASTEXITCODE" }

$linkArgs = @('/nologo', '/DRIVER', '/SUBSYSTEM:NATIVE', '/ENTRY:FxDriverEntry', '/NODEFAULTLIB:LIBCMT', "/OUT:$sysFile") +
    $libFlags + @("`"$objFile`"", 'ntoskrnl.lib', 'hal.lib', 'wmilib.lib', 'BufferOverflowK.lib',
                  'WdfDriverEntry.lib', 'WdfLdr.lib')
if ($Configuration -ne 'Release') {
    $linkArgs += '/DEBUG'
}
Write-Host "link $($linkArgs -join ' ')"
& $link $linkArgs
if ($LASTEXITCODE -ne 0) { throw "link failed: $LASTEXITCODE" }
Copy-Item (Join-Path $root 'omni_dfu.inf') (Join-Path $out 'omni_dfu.inf') -Force
Write-Host "Built $sysFile"
