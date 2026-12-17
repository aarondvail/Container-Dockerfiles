#!/bin/sh
# Writes /etc/samba/smb.conf on first start (never overwrites an existing one), checks it,
# then runs nmbd in the foreground as a WINS server. smbd (file sharing) is never started.
#   WINS_INTERFACES   address(es) to answer on, e.g. 172.16.240.3   (required)
#   WINS_WORKGROUP    Windows workgroup name                         (default WORKGROUP)
#   WINS_NETBIOS_NAME this server's NetBIOS name                     (default VAIL-WINS)
set -e
CONF=/etc/samba/smb.conf
: "${WINS_INTERFACES:?set WINS_INTERFACES to the address nmbd should answer on}"
if [ ! -f "$CONF" ]; then
  cat > "$CONF" <<EOC
[global]
   workgroup = ${WINS_WORKGROUP:-WORKGROUP}
   netbios name = ${WINS_NETBIOS_NAME:-VAIL-WINS}
   server role = standalone server
   # Be the WINS server: clients on every VLAN register and look up names here by unicast
   wins support = yes
   # Names that aren't registered are looked up in DNS (dnsmasq), so WINS clients also find DNS-only hosts
   dns proxy = yes
   name resolve order = wins host bcast
   interfaces = ${WINS_INTERFACES}
   bind interfaces only = yes
   # Don't take part in browse-master elections; WINS is all this box does
   local master = no
   preferred master = no
   domain master = no
   load printers = no
   disable spoolss = yes
   log level = 1
EOC
  echo "wrote $CONF"
fi
testparm -s "$CONF" >/dev/null
exec nmbd --foreground --no-process-group --debug-stdout --configfile="$CONF"
