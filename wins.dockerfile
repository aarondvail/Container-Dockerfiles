# wins.dockerfile — WINS server (Samba nmbd only, no file sharing)
# Build: docker build -f wins.dockerfile -t aarondvail/wins:latest .   (pushed to Docker Hub)
FROM debian:bookworm-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends samba samba-common-bin \
 && rm -rf /var/lib/apt/lists/* \
 && rm -f /etc/samba/smb.conf
COPY wins/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh
# NetBIOS name service (registrations and lookups) and datagram service
EXPOSE 137/udp 138/udp
VOLUME ["/etc/samba", "/var/lib/samba"]
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
