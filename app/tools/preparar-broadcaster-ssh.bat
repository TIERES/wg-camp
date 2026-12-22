@echo off
rem Instala o OpenSSH Server e cria o usuario tieres-pgt (administrador).
rem De dois cliques; o script pede elevacao (UAC) e a senha do usuario.
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0preparar-broadcaster-ssh.ps1" %*
