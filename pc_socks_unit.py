from pathlib import Path

p = Path('/etc/systemd/system/pc-socks.service')
p.write_text('''[Unit]
Description=SOCKS proxy via HOME-PC (SSH reverse tunnel)
After=network.target phone-socks.service

[Service]
Type=simple
ExecStartPre=/bin/sh -c "until ss -ln | grep -q :40023; do sleep 5; done"
ExecStart=/usr/bin/ssh -N -D 127.0.0.1:1081 -p 40023 -o BatchMode=yes -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 torsed@127.0.0.1
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
''')
print('unit written')
