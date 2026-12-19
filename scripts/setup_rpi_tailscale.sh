#!/usr/bin/env bash
set -euo pipefail

# Configura Raspberry Pi Zero 2 W como Subnet Router de Tailscale
# para administrar remotamente los porteros Hikvision KD9203 en la red de Claro.
# Uso:
#   curl -fsSL https://raw.githubusercontent.com/navaliente/portero-ip-vps/main/scripts/setup_rpi_tailscale.sh | sudo bash
# Opcional:
#   SUBNET_ROUTES="192.168.1.186/32,192.168.1.189/32" ...

SUBNET_ROUTES="${SUBNET_ROUTES:-192.168.1.0/24}"

echo "=== 1. Activando IP Forwarding ==="
cat > /etc/sysctl.d/99-tailscale.conf << 'EOF'
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
EOF
sysctl -p /etc/sysctl.d/99-tailscale.conf

echo "=== 2. Desactivando ahorro de energía Wi-Fi (estabilidad 24/7) ==="
cat > /etc/systemd/system/wifi-powersave-off.service << 'EOF'
[Unit]
Description=Desactivar ahorro de energia Wi-Fi en Raspberry Pi Zero 2 W
After=network-online.target

[Service]
Type=oneshot
ExecStart=/sbin/iw dev wlan0 set power_save off

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now wifi-powersave-off.service || true

echo "=== 3. Instalando arp-scan (para ubicar porteros DHCP por MAC) ==="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq arp-scan curl >/dev/null

echo "=== 4. Instalando Tailscale ==="
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
systemctl enable --now tailscaled

echo "=== 5. Levantando Tailscale Subnet Router (${SUBNET_ROUTES}) ==="
echo "Abrí el enlace que aparezca abajo para autorizar este equipo en tu cuenta Tailscale."
echo "Luego en https://login.tailscale.com/admin/machines:"
echo "  1) Edit route settings -> aprobar ${SUBNET_ROUTES}"
echo "  2) Disable key expiry"
tailscale up --advertise-routes="${SUBNET_ROUTES}" --ssh
