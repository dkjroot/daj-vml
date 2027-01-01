# Run from the unpacked kit, or copy this script with the apps to the target.
param([switch]$AppsOnly, [switch]$Gpu)
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$originalPath = $env:PATH
function Invoke-Checked([string]$Program, [string[]]$Arguments, [string]$Expected = '') {
    $actual = & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program $Arguments failed ($LASTEXITCODE)" }
    if ($Expected -and "$actual" -ne $Expected) { throw "$Program gave $actual, expected $Expected" }
}
function Confirm-Rejection([string]$Program, [string[]]$Arguments, [string]$Reason) {
    $ErrorActionPreference = 'Continue'
    $diagnostic = & $Program @Arguments 2>&1
    if ($LASTEXITCODE -eq 0 -or "$diagnostic" -notmatch $Reason) {
        throw "Expected $Reason from $Program $Arguments, got $diagnostic"
    }
}
try {
    $apps = $PSScriptRoot
    if (!$AppsOnly) {
        $env:PATH = $PSScriptRoot
        $src = Join-Path $PSScriptRoot 'samples'
        $work = Join-Path $PSScriptRoot ('check-' + [guid]::NewGuid())
        $apps = Join-Path $work 'apps'
        $tools = Join-Path $work 'tools'
        New-Item -ItemType Directory -Path $tools, $apps | Out-Null
        Copy-Item -Path "$PSScriptRoot\*.dll", "$PSScriptRoot\*.bin", "$PSScriptRoot\daj.exe" -Destination $tools
        $compiler = Join-Path $PSScriptRoot 'compiler\sh_vc_smt.daj'
        $seed = Join-Path $PSScriptRoot 'stage2.wasm'
        Invoke-Checked "$PSScriptRoot\daj.exe" @('bootstrap',$compiler,'--out',"$tools\stage2.wasm")
        $daj = Join-Path $tools 'daj.exe'
        $env:PATH = $tools
        Invoke-Checked $daj @('bootstrap',$compiler,'--out',"$work\next.wasm")
        if (((Get-FileHash -LiteralPath $seed,"$tools\stage2.wasm","$work\next.wasm").Hash | Sort-Object -Unique | Measure-Object).Count -ne 1) {
            throw 'compiler fixed point mismatch'
        }
        Invoke-Checked $daj @('fmt',"$src\advance.daj") ((Get-Content "$src\advance.daj") -join ' ')
        Invoke-Checked $daj @('test',"$src\advance.daj") '2 examples passed'
        Invoke-Checked $daj @('check',"$src\rows.daj")
        Invoke-Checked $daj @('prove',"$src\checked_steps.daj")
        Invoke-Checked $daj @('prove',"$src\parity.daj",'--stack-frames','101')
        Confirm-Rejection $daj @('prove',"$src\parity.daj",'--stack-frames','100') 'STACK'
        [IO.File]::WriteAllText("$work\bad.daj", "fn broken(")
        Confirm-Rejection $daj @('check',"$work\bad.daj") 'syntax_err'
        [IO.File]::WriteAllText("$work\large.daj", '#' + ('x' * 530000) + [char]10 + [IO.File]::ReadAllText("$src\filled.daj"))
        Invoke-Checked $daj @('run',"$work\large.daj",'--entry','filled','42') '42'
        Invoke-Checked $daj @('build',"$src\advance.daj",'--separate','--entry','advance','--exe',"$apps\advance.exe")
        Invoke-Checked $daj @('build',"$src\gcd_u32.daj",'--entry','gcd_u32','--exe',"$apps\gcd.exe")
        Invoke-Checked $daj @('prove',"$src\stdlib\http1_write.daj")
        Invoke-Checked $daj @('package',"$src\http_body.daj",'--entry','request_body','--exe',"$apps\http-body.exe")
        Invoke-Checked $daj @('package',"$src\echo.daj",'--entry','echo','--exe',"$apps\echo.exe")
        Copy-Item -Path "$PSScriptRoot\*wasmtime*.dll",$PSCommandPath -Destination $apps
        if (Test-Path "$tools\daj-gpu.bin") {
            Invoke-Checked $daj @('kernel',"$src\average.daj",'--exe',"$apps\average.exe")
            Copy-Item -Path "$tools\*wgpu_native*.dll" -Destination $apps
        }
    }
    $env:PATH = $apps
    Invoke-Checked "$apps\advance.exe" @('98') '100'
    Invoke-Checked "$apps\gcd.exe" @('72','24') '24'
    $data = Join-Path $apps ('test-' + [guid]::NewGuid())
    New-Item -ItemType Directory -Path "$data\input","$data\output" | Out-Null
    [IO.File]::WriteAllBytes("$data\input\a", [byte[]](0,1,255))
    $filter = @('--jail-dir',$data,'--read','input/a','--write')
    Confirm-Rejection "$apps\echo.exe" ($filter + 'input/b') 'outside granted'
    Invoke-Checked "$apps\echo.exe" ($filter + 'output/b')
    if ((Get-FileHash "$data\input\a").Hash -ne (Get-FileHash "$data\output\b").Hash) { throw 'file mismatch' }
    $request = "POST / HTTP/1.1`r`nHost: local`r`nTransfer-Encoding: chunked`r`n`r`n2`r`nHi`r`n0`r`n`r`n"
    [IO.File]::WriteAllText("$data\input\request", $request)
    Invoke-Checked "$apps\http-body.exe" @('--jail-dir',$data,'--read','input/request','--write','output/result')
    if ([IO.File]::ReadAllText("$data\output\result") -cne '+Hi') { throw 'HTTP body mismatch' }
    Write-Output "Passed CPU and file tests in $apps"
    if ($Gpu) {
        Invoke-Checked "$apps\average.exe" @('4294967295','4294967295','0','3') '4294967295 1'
        Write-Output "Passed hardware WebGPU and Wasm comparison"
    }
} finally {
    $env:PATH = $originalPath
}
