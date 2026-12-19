[CmdletBinding()]
param(
    [ValidateSet('Debug', 'Release')]
    [string]$Configuration = 'Release'
)

$ErrorActionPreference = 'Stop'
function Invoke-DesktopCheck([string]$Program, [string[]]$Arguments) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Program $Arguments exited with $LASTEXITCODE"
    }
}

$savedPath = $env:Path
Push-Location (Split-Path -Parent $PSScriptRoot)
try {
    if (!(Get-Command cmake -ErrorAction SilentlyContinue)) {
        $locator = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
        $cmake = & $locator -version '[17,18)' -products '*' -find 'Common7\IDE\CommonExtensions\Microsoft\CMake\CMake\bin\cmake.exe' |
            Select-Object -First 1
        if (!$cmake) { throw 'Install CMake or Visual Studio C++ CMake tools.' }
        $env:Path = (Split-Path -Parent $cmake) + ';' + $env:Path
    }
    Invoke-DesktopCheck uv @('run', '--no-sync', 'pytest', '-q',
        'tests/test_wire_fixtures.py', 'tests/test_gui_output.py', 'tests/test_gui_api_service.py',
        'tests/test_tsf_ipc_protocol.py', 'tests/test_tsf_ipc_bridge.py',
        'tests/test_tsf_registration_workflow.py', 'tests/test_tsf_windows_pipe.py')
    $extensionTests = Get-ChildItem 'integrations/vscode/test' -Filter '*.test.js' -File
    if (!$extensionTests) { throw 'VS Code companion tests are missing.' }
    Invoke-DesktopCheck node (@('--test') + $extensionTests.FullName)
    foreach ($project in 'winui/CapsWriter.Diagnostics.Tests', 'tests/CapsWriter.WinUI.Tests') {
        Invoke-DesktopCheck dotnet @('test', $project, '-c', $Configuration)
    }
    Invoke-DesktopCheck dotnet @('build', 'winui/FeedbackSound.Smoke', '-c', $Configuration)
    Invoke-DesktopCheck dotnet @('build', 'winui/CapsWriter.WinUI', '-c', $Configuration)
    Set-Location native/tsf_speech_tip
    foreach ($arch in 'x64', 'x86') {
        Invoke-DesktopCheck cmake @('--preset', "vs2022-$arch")
        Invoke-DesktopCheck cmake @('--build', '--preset', "$arch-$($Configuration.ToLowerInvariant())", '--parallel', '4')
        Invoke-DesktopCheck ctest @('--test-dir', "build-$arch", '-C', $Configuration,
            '--output-on-failure', '--no-tests=error', '--timeout', '30')
    }
} finally {
    $env:Path = $savedPath
    Pop-Location
}
