#!/usr/bin/env bash
# Step 2: the agent can't reach the page (on any address), or your tailnet.
# It can still reach the internet (the AIs' own services, the web) and Try's port 8766.
#   sudo bash .branch/system/2-firewall.sh
. "$(dirname "$0")/common.sh"; need_root
command -v nft >/dev/null || apt-get install -y nftables

install -d -m 755 /etc/branches
cat > /etc/branches/firewall.nft <<RULES
# Loaded at boot by branches-firewall.service. Only the agent user's own connections are filtered.
table inet branches
delete table inet branches
table inet branches {
  chain out {
    type filter hook output priority 0; policy accept;
    # name lookups, wherever this laptop sends them
    meta skuid "$AGENT" udp dport 53 accept
    meta skuid "$AGENT" tcp dport 53 accept
    # the page (8765), and the address tailscale serve answers on (80, 443): a connection from the laptop
    # to its own Tailscale address arrives as you, so the agent mustn't make one
    meta skuid "$AGENT" ip daddr 127.0.0.0/8 tcp dport { 80, 443, 8765, 8080 } reject with tcp reset
    meta skuid "$AGENT" ip6 daddr ::1 tcp dport { 80, 443, 8765, 8080 } reject with tcp reset
    # your tailnet: this laptop's Tailscale address, your phone and tablet
    meta skuid "$AGENT" ip daddr 100.64.0.0/10 reject
    meta skuid "$AGENT" ip6 daddr fd7a:115c:a1e0::/48 reject
    # the home network: the router, other devices
    meta skuid "$AGENT" ip daddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 } reject
  }
}
RULES
nft -c -f /etc/branches/firewall.nft

cat > /etc/systemd/system/branches-firewall.service <<UNIT
[Unit]
Description=Branches: keep the agent user off the page and the tailnet
Before=network-pre.target
Wants=network-pre.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/branches/firewall.nft
ExecStop=/usr/sbin/nft delete table inet branches

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now branches-firewall.service
nft list table inet branches
echo; echo "Done. Next: put the GitHub token in place (README, step 3), then: sudo bash $HERE/3-cutover.sh"
