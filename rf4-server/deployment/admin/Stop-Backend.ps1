#requires -RunAsAdministrator
param([string]$InstallRoot = 'C:\RF4Remote')
$ErrorActionPreference = 'Stop'
try {
    $root = [IO.Path]::GetFullPath($InstallRoot).TrimEnd('\')
    $python = Join-Path $root 'python\python.exe'
    $wrapper = Join-Path $root 'Start-Backend.ps1'
    if (-not (Test-Path -LiteralPath $python -PathType Leaf) -or
        -not (Test-Path -LiteralPath $wrapper -PathType Leaf)) { throw 'Existing backend installation was not found.' }
    $task = Get-ScheduledTask -TaskName 'RF4LearningBackend' -TaskPath '\'
    $actions = @($task.Actions)
    $expectedArguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $wrapper + '"'
    if ($actions.Count -ne 1 -or $actions[0].Arguments -cne $expectedArguments -or
        [IO.Path]::GetFileName($actions[0].Execute) -ine 'powershell.exe') {
        throw 'Scheduled task differs from this deployment. Nothing stopped.'
    }
    $argumentPattern = '^\s*"?' + [regex]::Escape($python) + '"?\s+-X\s+utf8\s+-u\s+run_server\.py\s+--host\s+127\.0\.0\.1\s+--http-port\s+18443\s+--realtime-port\s+19341\s+--deny-local-debug\s+--enable-registration(?:\s+--admin-port\s+18765)?\s*$'
    function Get-VerifiedBackend {
        $all = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'")
        $candidates = @($all | Where-Object { $_.ExecutablePath -ieq $python })
        $verified = @()
        foreach ($process in $candidates) {
            if ($process.CommandLine -match 'run_server\.py') {
                if ($process.CommandLine -notmatch $argumentPattern) { throw 'Backend arguments differ. Nothing stopped.' }
                $verified += $process
            }
        }
        return $verified
    }
    $processes = @(Get-VerifiedBackend)
    $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object { $_.LocalPort -in @(18443,19341,18765) })
    foreach ($listener in $listeners) {
        if ($listener.OwningProcess -notin @($processes | ForEach-Object { $_.ProcessId })) {
            throw 'A backend port belongs to an unverified process. Nothing stopped.'
        }
    }
    Write-Host ('Verified backend processes: ' + $processes.Count + '. Stopping the existing task and its verified child.')
    Stop-ScheduledTask -TaskName 'RF4LearningBackend' -TaskPath '\'
    foreach ($previous in $processes) {
        $current = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $previous.ProcessId)
        if ($null -eq $current) { continue }
        if ($current.ExecutablePath -ine $python -or $current.CreationDate -ne $previous.CreationDate -or
            $current.CommandLine -notmatch $argumentPattern) { throw 'Process identity changed. No unrelated process stopped.' }
        Stop-Process -Id $current.ProcessId -Force -ErrorAction Stop
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(10)
    do {
        $remaining = @(Get-VerifiedBackend)
        $listeners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object { $_.LocalPort -in @(18443,19341,18765) })
        if (-not $remaining.Count -and -not $listeners.Count) { break }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    if ($remaining.Count -or $listeners.Count) { throw 'Backend is not fully stopped. Do not install yet.' }
    Write-Host 'SUCCESS: backend task and child process stopped; game and admin listeners are absent.'
    Write-Host 'TLS gateway and account data were not changed. Continue with 01-Check-Install.cmd then 02-Install-Admin.cmd.'
    exit 0
} catch {
    Write-Host ('FAILED: ' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
