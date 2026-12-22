<#
  Prepara um candidato a broadcaster (Windows 10/11) para acesso SSH:
    1. instala o OpenSSH Server (recurso do Windows; se falhar, o MSI oficial do GitHub);
    2. deixa o sshd automatico, rodando, com a porta liberada no firewall;
    3. cria (ou atualiza a senha de) o usuario local tieres-pgt, no grupo
       Administradores, com senha que nao expira.

  Administradores entram pelo SSH com token elevado, entao o tieres-pgt pode
  parar/desativar servicos (sc.exe stop/config, Stop-Service, Set-Service).

  Uso (o script pede elevacao sozinho):
    powershell -NoProfile -ExecutionPolicy Bypass -File preparar-broadcaster-ssh.ps1
    ... -Usuario outro -Porta 2222
  A senha e pedida no console (nunca vai para a linha de comando).
#>
param(
    [string]$Usuario = 'tieres-pgt',
    [int]$Porta = 22,
    [switch]$SemPausa
)

$ErrorActionPreference = 'Stop'

function Write-Passo($texto) { Write-Host ''; Write-Host "==> $texto" -ForegroundColor Cyan }
function Write-Ok($texto)    { Write-Host "    OK: $texto" -ForegroundColor Green }
function Write-Aviso($texto) { Write-Host "    AVISO: $texto" -ForegroundColor Yellow }

function Wait-Sair {
    if (-not $SemPausa) { Write-Host ''; [void](Read-Host 'Enter para sair') }
}

# --- elevacao -----------------------------------------------------------------
$identidade = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal  = New-Object Security.Principal.WindowsPrincipal($identidade)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host 'Pedindo elevacao (UAC)...'
    $argumentos = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', "`"$PSCommandPath`"",
                    '-Usuario', $Usuario, '-Porta', $Porta)
    if ($SemPausa) { $argumentos += '-SemPausa' }
    Start-Process powershell.exe -Verb RunAs -ArgumentList $argumentos
    exit
}

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

    $so = Get-CimInstance Win32_OperatingSystem
    Write-Host "Maquina: $env:COMPUTERNAME  |  $($so.Caption) build $($so.BuildNumber)"

    # --- 1. OpenSSH Server ----------------------------------------------------
    Write-Passo 'Instalando o OpenSSH Server'
    $sshdExe = Join-Path $env:WINDIR 'System32\OpenSSH\sshd.exe'
    $servico = Get-Service sshd -ErrorAction SilentlyContinue

    if ($servico) {
        Write-Ok 'servico sshd ja existe'
    } else {
        $instalado = $false
        if ([int]$so.BuildNumber -ge 17763) {
            try {
                $cap = Get-WindowsCapability -Online -Name 'OpenSSH.Server*' | Select-Object -First 1
                if ($cap.State -ne 'Installed') {
                    Write-Host "    Add-WindowsCapability $($cap.Name) (pode levar alguns minutos)..."
                    Add-WindowsCapability -Online -Name $cap.Name | Out-Null
                }
                $instalado = [bool](Get-Service sshd -ErrorAction SilentlyContinue)
                if ($instalado) { Write-Ok "recurso do Windows $($cap.Name)" }
            } catch {
                Write-Aviso "recurso do Windows falhou: $($_.Exception.Message)"
            }
        }

        if (-not $instalado) {
            Write-Host '    Baixando o MSI oficial (PowerShell/Win32-OpenSSH)...'
            $rel = Invoke-RestMethod -UseBasicParsing -Headers @{ 'User-Agent' = 'broadcaster-setup' } `
                       -Uri 'https://api.github.com/repos/PowerShell/Win32-OpenSSH/releases/latest'
            $asset = $rel.assets | Where-Object { $_.name -match '^OpenSSH-Win64-v.*\.msi$' } | Select-Object -First 1
            if (-not $asset) { throw 'MSI do OpenSSH nao encontrado na release mais recente.' }
            $msi = Join-Path $env:TEMP $asset.name
            Invoke-WebRequest -UseBasicParsing -Uri $asset.browser_download_url -OutFile $msi
            $p = Start-Process msiexec.exe -ArgumentList @('/i', "`"$msi`"", '/qn', '/norestart') -Wait -PassThru
            if ($p.ExitCode -notin 0, 3010) { throw "msiexec saiu com codigo $($p.ExitCode)" }
            $sshdExe = Join-Path $env:ProgramFiles 'OpenSSH\sshd.exe'
            if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) { throw 'MSI instalado mas o servico sshd nao apareceu.' }
            Write-Ok "MSI $($asset.name)"
        }
    }

    # --- 2. servico, porta e firewall ------------------------------------------
    Write-Passo 'Configurando o servico sshd'
    Set-Service sshd -StartupType Automatic
    Start-Service sshd          # a primeira partida gera C:\ProgramData\ssh\sshd_config e as chaves do host
    Write-Ok 'sshd automatico e rodando'

    $cfg = Join-Path $env:ProgramData 'ssh\sshd_config'
    if ($Porta -ne 22) {
        $linhas = Get-Content $cfg
        $linhas = $linhas | Where-Object { $_ -notmatch '^\s*#?\s*Port\s+\d+' }
        $linhas = @("Port $Porta") + $linhas
        Set-Content -Path $cfg -Value $linhas -Encoding ASCII
        Restart-Service sshd
        Write-Ok "porta $Porta em $cfg"
    }

    Write-Passo 'Liberando a porta no firewall'
    $nomeRegra = "OpenSSH-Server-In-TCP-$Porta"
    Get-NetFirewallRule -Name $nomeRegra -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -Name $nomeRegra -DisplayName "OpenSSH Server (sshd) TCP $Porta" `
        -Enabled True -Direction Inbound -Protocol TCP -LocalPort $Porta -Action Allow -Profile Any | Out-Null
    Write-Ok "regra $nomeRegra (todos os perfis de rede)"

    # --- 3. usuario -----------------------------------------------------------
    Write-Passo "Criando o usuario $Usuario"
    do {
        $senha1 = Read-Host "Senha para $Usuario" -AsSecureString
        $senha2 = Read-Host 'Confirme a senha' -AsSecureString
        $t1 = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($senha1))
        $t2 = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($senha2))
        $iguais = ($t1 -ceq $t2) -and $t1.Length -gt 0
        if (-not $iguais) { Write-Aviso 'senhas vazias ou diferentes, de novo' }
    } until ($iguais)
    $t1 = $null; $t2 = $null

    $conta = Get-LocalUser -Name $Usuario -ErrorAction SilentlyContinue
    if ($conta) {
        $conta | Set-LocalUser -Password $senha1 -PasswordNeverExpires $true
        $conta | Enable-LocalUser
        Write-Ok 'usuario ja existia: senha atualizada e conta habilitada'
    } else {
        New-LocalUser -Name $Usuario -Password $senha1 -FullName $Usuario `
            -Description 'Acesso SSH do broadcaster' -PasswordNeverExpires -AccountNeverExpires | Out-Null
        Write-Ok 'usuario criado (senha nunca expira)'
    }

    # Grupo Administradores pelo SID (o nome muda conforme o idioma do Windows).
    $sidAdmins  = New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544')
    $grupoAdmin = $sidAdmins.Translate([Security.Principal.NTAccount]).Value.Split('\')[-1]
    $membro = Get-LocalGroupMember -SID 'S-1-5-32-544' -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -like "*\$Usuario" }
    if ($membro) {
        Write-Ok "ja esta em $grupoAdmin"
    } else {
        try {
            Add-LocalGroupMember -SID 'S-1-5-32-544' -Member $Usuario
        } catch {
            # Add-LocalGroupMember falha quando o grupo tem SIDs orfaos; net.exe nao.
            & net.exe localgroup "$grupoAdmin" "$Usuario" /add | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "nao consegui colocar $Usuario em $grupoAdmin" }
        }
        Write-Ok "adicionado a $grupoAdmin (pode parar/desativar servicos)"
    }

    # --- resumo ---------------------------------------------------------------
    Write-Passo 'Pronto'
    $svc = Get-Service sshd
    Write-Host "    sshd: $($svc.Status) / $($svc.StartType)"
    $escuta = Get-NetTCPConnection -State Listen -LocalPort $Porta -ErrorAction SilentlyContinue
    if ($escuta) { Write-Ok "escutando na porta $Porta" } else { Write-Aviso "nada escutando na porta $Porta ainda" }

    $ips = Get-NetIPAddress -AddressFamily IPv4 |
           Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
           Select-Object -ExpandProperty IPAddress
    Write-Host ''
    Write-Host '    Teste de outra maquina da rede:' -ForegroundColor White
    foreach ($ip in $ips) {
        if ($Porta -eq 22) { Write-Host "      ssh $Usuario@$ip" } else { Write-Host "      ssh -p $Porta $Usuario@$ip" }
    }
    Write-Host '    Dentro da sessao, por exemplo:  sc.exe stop wuauserv  /  sc.exe config wuauserv start= disabled'
    Write-Host '    Para login por chave: como e administrador, a chave publica vai em'
    Write-Host "      $env:ProgramData\ssh\administrators_authorized_keys (nao em ~\.ssh\authorized_keys)"
}
catch {
    Write-Host ''
    Write-Host "ERRO: $($_.Exception.Message)" -ForegroundColor Red
    Wait-Sair
    exit 1
}

Wait-Sair
