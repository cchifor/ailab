# Print each legacy timer once, including disabled unit files, runtime units
# and differently named timers with an explicit Unit=reviewbot.service.
set -euo pipefail
export LC_ALL=C
{
    systemctl list-unit-files --type=timer --no-legend --no-pager --plain
    systemctl list-units --type=timer --all --no-legend --no-pager --plain
} | awk 'NF {print $1}' | sort -u | while read -r timer; do
    case "$timer" in
        reviewbot.timer|reviewbot-*.timer) printf '%s\n' "$timer" ;;
        *@.timer) continue ;;  # uninstantiated template
        *.timer)
            targets=$(systemctl show --property=Triggers --value -- "$timer")
            if [[ " $targets " == *" reviewbot.service "* ]]; then
                printf '%s\n' "$timer"
            fi ;;
        *) echo "Unexpected timer listing: $timer" >&2; exit 1 ;;
    esac
done
