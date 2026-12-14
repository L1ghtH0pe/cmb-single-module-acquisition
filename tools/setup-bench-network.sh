#!/usr/bin/env bash
# Make the data network survive reboots: the 10G ports of the simulation host -> switch ->
# upper computer. Idempotent; run again after changing the config or adding NICs.
#
#   sudo ./tools/setup-bench-network.sh sender [config]   # on the simulation host; reads configs/sim-16.conf
#   sudo ./tools/setup-bench-network.sh receiver          # on the upper computer
#   ./tools/setup-bench-network.sh plan [config]          # print what sender would do; changes nothing
#
# One port is configured per simulated module row (module_id, tx_iface, tx_ip). Rows whose
# interface is still 'unassigned' are skipped, so the script can be run before every NIC is in.
#
# All ports sit in one /24, so without source-based policy routing the kernel would send every
# module's traffic out of whichever port owns the main-table route, and the other fibres would
# never carry data. Each port therefore gets its own routing table (= 100 + module_id) and a
# "from <addr>" rule, stored in its NetworkManager profile so NM re-applies them whenever the link
# comes up.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
PREFIX=24
RECEIVER_IFACE=ens4f0
RECEIVER_ADDR=192.168.1.10
SYSCTL_FILE=/etc/sysctl.d/60-cmb-bench-arp.conf
SENDER_PORTS=()   # "interface profile address table", filled from the config by load_ports

die() { echo "error: $*" >&2; exit 1; }

# Fill SENDER_PORTS from the config: module_id tx_iface rx_iface tx_ip rx_ip port tx_ns rx_ns
load_ports() {
    local config=${1:-$ROOT/configs/sim-16.conf} line module iface tx_ip
    [[ -r $config ]] || die "cannot read $config"
    SENDER_PORTS=()
    while IFS= read -r line; do
        line=${line%%#*}
        read -r module iface _ tx_ip _ <<<"$line" || true
        [[ -n ${module:-} && ${iface:-} != unassigned ]] || continue
        [[ $module =~ ^[0-9]+$ ]] || die "bad module id in $config: $line"
        SENDER_PORTS+=("$iface cmb-m$(printf '%03d' "$module") $tx_ip $((100 + module))")
    done < "$config"
    ((${#SENDER_PORTS[@]})) || die "no module with an assigned interface in $config"
}

# The profile names this script creates, so stale ones from an earlier plan can be removed.
remove_stale_module_profiles() {
    local name keep entry
    while IFS= read -r name; do
        keep=0
        for entry in "${SENDER_PORTS[@]}"; do
            [[ "$name" == "$(awk '{print $2}' <<<"$entry")" ]] && keep=1
        done
        ((keep)) || { echo "  removing profile '$name' (module no longer in the config)"; nmcli connection delete "$name" >/dev/null; }
    done < <(nmcli -t -f NAME connection show | grep -E '^cmb-(m[0-9]{3}|f[0-9])$' || true)
}

# Delete every profile that would compete for a device, except the one we keep.
remove_other_profiles() {
    local iface=$1 keep=$2 name
    while IFS=: read -r name dev; do
        [[ "$name" == "$keep" ]] && continue
        if [[ "$(nmcli -g connection.interface-name connection show "$name" 2>/dev/null)" == "$iface" || "$dev" == "$iface" ]]; then
            echo "  removing competing profile '$name' on $iface"
            nmcli connection delete "$name" >/dev/null
        fi
    done < <(nmcli -t -f NAME,DEVICE connection show)
}

# Delete profiles on other devices that hand out one of our addresses (stale configs from earlier setups).
remove_address_clashes() {
    local addr=$1 keep_iface=$2 name
    while IFS= read -r name; do
        local iface addrs
        iface=$(nmcli -g connection.interface-name connection show "$name" 2>/dev/null)
        addrs=$(nmcli -g ipv4.addresses connection show "$name" 2>/dev/null)
        if [[ "$iface" != "$keep_iface" && ",$addrs," == *",$addr/"* ]]; then
            echo "  removing stale profile '$name' ($iface also claims $addr)"
            nmcli connection delete "$name" >/dev/null
        fi
    done < <(nmcli -t -f NAME connection show)
}

ensure_profile() {
    local iface=$1 name=$2 addr=$3
    local settings=(
        connection.interface-name "$iface" connection.autoconnect yes connection.autoconnect-priority 100
        ipv4.method manual ipv4.addresses "$addr/$PREFIX" ipv4.gateway "" ipv4.never-default yes
        ipv6.method disabled
    )
    if nmcli -t -f NAME connection show | grep -qxF "$name"; then
        nmcli connection modify "$name" "${settings[@]}"
    else
        nmcli connection add type ethernet con-name "$name" "${settings[@]}" >/dev/null
    fi
}

plan_sender() {
    local entry iface name addr table
    printf '%-16s %-10s %-16s %s\n' interface profile address table
    for entry in "${SENDER_PORTS[@]}"; do
        read -r iface name addr table <<<"$entry"
        printf '%-16s %-10s %-16s %s%s\n' "$iface" "$name" "$addr/$PREFIX" "$table" \
            "$([[ -e /sys/class/net/$iface ]] || echo '   <- interface not present on this host')"
    done
}

setup_sender() {
    local entry iface name addr table
    remove_stale_module_profiles
    for entry in "${SENDER_PORTS[@]}"; do
        read -r iface name addr table <<<"$entry"
        [[ -e /sys/class/net/$iface ]] || die "$iface not found"
        echo "$iface -> $name $addr/$PREFIX table $table"
        remove_other_profiles "$iface" "$name"
        remove_address_clashes "$addr" "$iface"
        # Before the first run the f3 port is still managed by the auto-generated profile; take it over.
        ensure_profile "$iface" "$name" "$addr"
        nmcli connection modify "$name" \
            ipv4.routes "192.168.1.0/$PREFIX table=$table" \
            ipv4.routing-rules "priority $table from $addr table $table"
    done

    # Reply to ARP only on the port that owns the address, and announce from the right one.
    cat > "$SYSCTL_FILE" <<EOF
# Written by tools/setup-bench-network.sh: several ports share one subnet.
net.ipv4.conf.all.arp_ignore = 1
net.ipv4.conf.all.arp_announce = 2
EOF
    sysctl -q -p "$SYSCTL_FILE"

    # Drop the rules/tables added by hand earlier so NM owns them from now on.
    for entry in "${SENDER_PORTS[@]}"; do
        read -r iface name addr table <<<"$entry"
        while ip rule del from "$addr" table "$table" 2>/dev/null; do :; done
        ip route flush table "$table" 2>/dev/null || true
    done
    for entry in "${SENDER_PORTS[@]}"; do
        read -r iface name addr table <<<"$entry"
        nmcli connection up "$name" >/dev/null
    done
}

setup_receiver() {
    [[ -e /sys/class/net/$RECEIVER_IFACE ]] || die "$RECEIVER_IFACE not found"
    echo "$RECEIVER_IFACE -> cmb-fiber $RECEIVER_ADDR/$PREFIX"
    remove_other_profiles "$RECEIVER_IFACE" cmb-fiber
    ensure_profile "$RECEIVER_IFACE" cmb-fiber "$RECEIVER_ADDR"
    ip addr del "$RECEIVER_ADDR/$PREFIX" dev "$RECEIVER_IFACE" 2>/dev/null || true
    nmcli connection up cmb-fiber >/dev/null
}

verify_sender() {
    local entry iface name addr table ok=1
    for entry in "${SENDER_PORTS[@]}"; do
        read -r iface name addr table <<<"$entry"
        local out_dev
        out_dev=$(ip route get "$RECEIVER_ADDR" from "$addr" 2>/dev/null | grep -oP 'dev \K\S+' || true)
        if [[ "$out_dev" == "$iface" ]]; then echo "  ok   from $addr leaves via $iface"
        else echo "  FAIL from $addr leaves via ${out_dev:-?} (want $iface)"; ok=0; fi
    done
    [[ $(sysctl -n net.ipv4.conf.all.arp_ignore) == 1 && $(sysctl -n net.ipv4.conf.all.arp_announce) == 2 ]] \
        && echo "  ok   arp_ignore=1 arp_announce=2" || { echo "  FAIL arp sysctls"; ok=0; }
    ((ok))
}

case "${1:-}" in
    plan)     load_ports "${2:-}"; plan_sender; exit 0 ;;
    sender|receiver) [[ $EUID -eq 0 ]] || die "run with sudo" ;;
    *) die "usage: $0 sender [config] | receiver | plan [config]" ;;
esac
case "$1" in
    sender)   load_ports "${2:-}"; setup_sender; echo "verify:"; verify_sender ;;
    receiver) setup_receiver; ip -4 -br addr show "$RECEIVER_IFACE" ;;
esac
