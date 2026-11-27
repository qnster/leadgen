# Деплой лидогенератора на сервер Ubuntu одной командой (из папки проекта):
#   .\scripts\deploy.ps1 -Server 1.2.3.4              (Hetzner, пользователь root)
#   .\scripts\deploy.ps1 -Server 1.2.3.4 -User ubuntu (Oracle Cloud)
# Нужно: SSH-доступ root@сервер по ключу и файл .env.production (scripts\make_prod_env.py).
# Повторный запуск = обновление: код заменяется, база и сессия Telegram сохраняются.
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$User = "root",
    [string]$Key = "$env:USERPROFILE\.ssh\id_ed25519"
)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path "$root\.env.production")) { throw "Нет .env.production — сначала: .\.venv\Scripts\python.exe scripts\make_prod_env.py admin.вашдомен.com" }

$archive = Join-Path $env:TEMP "leadgen-deploy.tgz"
Write-Host "1/4 Упаковываю проект..."
tar -czf $archive -C $root --exclude=.venv --exclude=data --exclude=__pycache__ --exclude=.env `
    --exclude=.env.production --exclude=.claude --exclude=.git .
$ssh = @("-i", $Key, "-o", "StrictHostKeyChecking=accept-new")

Write-Host "2/4 Копирую на сервер $Server..."
scp @ssh $archive "${User}@${Server}:/tmp/leadgen.tgz"
scp @ssh "$root\.env.production" "${User}@${Server}:/tmp/leadgen.env"

Write-Host "3/4 Ставлю Docker (если нет), firewall и запускаю..."
$remote = @'
set -e
if ! command -v docker >/dev/null; then curl -fsSL https://get.docker.com | sh; fi
# Oracle Cloud: в образе Ubuntu iptables режет всё, кроме SSH — открываем 80 и 443
if iptables -S INPUT 2>/dev/null | grep -q "REJECT"; then
  iptables -C INPUT -p tcp --dport 80 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 80 -j ACCEPT
  iptables -C INPUT -p tcp --dport 443 -j ACCEPT 2>/dev/null || iptables -I INPUT -p tcp --dport 443 -j ACCEPT
  command -v netfilter-persistent >/dev/null && netfilter-persistent save >/dev/null || true
fi
mkdir -p /opt/leadgen && cd /opt/leadgen
find . -mindepth 1 -maxdepth 1 ! -name .env -exec rm -rf {} +
tar -xzf /tmp/leadgen.tgz -C /opt/leadgen
mv /tmp/leadgen.env /opt/leadgen/.env && chmod 600 /opt/leadgen/.env
rm -f /tmp/leadgen.tgz
docker compose up -d --build
sleep 5
docker compose ps
'@
$setup = Join-Path $env:TEMP "leadgen-setup.sh"
[IO.File]::WriteAllText($setup, ($remote -replace "`r", ""))
scp @ssh $setup "${User}@${Server}:/tmp/leadgen-setup.sh"
# root на Hetzner, ubuntu на Oracle — во втором случае через sudo
ssh @ssh "${User}@${Server}" "sudo bash /tmp/leadgen-setup.sh && rm -f /tmp/leadgen-setup.sh"
Remove-Item $setup -ErrorAction SilentlyContinue

Write-Host "4/4 Готово. Проверьте https://<ваш домен админки> (сертификат HTTPS появится в течение минуты)."
Remove-Item $archive -ErrorAction SilentlyContinue
