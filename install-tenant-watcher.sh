#!/usr/bin/env bash
# Stage a root-owned worker copy and a private tenant environment template.
# This script intentionally does not install, enable, or start any unit.
set -euo pipefail

if [[ $# -ne 2 || ! $1 =~ ^[0-9]{5,15}$ || ! $2 =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$ || $2 == _state ]]; then
    echo "usage: install-tenant-watcher.sh <tenant-id> <instance>" >&2
    exit 2
fi
if [[ $EUID -ne 0 ]]; then
    echo "Run this staging script as root during deployment." >&2
    exit 1
fi
tenant_id=$1
instance=$2
tenant_user="t${tenant_id}"
tenant_group=$(id -gn "$tenant_user")
tenant_home="/srv/ai-tenants/${tenant_id}"
source_dir=$(cd "$(dirname "$0")" && pwd)
core_source=$(cd "${source_dir}/../telegram-ai-core" && pwd)
destination=/opt/telegram-ai/claude-ask
env_file="${tenant_home}/.private/jarvis-ask.env"

[[ -x /opt/telegram-ai/relay/.venv/bin/python ]] || { echo "Missing /opt/telegram-ai/relay/.venv" >&2; exit 1; }
[[ -f "${core_source}/telegram_actions_mcp.py" ]] || { echo "Missing core MCP source" >&2; exit 1; }
[[ -f "${core_source}/tool_render.py" ]] || { echo "Missing core tool renderer" >&2; exit 1; }
id "$tenant_user" >/dev/null
install -d -o root -g root -m 0755 "$destination" "$destination/personas"
install -o root -g root -m 0755 "${source_dir}/claude_watcher.py" "$destination/claude_watcher.py"
install -o root -g root -m 0755 "${core_source}/telegram_actions_mcp.py" "$destination/telegram_actions_mcp.py"
install -o root -g root -m 0644 "${core_source}/tool_render.py" "$destination/tool_render.py"
for source_file in "${source_dir}"/personas/default*.md.example; do
    install -o root -g root -m 0644 "$source_file" "$destination/personas/$(basename "$source_file")"
done
cat > "$destination/mcp_telegram_tools_config.json" <<'JSON'
{"mcpServers":{"telegram_actions":{"command":"/opt/telegram-ai/relay/.venv/bin/python","args":["/opt/telegram-ai/claude-ask/telegram_actions_mcp.py"]}}}
JSON
chown root:root "$destination/mcp_telegram_tools_config.json"
chmod 0644 "$destination/mcp_telegram_tools_config.json"
if [[ ! -e $env_file ]]; then
    install -d -o "$tenant_user" -g "$tenant_group" -m 0700 "${tenant_home}/.private"
    sed -e "s/^JARVIS_WATCHER_INSTANCES=.*/JARVIS_WATCHER_INSTANCES=${instance}/" \
        -e "s@TENANT_ID@${tenant_id}@g" "${source_dir}/jarvis-ask.env.example" > "$env_file"
    chown "$tenant_user:$tenant_group" "$env_file"
    chmod 0600 "$env_file"
fi
echo "Staged worker in $destination and environment template in $env_file"
echo "Fill in the instance token and owner settings, then review the unit and role drop-in."
echo "Install the unit: install -o root -g root -m 0644 ${source_dir}/jarvis-ask-watcher@.service /etc/systemd/system/"
echo "Install the role drop-in under /etc/systemd/system/jarvis-ask-watcher@${tenant_id}.service.d/"
echo "No unit was enabled or started."
