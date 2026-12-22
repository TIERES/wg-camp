<#
  Deixa um broadcaster (Windows 10/11) enxuto para transmitir sem ninguem na tela:
    - desliga o Windows Update de vez (servicos, servicos protegidos, tarefas agendadas e politicas);
    - desativa servicos que um broadcaster nao usa (telemetria, indexacao, Xbox, impressao...);
    - poe C:\broadcaster nas exclusoes do Windows Defender;
    - rede atual como Privada.
  Nao mexe em rede/Wi-Fi, SSH, firewall, Defender, Agendador de Tarefas, audio nem horario.

  Rode como Administrador (tambem por SSH). Parte do que precisa e protegida ate de
  Administradores (WaaSMedicSvc, tarefas do UpdateOrchestrator), entao o script se roda de novo
  como SYSTEM por uma tarefa agendada de uma vez so e mostra o log.

  O estado anterior de cada servico vai para C:\broadcaster\logs\servicos-antes-<data>.csv.
  Para desfazer:  otimizar-windows-broadcaster.ps1 -Desfazer <csv>
  (o Windows Update tambem volta: as politicas e as tarefas sao religadas).
#>
param(
    [string]$Desfazer,
    [string]$Pasta = 'C:\broadcaster',
    [switch]$ComoSystem,
    [string]$Log
)
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

$souSystem = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value -eq 'S-1-5-18'
if (-not $souSystem) {
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) { throw 'Rode como Administrador.' }
    New-Item -ItemType Directory -Force (Join-Path $Pasta 'logs') | Out-Null
    $log = Join-Path $Pasta ("logs\otimizar-windows-{0:yyyyMMdd-HHmmss}.log" -f (Get-Date))
    $tarefa = 'WE Camp - otimizar Windows (uma vez)'
    $arg = "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -ComoSystem -Pasta `"$Pasta`" -Log `"$log`""
    if ($Desfazer) { $arg += " -Desfazer `"$((Resolve-Path $Desfazer).Path)`"" }
    $acao = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $arg
    $quem = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName $tarefa -Action $acao -Principal $quem -Force | Out-Null
    Start-ScheduledTask -TaskName $tarefa
    Start-Sleep 3
    while ((Get-ScheduledTask -TaskName $tarefa).State -eq 'Running') { Start-Sleep 2 }
    Unregister-ScheduledTask -TaskName $tarefa -Confirm:$false
    if (Test-Path $log) { Get-Content $log } else { Write-Host "sem log em $log" }
    return
}
if ($Log) { Start-Transcript -Path $Log -Force | Out-Null }

function Set-Inicio([string]$nome, [int]$start) {
    # 2 automatico, 3 manual, 4 desativado. Pelo registro: funciona tambem nos protegidos (como SYSTEM).
    $chave = "HKLM:\SYSTEM\CurrentControlSet\Services\$nome"
    if (-not (Test-Path $chave)) { return }
    Set-ItemProperty $chave -Name Start -Value $start -Type DWord
    if ($start -eq 4) {
        Remove-ItemProperty $chave -Name DelayedAutostart -ErrorAction SilentlyContinue
        & sc.exe failure $nome reset= 0 actions= "" | Out-Null       # o Windows nao o reabre depois de parado
        Stop-Service $nome -Force -ErrorAction SilentlyContinue
    }
}

$tarefasUpdate = '\Microsoft\Windows\WindowsUpdate\', '\Microsoft\Windows\UpdateOrchestrator\',
                 '\Microsoft\Windows\WaaSMedic\', '\Microsoft\Windows\InstallService\'
$politicaWU = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'

# --- desfazer ------------------------------------------------------------------
if ($Desfazer) {
    foreach ($l in Import-Csv $Desfazer) {
        Set-Inicio $l.Nome ([int]$l.Start)
        if ($l.DelayedAutostart -eq '1') {
            Set-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\$($l.Nome)" -Name DelayedAutostart -Value 1 -Type DWord
        }
        "  $($l.Nome): Start=$($l.Start)"
    }
    Remove-Item $politicaWU -Recurse -Force -ErrorAction SilentlyContinue
    foreach ($c in $tarefasUpdate) { Get-ScheduledTask -TaskPath $c -ErrorAction SilentlyContinue | Enable-ScheduledTask | Out-Null }
    'Desfeito. Reinicie o Windows para os servicos voltarem ao normal.'
    return
}

# --- servicos ------------------------------------------------------------------
$atualizacao = 'wuauserv', 'UsoSvc', 'WaaSMedicSvc', 'DoSvc', 'BITS', 'InstallService'
$desnecessarios = @(
    'DiagTrack', 'dmwappushservice', 'diagnosticshub.standardcollector.service', # telemetria
    'DPS', 'WdiServiceHost', 'WdiSystemHost', 'WerSvc', 'PcaSvc',                # diagnostico, relatorio de erros
    'SysMain', 'WSearch',                                                        # pre-carga e indexacao (disco)
    'XblAuthManager', 'XblGameSave', 'XboxNetApiSvc', 'XboxGipSvc',              # Xbox
    'MapsBroker', 'lfsvc', 'RetailDemo', 'wisvc', 'WalletService', 'SEMgrSvc',
    'PhoneSvc', 'icssvc', 'TrkWks', 'Spooler', 'PrintNotify', 'Fax',
    'RemoteRegistry', 'WMPNetworkSvc', 'SharedAccess', 'stisvc', 'WbioSrvc'
)
$todos = $atualizacao + $desnecessarios

$csv = Join-Path $Pasta ("logs\servicos-antes-{0:yyyyMMdd-HHmmss}.csv" -f (Get-Date))
$antes = foreach ($n in $todos) {
    $p = Get-ItemProperty "HKLM:\SYSTEM\CurrentControlSet\Services\$n" -ErrorAction SilentlyContinue
    if ($p -and $null -ne $p.Start) { [pscustomobject]@{ Nome = $n; Start = $p.Start; DelayedAutostart = $p.DelayedAutostart } }
}
$antes | Export-Csv -NoTypeInformation -Path $csv
"Estado anterior: $csv"

'== Windows Update'
foreach ($n in $atualizacao) { Set-Inicio $n 4 }
New-Item "$politicaWU\AU" -Force | Out-Null
Set-ItemProperty "$politicaWU\AU" -Name NoAutoUpdate -Value 1 -Type DWord
Set-ItemProperty "$politicaWU\AU" -Name AUOptions -Value 1 -Type DWord
Set-ItemProperty $politicaWU -Name DoNotConnectToWindowsUpdateInternetLocations -Value 1 -Type DWord
Set-ItemProperty $politicaWU -Name DisableOSUpgrade -Value 1 -Type DWord
Set-ItemProperty $politicaWU -Name ExcludeWUDriversInQualityUpdate -Value 1 -Type DWord
foreach ($c in $tarefasUpdate) {
    Get-ScheduledTask -TaskPath $c -ErrorAction SilentlyContinue | ForEach-Object {
        $_ | Disable-ScheduledTask -ErrorAction SilentlyContinue | Out-Null
        "  tarefa desativada: $($_.TaskPath)$($_.TaskName)"
    }
}
# Assistentes de atualizacao que reinstalam o Windows Update por fora.
foreach ($exe in "$env:SystemDrive\Windows10Upgrade\Windows10UpgraderApp.exe", "$env:ProgramFiles\rempl\remsh.exe") {
    if (Test-Path $exe) { Get-Process | Where-Object { $_.Path -eq $exe } | Stop-Process -Force; "  achei $exe (parado)" }
}
Get-ScheduledTask -TaskPath '\Microsoft\Windows\rempl\' -ErrorAction SilentlyContinue | Disable-ScheduledTask | Out-Null

'== Servicos desnecessarios'
foreach ($n in $desnecessarios) { Set-Inicio $n 4 }

foreach ($n in $todos) {
    $s = Get-Service $n -ErrorAction SilentlyContinue
    if ($s) { "  {0,-45} {1,-8} {2}" -f "$n ($($s.DisplayName))".Substring(0, [Math]::Min(45, "$n ($($s.DisplayName))".Length)), $s.Status, $s.StartType }
}

'== Windows Defender'
Add-MpPreference -ExclusionPath $Pasta
Add-MpPreference -ExclusionProcess (Join-Path $Pasta 'retroarch.exe'), (Join-Path $Pasta 'ffmpeg\ffmpeg.exe')
"  exclusoes: $((Get-MpPreference).ExclusionPath -join '; ')"
"  processos: $((Get-MpPreference).ExclusionProcess -join '; ')"

'== Rede'
Get-NetConnectionProfile | Where-Object NetworkCategory -ne 'DomainAuthenticated' | ForEach-Object {
    Set-NetConnectionProfile -InterfaceIndex $_.InterfaceIndex -NetworkCategory Private
    "  $($_.Name): Privada"
}

'Pronto. Reinicie para confirmar que nada volta sozinho.'
